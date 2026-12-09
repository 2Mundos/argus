"""The task changes relay: body rebuild, pacing, claim fencing, link refusal."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from argus_worker.relays.changes import CHANGES_RELAY_FILE, ChangesRelay, changes_body

TASK = "t1"
ATTEMPT = 2
SHA = "0123456789abcdef0123456789abcdef01234567"


def record(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "v": 1,
        "task_id": "t1",
        "attempt": 2,
        "at": "2026-10-29T12:00:00.000Z",
        "branch": "argus/task-x",
        "base": {"ref": "origin/main", "sha": SHA},
        "head": SHA,
        "commits": [{"sha": SHA, "subject": "feat: x"}],
        "files": [
            {"path": "a.txt", "status": "M", "added": 1, "deleted": 1, "binary": False}
        ],
        "untracked": [{"path": "n.txt", "bytes": 3}],
        "patch": "diff --git a/a.txt b/a.txt\n",
        "truncated": {"files": False, "patch": False},
    }
    return {**base, **over}


class StatusError(Exception):
    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(code)
        self.status = status
        self.code = code


class Setup:
    def __init__(self, tmp_path: Path, put: Callable[[dict[str, Any]], Any]) -> None:
        self.dir = tmp_path
        self.file = tmp_path / CHANGES_RELAY_FILE
        self.t = 0.0
        self.relay = ChangesRelay(self.file, TASK, ATTEMPT, put, now=lambda: self.t)

    def write(self, **over: Any) -> None:
        self.file.write_text(f"{json.dumps(record(**over))}\n")


def test_rebuilds_the_body_field_by_field_for_the_claimed_task_and_attempt_only() -> (
    None
):
    body = changes_body(json.dumps(record(extra="dropped", head=7)), TASK, ATTEMPT)
    assert body is not None
    assert (body["attempt"], body["branch"], body["head"]) == (2, "argus/task-x", None)
    assert "extra" not in body
    assert "task_id" not in body
    assert changes_body(json.dumps(record(attempt=1)), TASK, ATTEMPT) is None
    assert changes_body(json.dumps(record(task_id="t2")), TASK, ATTEMPT) is None
    assert changes_body(json.dumps(record(v=2)), TASK, ATTEMPT) is None
    assert changes_body("", TASK, ATTEMPT) is None
    assert changes_body("{torn", TASK, ATTEMPT) is None


def test_drops_malformed_entries_and_bounds_the_lists() -> None:
    files: list[Any] = [{"path": f"f{i}", "status": "A"} for i in range(600)]
    body = changes_body(
        json.dumps(record(files=[*files, 5], commits=[{"sha": 1}], untracked="x")),
        TASK,
        ATTEMPT,
    )
    assert body is not None
    assert len(body["files"]) == 500
    assert body["files"][0] == {
        "path": "f0",
        "status": "A",
        "added": None,
        "deleted": None,
        "binary": False,
    }
    assert body["commits"] == []
    assert body["untracked"] == []


async def test_puts_a_new_snapshot_at_most_once_per_10_s_and_never_the_same_twice(
    tmp_path: Path,
) -> None:
    puts: list[dict[str, Any]] = []

    async def put(b: dict[str, Any]) -> None:
        puts.append(b)

    s = Setup(tmp_path, put)
    await s.relay.poll()  # no file yet
    s.write()
    await s.relay.poll()
    await s.relay.poll()  # same snapshot
    assert len(puts) == 1
    s.write(at="2026-10-29T12:00:05.000Z")
    s.t = 5_000
    await s.relay.poll()  # too soon
    assert len(puts) == 1
    s.t = 10_000
    await s.relay.poll()
    assert [p["at"] for p in puts] == [
        "2026-10-29T12:00:00.000Z",
        "2026-10-29T12:00:05.000Z",
    ]


async def test_drain_puts_the_last_snapshot_within_the_servers_5_s_pace(
    tmp_path: Path,
) -> None:
    puts: list[dict[str, Any]] = []

    async def put(b: dict[str, Any]) -> None:
        puts.append(b)

    s = Setup(tmp_path, put)
    s.write()
    await s.relay.poll()
    s.write(at="later")
    s.t = 5_000  # 10 s have not passed, 5 s have
    assert await s.relay.drain(1.0) == 0
    assert [p["at"] for p in puts] == ["2026-10-29T12:00:00.000Z", "later"]


async def test_stops_when_the_claim_is_lost_drops_a_permanent_refusal_retries_the_rest(
    tmp_path: Path,
) -> None:
    nxt: Exception | None = StatusError(422, "validation_failed")
    calls = 0

    async def put(_b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        if nxt:
            raise nxt

    s = Setup(tmp_path, put)
    s.write()
    await s.relay.poll()  # 422: dropped
    await s.relay.poll()
    assert calls == 1
    nxt = StatusError(503)
    s.write(at="b")
    s.t = 20_000
    await s.relay.poll()  # 503: back off, keep it
    s.t = 23_000
    nxt = None
    await s.relay.poll()
    assert calls == 3
    nxt = StatusError(409, "stale_attempt")
    s.write(at="c")
    s.t = 40_000
    await s.relay.poll()
    assert s.relay.stopped
    s.write(at="d")
    s.t = 60_000
    await s.relay.poll()
    assert calls == 4


async def test_never_follows_a_link_and_stops_on_one(tmp_path: Path) -> None:
    calls = 0

    async def put(_b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1

    s = Setup(tmp_path, put)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(record()))
    os.symlink(target, s.file)
    await s.relay.poll()
    assert calls == 0
    assert s.relay.stopped


async def test_refuses_a_hard_linked_file(tmp_path: Path) -> None:
    calls = 0

    async def put(_b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1

    s = Setup(tmp_path, put)
    s.write()
    os.link(s.file, tmp_path / "second-name")
    await s.relay.poll()
    assert calls == 0
    assert s.relay.stopped
