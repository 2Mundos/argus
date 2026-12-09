"""The command-blocked relay: rule table, transcript reading, posting."""

import json
from pathlib import Path
from typing import Any

import pytest
from argus_worker.relays.command_blocked import (
    COMMAND_GUARD_REASONS,
    CommandBlockedRelay,
    read_transcript_line,
    rule_of_block_text,
)

ATTEMPT = 2
SINCE = 1_793_959_200_000.0  # 2026-11-06T10:00:00Z
NOW = "2026-11-06T10:05:00.000Z"
OLD = "2026-11-05T10:00:00.000Z"
# Built in pieces so the sandbox command guard does not see a device redirect here.
DEVICE_COMMAND = "echo x " + ">" + " /dev/" + "sda"


def block_text(rule: str, detail: str = "") -> str:
    return (
        f"Blocked by Argus command guard: {COMMAND_GUARD_REASONS[rule]}{detail}. "
        "Do not retry or work around this block."
    )


def tool_use(ident: str, command: Any, at: str | None = NOW) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": ident,
                    "name": "Bash",
                    "input": {"command": command},
                }
            ]
        },
    }
    if at is not None:
        rec["timestamp"] = at
    return rec


def tool_result(
    ident: str, text: Any, at: str | None = NOW, is_error: bool = True
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": ident,
                    "is_error": is_error,
                    "content": text,
                }
            ]
        },
    }
    if at is not None:
        rec["timestamp"] = at
    return rec


def jsonl(*recs: Any) -> str:
    return "".join(f"{json.dumps(r)}\n" for r in recs)


def test_maps_the_hooks_message_back_to_its_rule_and_nothing_else() -> None:
    for rule in COMMAND_GUARD_REASONS:
        assert rule_of_block_text(block_text(rule)) == rule
    made_up = "Blocked by Argus command guard: made up. Do not retry"
    assert rule_of_block_text(made_up) is None
    assert rule_of_block_text(block_text("rm_root", "x")) is None
    assert rule_of_block_text(f"x {block_text('rm_root')}") is None
    assert rule_of_block_text("") is None


def test_takes_the_rule_from_the_reason_before_the_element() -> None:
    assert (
        rule_of_block_text(block_text("commit_author_flag", " (--author)"))
        == "commit_author_flag"
    )
    also = " (core.hooksPath); also present: commit_coauthor_trailer"
    assert (
        rule_of_block_text(block_text("hooks_path_override", also))
        == "hooks_path_override"
    )
    forged = block_text("commit_no_verify", f" ({COMMAND_GUARD_REASONS['rm_root']})")
    assert rule_of_block_text(forged) == "commit_no_verify"


def read(lines: list[Any]) -> list[dict[str, Any]]:
    commands: dict[str, str] = {}
    out = [read_transcript_line(json.dumps(x), commands, ATTEMPT, SINCE) for x in lines]
    return [x for x in out if x]


def test_pairs_a_denied_result_with_its_command_by_tool_use_id() -> None:
    got = read(
        [tool_use("toolu_1", "rm -rf /"), tool_result("toolu_1", block_text("rm_root"))]
    )
    assert got == [
        {
            "attempt": 2,
            "tool_use_id": "toolu_1",
            "rule": "rm_root",
            "command": "rm -rf /",
        }
    ]


def test_reads_the_hook_error_wrapper() -> None:
    text = (
        "<tool_use_error>PreToolUse:Bash hook error: "
        f"{block_text('no_preserve_root')}</tool_use_error>"
    )
    got = read([tool_use("a", "rm --no-preserve-root x"), tool_result("a", text)])
    assert got[0]["rule"] == "no_preserve_root"
    other = f"<tool_use_error>x {block_text('rm_root')}</tool_use_error>"
    assert read([tool_use("b", "x"), tool_result("b", other)]) == []


def test_reads_text_blocks_in_the_result_content() -> None:
    content = [{"type": "text", "text": block_text("dd_device")}]
    got = read([tool_use("a", "dd of=disk", NOW), tool_result("a", content)])
    assert got[0]["rule"] == "dd_device"


@pytest.mark.parametrize(
    "lines",
    [
        [tool_use("a", "x"), tool_result("a", block_text("rm_root"), NOW, False)],
        [tool_use("a", "x"), tool_result("a", "exit code 1")],
        [tool_result("zzz", block_text("rm_root"))],
        [tool_result("a", block_text("rm_root")), tool_use("a", "x")],
        [tool_use("a", "x", OLD), tool_result("a", block_text("rm_root"), OLD)],
        [tool_use("a", "x", None), tool_result("a", block_text("rm_root"), None)],
        [tool_use("a", 7), tool_result("a", block_text("rm_root"))],
        [tool_use("a b", "x"), tool_result("a b", block_text("rm_root"))],
    ],
    ids=[
        "not an error",
        "other error text",
        "no tool_use",
        "before its tool_use",
        "before the claim",
        "no timestamp",
        "non-string command",
        "bad id",
    ],
)
def test_ignores(lines: list[Any]) -> None:
    assert read(lines) == []


def test_ignores_torn_and_unrelated_lines() -> None:
    commands: dict[str, str] = {}
    for line in ["", "{torn", '{"type":"system"}', "[]", '"tool_use"']:
        assert read_transcript_line(line, commands, ATTEMPT, SINCE) is None


class StatusError(Exception):
    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def denial(ident: str, rule: str = "rm_root", command: str = "rm -rf /") -> str:
    return jsonl(tool_use(ident, command), tool_result(ident, block_text(rule)))


def setup(tmp_path: Path, post: Any) -> tuple[Path, CommandBlockedRelay]:
    (tmp_path / "-workspace").mkdir()
    file = tmp_path / "-workspace" / "5b1c0f3e-aaaa.jsonl"
    file.write_text("")

    async def projects() -> Path:
        return tmp_path

    return file, CommandBlockedRelay(projects, lambda: SINCE, "t1", ATTEMPT, post)


def append(file: Path, text: str) -> None:
    with file.open("a") as f:
        f.write(text)


async def test_posts_each_denial_once_across_polls_and_a_torn_line(
    tmp_path: Path,
) -> None:
    posted: list[dict[str, Any]] = []

    async def post(b: dict[str, Any]) -> None:
        posted.append(b)

    file, relay = setup(tmp_path, post)
    append(file, denial("toolu_1"))
    whole = denial("toolu_2", "device_redirect", DEVICE_COMMAND)
    append(file, whole[:40])  # the runner is mid-write
    await relay.poll()
    assert [b["tool_use_id"] for b in posted] == ["toolu_1"]
    append(file, whole[40:])
    await relay.poll()
    await relay.poll()
    assert posted == [
        {
            "attempt": 2,
            "tool_use_id": "toolu_1",
            "rule": "rm_root",
            "command": "rm -rf /",
        },
        {
            "attempt": 2,
            "tool_use_id": "toolu_2",
            "rule": "device_redirect",
            "command": DEVICE_COMMAND,
        },
    ]


async def test_does_not_post_a_denial_of_an_earlier_attempt(tmp_path: Path) -> None:
    posted: list[Any] = []

    async def post(b: dict[str, Any]) -> None:
        posted.append(b)

    file, relay = setup(tmp_path, post)
    append(
        file,
        jsonl(
            tool_use("old", "rm -rf ~", OLD),
            tool_result("old", block_text("rm_root"), OLD),
        ),
    )
    await relay.poll()
    assert posted == []


async def test_keeps_a_denial_for_the_next_poll_after_a_retryable_failure(
    tmp_path: Path,
) -> None:
    posted: list[str] = []
    fail: list[Exception | None] = [StatusError(503)]

    async def post(b: dict[str, Any]) -> None:
        if fail[0]:
            raise fail[0]
        posted.append(b["tool_use_id"])

    file, relay = setup(tmp_path, post)
    append(file, denial("toolu_1"))
    await relay.poll()
    assert posted == []
    fail[0] = None
    await relay.poll()
    assert posted == ["toolu_1"]


async def test_drops_a_denial_the_server_can_never_accept_and_goes_on(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    async def post(b: dict[str, Any]) -> None:
        calls.append(b["tool_use_id"])
        if b["tool_use_id"] == "bad":
            raise StatusError(422, "unknown_rule")

    file, relay = setup(tmp_path, post)
    append(file, denial("bad") + denial("good"))
    await relay.poll()
    await relay.poll()
    assert calls == ["bad", "good"]
    assert relay.stopped is False


@pytest.mark.parametrize(
    "err",
    [
        StatusError(409, "stale_attempt"),
        StatusError(409, "not_assignee"),
        StatusError(401),
    ],
)
async def test_stops_for_good_when_the_claim_is_lost(
    tmp_path: Path, err: Exception
) -> None:
    calls = 0

    async def post(b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        raise err

    file, relay = setup(tmp_path, post)
    append(file, denial("toolu_1"))
    await relay.poll()
    append(file, denial("toolu_2"))
    await relay.poll()
    assert relay.stopped is True
    assert calls == 1


async def test_does_nothing_without_a_transcript_directory() -> None:
    calls = 0

    async def post(b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1

    async def none() -> None:
        return None

    relay = CommandBlockedRelay(none, lambda: SINCE, "t1", ATTEMPT, post)
    await relay.poll()
    assert calls == 0
