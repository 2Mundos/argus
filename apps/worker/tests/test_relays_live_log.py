"""The live log relay (task live log spec 3.1, 3.7, 3.8): pacing, limits, failures."""

import json
from pathlib import Path
from typing import Any

from argus_core.tasks import ClaimedTask
from argus_worker.api_client import ArgusClient
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.relays.live_log import (
    BATCH_MAX_BYTES,
    KEEPALIVE_MAX_SILENCE_MS,
    KEEPALIVE_MS,
    PACE_MS,
    TASK_LOG_RELAY_FILE,
    LiveLogRelay,
)
from argus_worker.sessions.livelog import LiveLines
from worker_support import task_json

TASK = "0b9e2d1c-5a4f-4e3b-9c8d-7f6e5d4c3b2a"
ATTEMPT = 2


class StatusError(Exception):
    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"http {status}")
        self.status = status
        self.code = code


class Clock:
    def __init__(self) -> None:
        self.ms = 1_000_000.0

    def __call__(self) -> float:
        return self.ms


class Poster:
    def __init__(self) -> None:
        self.batches: list[tuple[str, list[str]]] = []
        self.fail: list[Exception] = []

    async def __call__(self, source: str, lines: list[str]) -> None:
        if self.fail:
            raise self.fail.pop(0)
        self.batches.append((source, list(lines)))


def codex_turn(live: LiveLines, *events: dict[str, Any]) -> None:
    for e in events:
        live.feed(json.dumps(e))


def worker_relay(
    live: LiveLines, post: Poster, clock: Clock, secrets: tuple[str, ...] = ()
) -> LiveLogRelay:
    return LiveLogRelay(
        TASK, ATTEMPT, "worker", post, feed=lambda: live, secrets=secrets, now=clock
    )


async def test_worker_lines_post_with_source_worker_redacted_and_paced() -> None:
    live, post, clock = LiveLines(), Poster(), Clock()
    relay = worker_relay(live, post, clock, secrets=("host-token-123456",))
    live.begin("codex", {})
    codex_turn(
        live,
        {"type": "thread.started"},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "using host-token-123456"},
        },
    )
    await relay.poll()
    assert post.batches == [("worker", ["codex started", "using [redacted]"])]
    codex_turn(live, {"type": "turn.completed"})
    await relay.poll()  # inside the pace window: held
    assert len(post.batches) == 1 and relay.pending == 1
    clock.ms += PACE_MS
    await relay.poll()
    assert post.batches[-1] == ("worker", ["codex finished"])


async def test_batches_hold_at_most_200_lines_and_64_kib() -> None:
    live, post, clock = LiveLines(), Poster(), Clock()
    relay = worker_relay(live, post, clock)
    relay._add([f"line {i}" for i in range(450)])
    for _ in range(3):
        await relay.poll()
        clock.ms += PACE_MS
    assert [len(b) for _, b in post.batches] == [200, 200, 50]
    relay._add(["x" * 1900] * 100)  # 190 KB
    while relay.pending:
        await relay.poll()
        clock.ms += PACE_MS
    for _, batch in post.batches[3:]:
        assert sum(len(x.encode()) + 1 for x in batch) <= BATCH_MAX_BYTES < 64 * 1024
    assert sum(len(b) for _, b in post.batches[3:]) == 100


async def test_429_backs_off_and_keeps_the_batch() -> None:
    live, post, clock = LiveLines(), Poster(), Clock()
    relay = worker_relay(live, post, clock)
    relay._add(["a", "b"])
    post.fail = [StatusError(429, "rate_limited")]
    await relay.poll()  # refused: never raises
    assert post.batches == [] and relay.pending == 2
    clock.ms += 1000
    await relay.poll()  # still backing off (2 s)
    assert post.batches == []
    clock.ms += 1000
    await relay.poll()
    assert post.batches == [("worker", ["a", "b"])]


async def test_409_stale_attempt_stops_the_relay_and_any_failure_is_swallowed() -> None:
    live, post, clock = LiveLines(), Poster(), Clock()
    relay = worker_relay(live, post, clock)
    relay._add(["a"])
    post.fail = [RuntimeError("network down")]
    await relay.poll()
    assert not relay.stopped and relay.pending == 1
    clock.ms += 2000
    post.fail = [StatusError(409, "stale_attempt")]
    await relay.poll()
    assert relay.stopped and relay.pending == 0
    relay._add(["later"])
    await relay.poll()
    assert post.batches == []
    assert await relay.drain(timeout_s=0) == 1  # a stopped relay returns at once


async def test_keepalive_while_a_turn_is_silent_but_not_forever_nor_between_turns() -> (
    None
):
    live, post, clock = LiveLines(), Poster(), Clock()
    relay = worker_relay(live, post, clock)
    await relay.poll()  # no turn yet
    live.begin("claude", {})
    await relay.poll()  # the turn starts its silence clock
    clock.ms += KEEPALIVE_MS - 1
    await relay.poll()
    assert post.batches == []
    clock.ms += 1
    await relay.poll()
    assert post.batches == [("worker", ["session alive, 30s since last output"])]
    clock.ms = clock.ms + KEEPALIVE_MAX_SILENCE_MS  # silent for too long: let it stall
    await relay.poll()
    assert len(post.batches) == 1
    live.end()  # between turns: nothing either
    live.begin("claude", {})
    live.end()
    clock.ms += 10 * KEEPALIVE_MS
    await relay.poll()
    assert len(post.batches) == 1


async def test_delegate_lines_post_only_for_this_task_and_attempt(
    tmp_path: Path,
) -> None:
    file = tmp_path / TASK_LOG_RELAY_FILE
    rec = {
        "v": 1,
        "task_id": TASK,
        "attempt": ATTEMPT,
        "lines": ["▸ codex", "token=abc12345678"],
    }
    file.write_text(
        "\n".join(
            json.dumps(r)
            for r in (
                rec,
                {**rec, "attempt": 1, "lines": ["old attempt"]},
                {**rec, "task_id": "other", "lines": ["other task"]},
            )
        )
        + "\n{torn"
    )
    post = Poster()
    relay = LiveLogRelay(TASK, ATTEMPT, "delegate", post, file=file, now=Clock())
    await relay.poll()
    assert post.batches == [("delegate", ["▸ codex", "token=[redacted]"])]


class LogClient(ArgusClient):
    def __init__(self) -> None:
        self.posted: list[tuple[str, int, str, list[str]]] = []

    async def log(
        self, task_id: str, attempt: int, source: str, lines: list[str]
    ) -> None:
        self.posted.append((task_id, attempt, source, lines))


class Session:
    def __init__(self) -> None:
        self.live = LiveLines()
        self.steer_pending = False


async def test_both_sources_are_drained_before_the_terminal_report(
    tmp_path: Path,
) -> None:
    client = LogClient()
    hooks = NativeAttemptHooks(client, group_dir=str(tmp_path), relay_interval_s=3600)
    task = ClaimedTask.model_validate(task_json(TASK, attempt=ATTEMPT))
    session = Session()
    session.steer_pending = True
    hooks.bind_session(session)
    (tmp_path / TASK_LOG_RELAY_FILE).write_text("")
    git_dir = tmp_path / "task-workspaces" / TASK / ".git"
    git_dir.mkdir(parents=True)
    await hooks.on_started(task, "c1", {})
    session.live.begin("claude", {})
    session.live.feed(json.dumps({"type": "result", "is_error": False}))
    with (tmp_path / TASK_LOG_RELAY_FILE).open("a") as f:
        rec = {"v": 1, "task_id": TASK, "attempt": ATTEMPT, "lines": ["delegate done"]}
        f.write(json.dumps(rec) + "\n")
    await hooks.before_terminal(task, "c1", "complete", None)
    got = {(src, tuple(lines)) for _, _, src, lines in client.posted}
    assert ("worker", ("claude finished",)) in got
    assert ("delegate", ("delegate done",)) in got
    # The session's undelivered steer reached the marker `argus-task wait` reads.
    assert (git_dir / "argus" / "interrupt").exists()
    await hooks.after_attempt(task, completed=True)
