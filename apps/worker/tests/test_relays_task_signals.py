"""The host side of the argus-task file channel: steer marker, waiting record, milestones."""

import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from argus_worker.relays.task_signals import (
    Outcome,
    TaskSignalsRelay,
    Waiting,
    WaitingRelay,
    mark_steer,
    parse_waiting,
    read_waiting,
    waiting_message,
    waiting_milestone,
)

NOW = datetime(2026, 11, 2, 10, 0, tzinfo=UTC).timestamp() * 1000
TASK = "0b9e2d1c-5a4f-4e3b-9c8d-7f6e5d4c3b2a"
SHA = "abcdef1234567890abcdef1234567890abcdef12"
RECORD: dict[str, Any] = {
    "on": "ci",
    "ref": "#412",
    "since": "2026-11-02T09:54:00.000Z",
}


def group(tmp_path: Path) -> tuple[str, Path]:
    """A group directory holding the task's workspace with a `.git` directory."""
    root = tmp_path / "group"
    ws = root / "task-workspaces" / TASK
    (ws / ".git").mkdir(parents=True)
    return str(root), ws / ".git" / "argus"


def write_waiting(signals: Path, mtime_ms: float = NOW - 60_000) -> Path:
    signals.mkdir(parents=True, exist_ok=True)
    file = signals / "waiting.json"
    file.write_text(json.dumps(RECORD))
    os.utime(file, (mtime_ms / 1000, mtime_ms / 1000))
    return file


def parsed(raw: object) -> Waiting:
    w = parse_waiting(raw, NOW)
    assert w is not None
    return w


async def test_mark_steer_writes_the_interrupt_marker_the_helper_reads(
    tmp_path: Path,
) -> None:
    root, signals = group(tmp_path)
    assert await mark_steer(root, TASK, datetime.fromtimestamp(NOW / 1000, UTC))
    marker = json.loads((signals / "interrupt").read_text())
    assert marker == {"reason": "steer", "at": "2026-11-02T10:00:00.000Z"}


@pytest.mark.parametrize(
    "pick",
    [
        lambda ws: ws / ".git" / "argus",
        lambda ws: ws / ".git",
        lambda ws: ws,
    ],
    ids=["the signal directory", "the .git directory", "the task workspace"],
)
async def test_mark_steer_never_writes_through_a_symlink(
    tmp_path: Path, pick: Callable[[Path], Path]
) -> None:
    root, _ = group(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = pick(Path(root) / "task-workspaces" / TASK)
    subprocess.run(["rm", "-rf", str(link)], check=True)
    link.symlink_to(outside)
    assert not await mark_steer(root, TASK, datetime.fromtimestamp(NOW / 1000, UTC))
    assert not [p for p in outside.rglob("*") if p.is_file()]


async def test_mark_steer_does_nothing_without_a_git_directory_or_with_an_invalid_id(
    tmp_path: Path,
) -> None:
    now = datetime.fromtimestamp(NOW / 1000, UTC)
    bare = tmp_path / "nogit"
    (bare / "task-workspaces" / TASK).mkdir(parents=True)
    assert not await mark_steer(str(bare), TASK, now)
    assert not await mark_steer(group(tmp_path)[0], "../escape", now)


async def test_reads_a_fresh_record_and_ignores_a_stale_one(tmp_path: Path) -> None:
    root, signals = group(tmp_path)
    file = write_waiting(signals)
    assert await read_waiting(root, TASK, NOW) == Waiting("ci", "#412", RECORD["since"])
    stale = (NOW - 16 * 60_000) / 1000
    os.utime(file, (stale, stale))
    assert await read_waiting(root, TASK, NOW) is None


async def test_never_reads_an_earlier_attempts_record_or_another_tasks(
    tmp_path: Path,
) -> None:
    root, signals = group(tmp_path)
    write_waiting(signals, NOW - 60_000)
    # The attempt started after the record was written: it belongs to the previous attempt.
    assert await read_waiting(root, TASK, NOW, NOW - 30_000) is None
    assert await read_waiting(root, TASK, NOW, NOW - 60_000) is not None
    other = "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
    assert await read_waiting(root, other, NOW) is None


async def test_refuses_a_symlinked_record_or_directory(tmp_path: Path) -> None:
    root, signals = group(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    write_waiting(elsewhere)
    signals.mkdir()
    (signals / "waiting.json").symlink_to(elsewhere / "waiting.json")
    assert await read_waiting(root, TASK, NOW) is None
    (signals / "waiting.json").unlink()
    signals.rmdir()
    signals.symlink_to(elsewhere)
    assert await read_waiting(root, TASK, NOW) is None


async def test_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    root, signals = group(tmp_path)
    signals.mkdir()
    os.mkfifo(signals / "waiting.json")
    assert await read_waiting(root, TASK, NOW) is None


async def test_reads_through_the_handles_it_opened_not_a_swapped_path(
    tmp_path: Path,
) -> None:
    # Swapping the workspace after the walk cannot be timed in a test; renaming it away and
    # leaving a symlink shows that each component is opened without following one.
    root, signals = group(tmp_path)
    write_waiting(signals)
    ws = Path(root) / "task-workspaces" / TASK
    real = ws.with_name(f"{TASK}.real")
    ws.rename(real)
    ws.symlink_to(real)
    assert await read_waiting(root, TASK, NOW) is None


@pytest.mark.parametrize(
    "raw",
    [
        {**RECORD, "on": "deploy"},
        {**RECORD, "ref": "x" * 201},
        {**RECORD, "ref": "line\nbreak"},
        {**RECORD, "since": "soon"},
        {**RECORD, "sha": "not-a-sha"},
        {**RECORD, "sha": 42},
        {**RECORD, "since": "2026-11-02T11:00:00Z"},
        [RECORD],
        {**RECORD, "sha": SHA, "outcome": "failure"},
        {**RECORD, "sha": SHA, "outcome": {"state": "weird", "failed": []}},
        {**RECORD, "sha": SHA, "outcome": {"state": "failure", "failed": "lint"}},
        {**RECORD, "sha": SHA, "outcome": {"state": "failure", "failed": [7]}},
        {**RECORD, "sha": SHA, "outcome": {"state": "failure", "failed": ["a\nb"]}},
        {**RECORD, "sha": SHA, "outcome": {"state": "failure", "failed": ["x" * 101]}},
        {**RECORD, "sha": SHA, "outcome": {"state": "failure", "failed": ["x"] * 21}},
        {
            **RECORD,
            "outcome": {"state": "failure", "failed": ["lint"]},
        },  # needs its commit
        {
            **RECORD,
            "on": "review",
            "sha": SHA,
            "outcome": {"state": "success", "failed": []},
        },
    ],
)
def test_refuses(raw: object) -> None:
    assert parse_waiting(raw, NOW) is None


def test_describes_the_wait() -> None:
    assert (
        waiting_message(Waiting("review", "#7", RECORD["since"]))
        == "Waiting on review for #7"
    )
    sha = "ABCDEF1234567890" * 2 + "abcdef12"
    w = parsed({**RECORD, "sha": sha})
    assert w.sha == sha.lower()
    assert waiting_message(w) == "Waiting on CI for #412 at abcdef1"


def test_keeps_a_pending_wait_a_waiting_milestone_without_the_keys_the_api_refuses() -> (
    None
):
    assert waiting_milestone(parsed({**RECORD, "sha": SHA})) == {
        "kind": "waiting",
        "message": "Waiting on CI for #412 at abcdef1",
        "data": {"on": "ci", "ref": "#412", "since": RECORD["since"]},
    }


@pytest.mark.parametrize(
    ("outcome", "kind", "message"),
    [
        (
            {"state": "failure", "failed": ["python", "secret-scan"]},
            "ci_failed",
            "CI failed at abcdef1: python, secret-scan",
        ),
        ({"state": "success", "failed": []}, "ci_passed", "CI passed at abcdef1"),
        ({"state": "skipped", "failed": []}, "ci_passed", "CI skipped at abcdef1"),
        (
            {"state": "unknown", "failed": []},
            "ci_failed",
            "CI inconclusive at abcdef1: unknown",
        ),
    ],
)
def test_turns_an_outcome_into_one_superseding_milestone(
    outcome: dict[str, Any], kind: str, message: str
) -> None:
    m = waiting_milestone(parsed({**RECORD, "sha": SHA, "outcome": outcome}))
    assert m == {"kind": kind, "message": message, "data": {"sha": SHA}}


def test_posts_an_outcome_once_not_on_every_heartbeat_and_the_next_wait_again() -> None:
    relay = WaitingRelay()
    pending = parsed({**RECORD, "sha": SHA})
    done = parsed(
        {**RECORD, "sha": SHA, "outcome": {"state": "failure", "failed": ["lint"]}}
    )
    relay.posted(pending, NOW)
    assert relay.due(done, NOW + 1000)
    relay.posted(done, NOW + 1000)
    assert not relay.due(done, NOW + 60_000)
    assert not relay.due(done, NOW + 10 * 60_000)  # no five-minute repost
    other = Waiting(
        done.on, done.ref, done.since, done.sha, Outcome("failure", ("lint", "test"))
    )
    assert relay.due(other, NOW + 60_000)
    relay.posted(other, NOW + 60_000)
    assert not relay.due(other, NOW + 120_000)  # updated once for the grown set
    assert not relay.due(done, NOW + 120_000)  # a smaller set is not an update
    assert relay.due(pending, NOW + 60_000)  # a new wait after the outcome


def test_posts_a_new_wait_then_again_only_after_five_minutes_or_a_change() -> None:
    relay = WaitingRelay()
    w = parsed(RECORD)
    assert relay.due(w, NOW)
    relay.posted(w, NOW)
    assert not relay.due(w, NOW + 60_000)
    assert relay.due(w, NOW + 5 * 60_000)
    assert relay.due(Waiting("review", w.ref, w.since), NOW + 60_000)
    assert relay.due(
        Waiting(w.on, w.ref, w.since, "abcdef1"), NOW + 60_000
    )  # new commit
    assert not relay.due(None, NOW + 60_000)
    assert relay.due(w, NOW + 61_000)  # a wait that ended and started again


async def test_relay_posts_the_waiting_milestone_once_with_the_attempt(
    tmp_path: Path,
) -> None:
    root, signals = group(tmp_path)
    write_waiting(signals)
    posted: list[dict[str, Any]] = []

    async def post(body: dict[str, Any]) -> None:
        posted.append(body)

    relay = TaskSignalsRelay(root, TASK, 3, NOW - 120_000, post, now=lambda: NOW)
    await relay.poll()
    await relay.poll()
    assert posted == [
        {
            "attempt": 3,
            "kind": "waiting",
            "message": "Waiting on CI for #412",
            "data": {"on": "ci", "ref": "#412", "since": RECORD["since"]},
        }
    ]


async def test_the_relay_keeps_the_steer_marker_fresh_until_the_steer_is_taken(
    tmp_path: Path,
) -> None:
    """`argus-task wait` ignores a marker older than its start, so one write at arrival
    would miss a wait that starts later in the same turn."""
    root, signals = group(tmp_path)
    pending, clock = True, NOW

    async def post(_: dict[str, Any]) -> None:
        raise AssertionError("nothing to post")

    relay = TaskSignalsRelay(
        root,
        TASK,
        3,
        NOW,
        post,
        now=lambda: clock,
        steer_pending=lambda: pending,
    )

    def marked_at() -> str:
        return json.loads((signals / "interrupt").read_text())["at"]

    await relay.poll()
    assert marked_at() == "2026-11-02T10:00:00.000Z"
    clock += 5_000
    await relay.poll()
    assert marked_at() == "2026-11-02T10:00:05.000Z"
    pending = False
    clock += 5_000
    await relay.poll()
    assert marked_at() == "2026-11-02T10:00:05.000Z"


async def test_reads_waiting_from_git_bridge_fallback_and_rejects_symlink(
    tmp_path: Path,
) -> None:
    root, _signals = group(tmp_path)
    bridge = Path(root) / "argus-task-git-bridge"
    bridge.mkdir()
    wfile = bridge / "waiting.json"
    wfile.write_text(
        json.dumps(
            {
                **RECORD,
                "sha": SHA,
                "outcome": {"state": "success", "failed": []},
            }
        )
    )
    mtime_s = (NOW - 60_000) / 1000
    os.utime(wfile, (mtime_s, mtime_s))
    posted: list[dict[str, Any]] = []

    async def post(body: dict[str, Any]) -> None:
        posted.append(body)

    relay = TaskSignalsRelay(root, TASK, 3, NOW - 120_000, post, now=lambda: NOW)
    await relay.poll()
    assert posted == [
        {
            "attempt": 3,
            "kind": "ci_passed",
            "message": f"CI passed at {SHA[:7]}",
            "data": {"sha": SHA},
        }
    ]

    # A symlinked waiting.json in the bridge directory is refused.
    target = tmp_path / "outside.json"
    target.write_text(json.dumps(RECORD))
    (bridge / "waiting.json").unlink()
    (bridge / "waiting.json").symlink_to(target)
    assert await read_waiting(str(root), TASK, NOW, NOW - 120_000) is None
