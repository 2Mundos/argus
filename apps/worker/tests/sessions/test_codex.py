"""CodexEngine adapter, bwrap sandbox profile, hook trust, and failure/resume tests."""

import json
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_worker.runner import ContainerSpec, Mount, build_run_args, check_env
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.codex import (
    GUARD_COMMAND,
    GUARD_SCRIPT,
    HOOKS_PATH,
    CodexEngine,
    establish_hook_trust,
    hooks_json,
    require_bwrap,
)
from argus_worker.sessions.engine import ENVIRONMENT, EngineError, Run
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.wiring import ProxySettings

ROOT = Path(__file__).resolve().parents[4]
SECCOMP = (
    ROOT / "packages" / "worker-tools" / "security" / "argus-codex-worker.seccomp.json"
)
CODEX_UNAUTH = (
    ROOT
    / "packages"
    / "worker-tools"
    / "fixtures"
    / "transcripts"
    / "codex"
    / "failure-unauth"
    / "events.jsonl"
)
NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)
HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"


class FakeExec:
    def __init__(self, handler) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, str], str | None]] = []
        self.files: dict[str, tuple[str, str]] = {}
        self.opaque: set[str] = set()
        self.handler = handler

    def allow(self, values: Collection[str]) -> None:
        self.opaque |= set(values)

    async def write_file(self, path: str, content: str, mode: str = "600") -> None:
        self.files[path] = (content, mode)

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        cwd: str | None = None,
    ) -> ExecResult:
        env_dict = dict(env or {})
        check_env(env_dict, (), self.opaque)
        self.calls.append((tuple(argv), env_dict, stdin))
        return self.handler(tuple(argv), env_dict, stdin)


def _ctx(fake_exec: FakeExec) -> SessionContext:
    lease = AccountLease(
        lease_id="l-openai",
        account_id="acct-openai",
        name="main",
        provider="openai",
        kind=AccountKind.API_KEY,
        role="engine",
        credential={},
        proxy=ProxyDelivery(
            token="pt-openai",
            base_url="http://127.0.0.1:10256/proxy/openai/v1",
        ),
    )
    return SessionContext(
        exec=fake_exec,
        leases={"engine": lease},
        workdir="/ws/inst-1",
        proxy=ProxySettings(),
        now=lambda: NOW,
    )


def test_codex_command_first_turn_and_resume() -> None:
    eng = CodexEngine()
    cmd1 = eng.command(Run("solve it", "gpt-5.6-luna", "/ws/inst-1", effort="high"))
    assert cmd1.argv == (
        "codex",
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-m",
        "gpt-5.6-luna",
        "-c",
        'model_reasoning_effort="high"',
        "-C",
        "/ws/inst-1",
        "-s",
        "workspace-write",
        "-",
    )
    assert cmd1.stdin == "solve it"

    cmd2 = eng.command(Run("next", "gpt-5.6-luna", "/ws/inst-1", session_id="th-1"))
    assert cmd2.argv == (
        "codex",
        "exec",
        "resume",
        "--json",
        "--skip-git-repo-check",
        "-m",
        "gpt-5.6-luna",
        "th-1",
        "-",
    )
    assert "-C" not in cmd2.argv
    assert "-s" not in cmd2.argv
    assert "--dangerously-bypass-hook-trust" not in cmd1.argv
    assert "--dangerously-bypass-hook-trust" not in cmd2.argv


def test_codex_wiring_includes_hooks_json_and_config_toml() -> None:
    eng = CodexEngine()
    ex = FakeExec(lambda *_: ExecResult(0, "", ""))
    w = eng.wiring(_ctx(ex).leases["engine"], _ctx(ex))
    files = {f.path: f.content for f in w.files}
    assert json.loads(files[HOOKS_PATH]) == json.loads(hooks_json())
    assert (
        'openai_base_url = "http://127.0.0.1:10256/proxy/openai/v1"'
        in files["/tmp/argus-home/.codex/config.toml"]
    )
    assert "OPENAI_BASE_URL" not in w.env


def test_codex_sandbox_profile_build_args() -> None:
    args = build_run_args(
        ContainerSpec(
            name="c-codex",
            image="argus-worker-agent:test",
            instance_id="inst-1",
            task_id="t1",
            mounts=(Mount("/ws/inst-1", "/ws/inst-1"),),
            seccomp_profile=SECCOMP,
            apparmor_profile="argus-codex-worker",
            codex_bwrap=True,
        )
    )
    assert f"seccomp={SECCOMP}" in args
    assert "apparmor=argus-codex-worker" in args
    assert "ARGUS_CODEX_SANDBOX=bwrap" in args


async def test_require_bwrap_checks_sandbox_marker() -> None:
    ok_exec = FakeExec(lambda *_: ExecResult(0, "", ""))
    await require_bwrap(_ctx(ok_exec))

    bad_exec = FakeExec(lambda *_: ExecResult(1, "", ""))
    with pytest.raises(EngineError, match="bwrap sandbox profile") as exc:
        await require_bwrap(_ctx(bad_exec))
    assert exc.value.reason == ENVIRONMENT


def _guard_hook(**over) -> dict:
    return {
        "key": f"{HOOKS_PATH}:pre_tool_use:0:0",
        "eventName": "preToolUse",
        "command": GUARD_COMMAND,
        "matcher": "Bash",
        "enabled": True,
        "source": "user",
        "sourcePath": HOOKS_PATH,
        "currentHash": HASH_A,
        "trustStatus": "untrusted",
        **over,
    }


def _foreign_hook() -> dict:
    return _guard_hook(
        key="/ws/inst-1/.codex/hooks.json:pre_tool_use:0:0",
        source="project",
        sourcePath="/ws/inst-1/.codex/hooks.json",
        currentHash=HASH_B,
    )


async def test_establish_hook_trust_trusts_only_our_guard_and_verifies_readback() -> (
    None
):
    hooks = [_foreign_hook(), _guard_hook()]
    rpcs: list[tuple[str, dict]] = []

    def handler(argv, _env, stdin):
        if argv[0] == "test":
            assert argv[2] == GUARD_SCRIPT
            return ExecResult(0, "", "")
        assert argv == ("codex", "app-server", "--listen", "stdio://")
        assert stdin is not None
        assert "bypass_hook_trust" not in stdin
        msgs = [json.loads(line) for line in stdin.splitlines() if line.strip()]
        assert msgs[0]["method"] == "initialize"
        assert msgs[1]["method"] == "initialized"
        req = msgs[2]
        rpcs.append((req["method"], req["params"]))
        if req["method"] == "hooks/list":
            return ExecResult(
                0,
                json.dumps(
                    {
                        "id": 2,
                        "result": {"data": [{"cwd": "/ws/inst-1", "hooks": hooks}]},
                    }
                ),
                "",
            )
        if req["method"] == "config/batchWrite":
            edit = req["params"]["edits"][0]
            assert edit["keyPath"] == "hooks.state"
            for h in hooks:
                if h["key"] in edit["value"]:
                    assert edit["value"][h["key"]]["trusted_hash"] == h["currentHash"]
                    h["trustStatus"] = "trusted"
            return ExecResult(0, json.dumps({"id": 2, "result": {"status": "ok"}}), "")
        return ExecResult(1, "", "")

    await establish_hook_trust(_ctx(FakeExec(handler)), {}, "/ws/inst-1")
    assert [m for m, _ in rpcs] == ["hooks/list", "config/batchWrite", "hooks/list"]
    written_keys = list(rpcs[1][1]["edits"][0]["value"].keys())
    assert written_keys == [f"{HOOKS_PATH}:pre_tool_use:0:0"]


@pytest.mark.parametrize(
    ("hook_overrides", "stick", "expected_msg"),
    [
        ({"enabled": False}, True, "disabled"),
        ({"trustStatus": "blocked"}, True, "trust status"),
        ({"currentHash": "md5:bad"}, True, "unusable hash"),
        (
            {"source": "project", "sourcePath": "/ws/.codex/hooks.json"},
            True,
            "not registered",
        ),
        ({}, False, "untrusted after trusting"),
    ],
)
async def test_establish_hook_trust_fails_closed(
    hook_overrides: dict, stick: bool, expected_msg: str
) -> None:
    hooks = [_guard_hook(**hook_overrides)]

    def handler(argv, _env, stdin):
        if argv[0] == "test":
            return ExecResult(0, "", "")
        req = [json.loads(line) for line in (stdin or "").splitlines() if line.strip()][
            2
        ]
        if req["method"] == "hooks/list":
            return ExecResult(
                0,
                json.dumps(
                    {
                        "id": 2,
                        "result": {"data": [{"cwd": "/ws/inst-1", "hooks": hooks}]},
                    }
                ),
                "",
            )
        if req["method"] == "config/batchWrite":
            if stick:
                hooks[0]["trustStatus"] = "trusted"
            return ExecResult(0, json.dumps({"id": 2, "result": {"status": "ok"}}), "")
        return ExecResult(1, "", "")

    with pytest.raises(EngineError, match=expected_msg):
        await establish_hook_trust(_ctx(FakeExec(handler)), {}, "/ws/inst-1")


def test_codex_parse_quota_auth_expired_and_unauth() -> None:
    eng = CodexEngine()
    unauth_text = CODEX_UNAUTH.read_text()
    unauth = eng.parse(ExecResult(1, unauth_text, ""), NOW)
    assert unauth.kind == "auth"
    assert unauth.session_id == json.loads(unauth_text.splitlines()[0])["thread_id"]

    quota_out = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-q"}),
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {
                        "message": "You've hit your usage limit (resets 2026-11-19T14:08:00Z)"
                    },
                }
            ),
        ]
    )
    q = eng.parse(ExecResult(1, quota_out, ""), NOW)
    assert q.kind == "quota"
    assert q.quota is not None
    assert q.quota.code == "quota_exhausted"
    assert q.quota.until == datetime(2026, 11, 19, 14, 8, tzinfo=UTC)

    expired_out = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-e"}),
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {
                        "message": "unexpected status 401 Unauthorized: auth error code: token_expired"
                    },
                }
            ),
        ]
    )
    exp = eng.parse(ExecResult(1, expired_out, ""), NOW)
    assert exp.kind == "quota"
    assert exp.quota is not None
    assert exp.quota.code == "auth_expired"
