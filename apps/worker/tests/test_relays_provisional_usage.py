"""The provisional usage relay: only the newest revision of each run is posted."""

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from argus_worker.relays._common import HeldAccountIds, Refused
from argus_worker.relays.provisional_usage import (
    PROVISIONAL_RELAY_FILE,
    CheckedProvisional,
    ProvisionalUsageRelay,
    check_provisional_record,
)

TASK = "task-1"
ATTEMPT = 2
HELD = HeldAccountIds(engine="acc-engine", executor="acc-exec")
RUN = "r1:task-1:a:codex:claude:s"


def record(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "v": 1,
        "kind": "usage_provisional",
        "task_id": "task-1",
        "attempt": 2,
        "account_id": "acc-exec",
        "run_key": RUN,
        "engine": "claude",
        "revision": 1,
        "model": "claude-opus-5-5",
        "input_tokens": 10,
        "output_tokens": 2,
        "cached_input_tokens": 30,
    }
    return {**base, **over}


def test_rebuilds_the_body_for_the_executor_account_the_host_leased() -> None:
    assert check_provisional_record(
        record(extra="x"), TASK, ATTEMPT, HELD
    ) == CheckedProvisional(
        "acc-exec",
        {
            "task_id": "task-1",
            "attempt": 2,
            "run_key": RUN,
            "revision": 1,
            "model": "claude-opus-5-5",
            "engine": "claude",
            "input_tokens": 10,
            "output_tokens": 2,
            "cached_input_tokens": 30,
        },
    )
    # An executor without a lease of its own runs on the engine's account.
    engine_only = HeldAccountIds("acc-engine", None)
    got = check_provisional_record(
        record(account_id="acc-engine"), TASK, ATTEMPT, engine_only
    )
    assert isinstance(got, CheckedProvisional)


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        (record(kind="usage"), "not_provisional"),
        (record(task_id="other"), "other_task"),
        (record(attempt=1), "other_task"),
        (record(account_id="acc-engine"), "account_mismatch"),
        (record(run_key="x:task-1"), "bad_run_key"),
        (record(run_key="r1:task-9:a"), "run_mismatch"),
        (record(revision=0), "bad_revision"),
        (record(revision=1.5), "bad_revision"),
        (record(input_tokens=-1), "bad_figures"),
        (record(output_tokens=None), "bad_figures"),
    ],
)
def test_rejects(raw: dict[str, Any], why: str) -> None:
    assert check_provisional_record(raw, TASK, ATTEMPT, HELD) == Refused(why)


def test_rejects_every_record_when_no_account_is_held() -> None:
    got = check_provisional_record(record(), TASK, ATTEMPT, HeldAccountIds(None, None))
    assert got == Refused("no_account_held")


class StatusError(Exception):
    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"http {status}")
        self.status = status
        self.code = code


class Setup:
    def __init__(
        self, tmp_path: Path, post: Callable[[str, dict[str, Any]], Awaitable[object]]
    ) -> None:
        self.file = tmp_path / PROVISIONAL_RELAY_FILE
        self.t = 1_000_000.0
        self.relay = ProvisionalUsageRelay(
            self.file, TASK, ATTEMPT, lambda: HELD, post, now=lambda: self.t
        )

    def add(self, *recs: object) -> None:
        with self.file.open("a") as f:
            f.write("".join(f"{json.dumps(r)}\n" for r in recs))


async def test_posts_only_the_newest_revision_of_each_run_and_never_an_older_one_again(
    tmp_path: Path,
) -> None:
    posted: list[tuple[str, int]] = []

    async def post(_a: str, b: dict[str, Any]) -> None:
        posted.append((b["run_key"], b["revision"]))

    s = Setup(tmp_path, post)
    other = "r1:task-1:a:codex:claude:t"
    s.add(record(), record(revision=2), record(run_key=other, revision=1))
    await s.relay.poll()
    s.add(record(revision=2), record(revision=1), record(revision=3))
    await s.relay.poll()
    assert posted == [(RUN, 2), (other, 1), (RUN, 3)]


async def test_keeps_the_newest_revision_through_a_backoff_and_drops_it_on_another_4xx(
    tmp_path: Path,
) -> None:
    status = 503
    posted: list[int] = []

    async def post(_a: str, b: dict[str, Any]) -> None:
        if status:
            raise StatusError(status)
        posted.append(b["revision"])

    s = Setup(tmp_path, post)
    s.add(record())
    await s.relay.poll()
    s.add(record(revision=2))
    s.t += 60_000
    status = 422
    await s.relay.poll()
    assert s.relay.stats["reasons"] == {"http_422": 1}
    status = 0
    s.add(record(revision=3))
    await s.relay.poll()
    assert posted == [3]


@pytest.mark.parametrize("exc", [StatusError(409, "stale_attempt"), StatusError(401)])
async def test_stops_on_a_lost_claim_and_on_401_posting_nothing_after(
    tmp_path: Path, exc: StatusError
) -> None:
    calls = 0

    async def post(_a: str, _b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        raise exc

    s = Setup(tmp_path, post)
    s.add(record())
    await s.relay.poll()
    assert s.relay.stopped
    s.add(record(revision=2))
    await s.relay.poll()
    assert calls == 1


async def test_drops_foreign_accounts_with_a_reason_and_ignores_other_tasks(
    tmp_path: Path,
) -> None:
    posted: list[dict[str, Any]] = []

    async def post(_a: str, b: dict[str, Any]) -> None:
        posted.append(b)

    s = Setup(tmp_path, post)
    s.add(record(account_id="acc-other"), record(task_id="task-2"))
    await s.relay.poll()
    assert posted == []
    assert s.relay.stats["reasons"] == {"account_mismatch": 1}


async def test_drain_posts_what_is_left_and_after_stop_nothing_more_is_read(
    tmp_path: Path,
) -> None:
    fail = 1
    posted: list[int] = []

    async def post(_a: str, b: dict[str, Any]) -> None:
        nonlocal fail
        if fail > 0:
            fail -= 1
            raise StatusError(503)
        posted.append(b["revision"])

    s = Setup(tmp_path, post)
    s.add(record())
    assert await s.relay.drain(0.06) == 1
    s.t += 60_000
    assert await s.relay.drain(0.5) == 0
    await s.relay.stop()
    s.add(record(revision=2))
    await s.relay.poll()
    assert await s.relay.drain(0.06) == 0
    assert posted == [1]
