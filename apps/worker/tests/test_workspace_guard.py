"""Command guard presence checks (command guard spec 3)."""

import json
import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from argus_worker.workspace.guard import (
    DEFAULT_MANAGED_SETTINGS_PATH,
    command_guard_block,
    read_image_file,
    registers_command_guard,
    session_image_command_guard_block,
    worker_command_guard_block,
)

SHIPPED = (
    Path(__file__).resolve().parents[3]
    / "packages/worker-tools/engines/claude-managed-settings.json"
).read_text()
PATH = "/etc/claude-code/managed-settings.json"
IMAGE = "argus-nanoclaw-agent:test"


def test_recognizes_shipped_managed_settings() -> None:
    assert registers_command_guard(json.loads(SHIPPED))
    assert command_guard_block("claude", PATH, {}, lambda _p: SHIPPED) is None


@pytest.mark.parametrize(
    "body",
    [
        "{}",
        SHIPPED.replace('"Bash"', '"Read"'),
        SHIPPED.replace("command_guard.py", "other.py"),
        "{",
    ],
    ids=["no hooks", "other matcher", "other command", "malformed"],
)
def test_blocks_env_guard_missing(body: str) -> None:
    block = command_guard_block("claude", PATH, {}, lambda _p: body)
    assert block is not None
    assert block.reason == "env_guard_missing"


def test_blocks_when_settings_file_is_unreadable() -> None:
    def read(_p: str) -> str:
        raise FileNotFoundError("ENOENT")

    block = command_guard_block("claude", PATH, {}, read)
    assert block is not None
    assert block.reason == "env_guard_missing"


def test_does_not_block_when_disabled_or_unguarded() -> None:
    def empty(_p: str) -> str:
        return "{}"

    off = {"ARGUS_COMMAND_GUARD": "off"}
    assert command_guard_block("claude", PATH, off, empty) is None
    assert (
        command_guard_block("claude", PATH, {"ARGUS_COMMAND_GUARD": "0"}, empty) is None
    )
    assert command_guard_block("codex", PATH, {}, empty) is None
    assert command_guard_block("claude", None, off, empty) is None


@pytest.mark.parametrize("unset", [None, "", "  "])
def test_checks_image_default_when_no_path_configured(unset: str | None) -> None:
    seen: list[str] = []

    def read(p: str) -> str:
        seen.append(p)
        return "{}"

    block = command_guard_block("claude", unset, {}, read)
    assert block is not None
    assert block.reason == "env_guard_missing"
    assert seen == [DEFAULT_MANAGED_SETTINGS_PATH]

    def read_default(p: str) -> str:
        assert p == DEFAULT_MANAGED_SETTINGS_PATH
        return SHIPPED

    assert command_guard_block("claude", unset, {}, read_default) is None


class TestWorkerCheckAgainstRealFiles:
    def test_blocks_guarded_engine_without_hook_when_env_unset(self) -> None:
        def read(_p: str) -> str:
            raise FileNotFoundError("ENOENT")

        block = worker_command_guard_block("claude", None, {}, read)
        assert block is not None
        assert block.reason == "env_guard_missing"

    @pytest.mark.parametrize(
        "body",
        ["{}", SHIPPED.replace("command_guard.py", "other.py")],
        ids=["empty settings", "no command_guard"],
    )
    def test_blocks_when_env_points_at_file_without_hook(
        self, tmp_path: Path, body: str
    ) -> None:
        f = tmp_path / "s.json"
        f.write_text(body)
        env = {"ARGUS_CLAUDE_MANAGED_SETTINGS": str(f)}
        block = worker_command_guard_block("claude", None, env)
        assert block is not None
        assert block.reason == "env_guard_missing"

    def test_blocks_when_env_points_at_missing_file(self, tmp_path: Path) -> None:
        env = {"ARGUS_CLAUDE_MANAGED_SETTINGS": str(tmp_path / "absent.json")}
        block = worker_command_guard_block("claude", None, env)
        assert block is not None
        assert block.reason == "env_guard_missing"

    def test_passes_when_env_or_channel_path_names_file_with_hook(
        self, tmp_path: Path
    ) -> None:
        ok = tmp_path / "shipped.json"
        ok.write_text(SHIPPED)
        env = {"ARGUS_CLAUDE_MANAGED_SETTINGS": str(ok)}
        assert worker_command_guard_block("claude", None, env) is None
        assert worker_command_guard_block("claude", str(ok), {}) is None

    def test_leaves_other_engines_and_off_switch_alone(self) -> None:
        assert worker_command_guard_block("codex", None, {}) is None
        env = {"ARGUS_COMMAND_GUARD": "off"}
        assert worker_command_guard_block("claude", None, env) is None


# The NanoClaw host image has no /etc/claude-code: the hook lives in the agent image
# only, so the worker must read the session's image, never its own filesystem.
async def _image() -> str:
    return IMAGE


class TestSessionImageCheck:
    async def test_passes_when_session_image_registers_hook(self) -> None:
        seen: list[tuple[str, str]] = []

        async def read(ref: str, p: str) -> str:
            seen.append((ref, p))
            return SHIPPED

        assert (
            await session_image_command_guard_block("claude", _image, read, {}) is None
        )
        assert seen == [(IMAGE, DEFAULT_MANAGED_SETTINGS_PATH)]

    @pytest.mark.parametrize("kind", ["no hooks", "no command_guard", "no file"])
    async def test_blocks_naming_the_image(self, kind: str) -> None:
        async def read(_ref: str, _p: str) -> str:
            if kind == "no hooks":
                return "{}"
            if kind == "no command_guard":
                return SHIPPED.replace("command_guard.py", "other.py")
            raise RuntimeError(
                "cat: /etc/claude-code/managed-settings.json: No such file or directory"
            )

        block = await session_image_command_guard_block("claude", _image, read, {})
        assert block is not None
        assert block.reason == "env_guard_missing"
        assert f"{DEFAULT_MANAGED_SETTINGS_PATH} in image {IMAGE}" in block.error

    async def test_blocks_when_session_image_cannot_be_resolved(self) -> None:
        async def none() -> str:
            raise RuntimeError("no agent group is wired to the argus channel")

        async def read(_ref: str, _p: str) -> str:
            return SHIPPED

        block = await session_image_command_guard_block("claude", none, read, {})
        assert block is not None
        assert block.reason == "env_guard_missing"

    @pytest.mark.parametrize(
        ("engine", "env"),
        [
            ("claude", {"ARGUS_COMMAND_GUARD": "off"}),
            ("claude", {"ARGUS_COMMAND_GUARD": "0"}),
            ("codex", {}),
        ],
    )
    async def test_does_not_look_at_image_when_disabled_or_unguarded(
        self, engine: str, env: dict[str, str]
    ) -> None:
        async def read(_ref: str, _p: str) -> str:
            raise AssertionError("must not run")

        assert (
            await session_image_command_guard_block(engine, _image, read, env) is None
        )


def make_bin(tmp_path: Path) -> Callable[[str, str], str]:
    def make(name: str, body: str) -> str:
        p = tmp_path / name
        p.write_text(f"#!/bin/sh\n{body}\n")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return str(p)

    return make


class TestReadImageFile:
    async def test_runs_throwaway_container_that_never_pulls(
        self, tmp_path: Path
    ) -> None:
        echo = make_bin(tmp_path)("echo-args", "printf '%s\\n' \"$@\"")
        out = await read_image_file("agent:1", DEFAULT_MANAGED_SETTINGS_PATH, echo)
        assert out.strip().split("\n") == [
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--entrypoint",
            "cat",
            "agent:1",
            DEFAULT_MANAGED_SETTINGS_PATH,
        ]

    async def test_rejects_failure_and_never_passes_option_as_image(
        self, tmp_path: Path
    ) -> None:
        make = make_bin(tmp_path)
        fail = make("fail", "echo 'No such image' >&2; exit 125")
        with pytest.raises(RuntimeError, match="No such image"):
            await read_image_file("agent:1", DEFAULT_MANAGED_SETTINGS_PATH, fail)
        ok = make("echo-ok", "echo ok")
        with pytest.raises(ValueError, match="not an image"):
            await read_image_file("--privileged", "/x", ok)
        with pytest.raises(ValueError, match="not an image"):
            await read_image_file("", "/x", ok)
