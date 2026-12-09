"""The usage relay: record checks, posting, back-off, auth-rejected reports."""

import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from argus_worker.relays._common import HeldAccountIds, Refused
from argus_worker.relays.usage import (
    USAGE_RELAY_FILE,
    CheckedUsage,
    UsageRelay,
    check_auth_rejected_record,
    check_usage_record,
)

TASK = "t1"
ATTEMPT = 2
HELD = HeldAccountIds(engine="acc-engine", executor="acc-exec")
RUN = "r1:t1:a:codex:claude:s"


def record(over: dict[str, Any] | None = None, **payload: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "v": 1,
        "kind": "usage",
        "source": "delegate",
        "role": "executor",
        "task_id": "t1",
        "attempt": 2,
        "account_id": "acc-exec",
        "payload": {
            "task_id": "t1",
            "model": "m",
            "engine": "claude",
            "measurement": "measured",
            "input_tokens": 3,
            "output_tokens": 4,
            "cached_input_tokens": 0,
            "cost_usd": None,
            "run_key": RUN,
            **payload,
        },
    }
    return {**base, **(over or {})}


def check(rec: object, held: HeldAccountIds = HELD) -> CheckedUsage | Refused:
    return check_usage_record(rec, TASK, ATTEMPT, held)


def test_builds_the_body_field_by_field_and_bills_the_account_held_for_the_role() -> (
    None
):
    c = check(
        record(None, evil="x", rate_limits=[{"pool": "cursor"}], account_id="other")
    )
    assert c == CheckedUsage(
        "acc-exec",
        {
            "task_id": "t1",
            "attempt": 2,
            "model": "m",
            "engine": "claude",
            "role": "executor",
            "measurement": "measured",
            "input_tokens": 3,
            "output_tokens": 4,
            "cached_input_tokens": 0,
            "cost_usd": None,
            "run_key": RUN,
        },
    )


def test_an_executor_without_its_own_lease_runs_on_the_engine_account() -> None:
    c = check(record({"account_id": "acc-engine"}), HeldAccountIds("acc-engine", None))
    assert isinstance(c, CheckedUsage)
    assert c.account_id == "acc-engine"


NO_FIGURES = {
    "input_tokens": None,
    "output_tokens": None,
    "cached_input_tokens": None,
    "cost_usd": None,
}


@pytest.mark.parametrize(
    ("rec", "why"),
    [
        (record({"account_id": "acc-other"}), "account_mismatch"),
        (record({"role": "engine"}), "account_mismatch"),
        (record({"task_id": "t9"}), "other_task"),
        (record({"attempt": 1}), "other_task"),
        (record({"role": "admin"}), "bad_role"),
        (record(None, task_id="t9"), "bad_payload"),
        (record(None, run_key="a b"), "bad_run_key"),
        (record(None, input_tokens=-1), "bad_figures"),
        (record(None, output_tokens=1.5), "bad_figures"),
        (record(None, output_tokens="7"), "bad_figures"),
        (record(None, **NO_FIGURES), "measured_without_figures"),
        (record(None, measurement="not_reported"), "unmeasured_with_figures"),
        (record(None, measurement="guess"), "bad_measurement"),
    ],
)
def test_drops(rec: dict[str, Any], why: str) -> None:
    assert check(rec) == Refused(why)


def test_drops_a_record_when_no_account_is_held_for_the_role() -> None:
    assert check(record({"role": "engine"}), HeldAccountIds(None, None)) == Refused(
        "no_account_held"
    )


def test_keeps_an_unmeasured_run_with_its_reason_and_never_turns_a_missing_figure_into_0() -> (
    None
):
    c = check(
        record(
            None, measurement="not_reported", reason="no_result_object", **NO_FIGURES
        )
    )
    assert isinstance(c, CheckedUsage)
    assert c.body["measurement"] == "not_reported"
    assert c.body["reason"] == "no_result_object"
    assert c.body["input_tokens"] is None
    bad = check(
        record(None, measurement="not_reported", reason="Bad Reason!", **NO_FIGURES)
    )
    assert isinstance(bad, CheckedUsage)
    assert bad.body["reason"] == "unknown"


class StatusError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"http {status}")
        self.status = status


class Setup:
    def __init__(
        self,
        tmp_path: Path,
        post: Callable[[str, dict[str, Any]], Awaitable[object]],
        **extra: Any,
    ) -> None:
        self.dir = tmp_path
        self.file = tmp_path / USAGE_RELAY_FILE
        self.file.write_text("")
        self.t = 0.0
        self.relay = UsageRelay(
            self.file, TASK, ATTEMPT, lambda: HELD, post, now=lambda: self.t, **extra
        )

    def add(self, *recs: object) -> None:
        with self.file.open("a") as f:
            f.write("".join(f"{json.dumps(r)}\n" for r in recs))


async def test_posts_a_record_once_however_often_the_file_is_read(
    tmp_path: Path,
) -> None:
    posted: list[tuple[str, str]] = []

    async def post(i: str, b: dict[str, Any]) -> None:
        posted.append((i, b["run_key"]))

    s = Setup(tmp_path, post)
    s.add(record())
    await s.relay.poll()
    await s.relay.poll()
    assert posted == [("acc-exec", RUN)]
    s.add(record())  # a delegate re-run with the same start is not reposted
    await s.relay.poll()
    assert len(posted) == 1


async def test_waits_for_a_records_newline_before_reading_it(tmp_path: Path) -> None:
    posted: list[str] = []

    async def post(_i: str, b: dict[str, Any]) -> None:
        posted.append(b["run_key"])

    s = Setup(tmp_path, post)
    line = json.dumps(record())
    with s.file.open("a") as f:
        f.write(line[:40])
    await s.relay.poll()
    assert posted == []
    with s.file.open("a") as f:
        f.write(f"{line[40:]}\n")
    await s.relay.poll()
    assert len(posted) == 1


async def test_keeps_the_record_through_503_429_and_network_errors(
    tmp_path: Path,
) -> None:
    outcomes: list[Exception | None] = [
        StatusError(503),
        StatusError(429),
        ConnectionError("fetch failed"),
        None,
    ]
    sent: list[str] = []

    async def post(_i: str, b: dict[str, Any]) -> None:
        o = outcomes.pop(0)
        if o:
            raise o
        sent.append(b["run_key"])

    s = Setup(tmp_path, post)
    s.add(record())
    for _ in range(4):
        await s.relay.poll()
        s.t += 60_000  # past any back-off
    assert sent == [RUN]
    assert s.relay.pending == 0


async def test_does_not_retry_before_the_backoff_has_passed(tmp_path: Path) -> None:
    calls = 0

    async def post(_i: str, _b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        raise StatusError(503)

    s = Setup(tmp_path, post)
    s.add(record())
    await s.relay.poll()
    await s.relay.poll()  # same instant: backing off
    assert calls == 1
    assert s.relay.pending == 1
    s.t += 60_000
    await s.relay.poll()
    assert calls == 2


async def test_drops_a_permanently_refused_record_and_goes_on_with_the_next(
    tmp_path: Path,
) -> None:
    sent: list[str] = []

    async def post(_i: str, b: dict[str, Any]) -> None:
        if b["run_key"] == "a":
            raise StatusError(403)
        if b["run_key"] == "b":
            raise StatusError(422)
        sent.append(b["run_key"])

    s = Setup(tmp_path, post)
    s.add(
        record(None, run_key="a"), record(None, run_key="b"), record(None, run_key="c")
    )
    await s.relay.poll()
    assert sent == ["c"]
    assert (s.relay.stats["posted"], s.relay.stats["dropped"]) == (1, 2)
    assert s.relay.stats["reasons"] == {"http_403": 1, "http_422": 1}


async def test_an_idempotent_repeat_from_the_api_is_the_same_as_a_first_post(
    tmp_path: Path,
) -> None:
    async def post(_i: str, _b: dict[str, Any]) -> None:
        return None

    s = Setup(tmp_path, post)
    s.add(record())
    await s.relay.poll()
    assert s.relay.pending == 0


async def test_drain_posts_what_is_written_and_returns_what_could_not_be_posted(
    tmp_path: Path,
) -> None:
    up = False
    sent: list[str] = []

    async def post(_i: str, b: dict[str, Any]) -> None:
        if not up:
            raise StatusError(503)
        sent.append(b["run_key"])

    s = Setup(tmp_path, post)
    s.add(record())
    assert await s.relay.drain(0.12) == 1
    up = True
    s.t += 60_000
    assert await s.relay.drain(0.5) == 0
    assert len(sent) == 1


async def test_stops_at_a_symlink_instead_of_following_it(tmp_path: Path) -> None:
    posted: list[str] = []

    async def post(_i: str, b: dict[str, Any]) -> None:
        posted.append(b["run_key"])

    s = Setup(tmp_path, post)
    secret = tmp_path / "elsewhere"
    secret.write_text(f"{json.dumps(record())}\n")
    s.file.unlink()
    os.symlink(secret, s.file)
    await s.relay.poll()
    assert posted == []
    assert s.relay.stopped


async def test_a_stale_file_from_another_task_posts_nothing(tmp_path: Path) -> None:
    posted: list[str] = []

    async def post(_i: str, b: dict[str, Any]) -> None:
        posted.append(b["run_key"])

    s = Setup(tmp_path, post)
    s.add(record({"task_id": "t0", "attempt": 1}))
    await s.relay.poll()
    assert posted == []
    assert (
        s.relay.stats["dropped"] == 0
    )  # another task's record is ignored, not an error


def rejected(**over: Any) -> dict[str, Any]:
    base = {
        "v": 1,
        "kind": "auth_rejected",
        "role": "executor",
        "task_id": "t1",
        "attempt": 2,
        "account_id": "acc-exec",
    }
    return {**base, **over}


def test_accepts_only_the_executor_lease_this_host_holds_for_this_attempt() -> None:
    def why(r: object, held: HeldAccountIds = HELD) -> str:
        c = check_auth_rejected_record(r, TASK, ATTEMPT, held)
        return c.why if isinstance(c, Refused) else "ok"

    assert check_auth_rejected_record(rejected(), TASK, ATTEMPT, HELD) == "acc-exec"
    assert why(rejected(role="engine")) == "bad_role"
    assert why(rejected(account_id="acc-engine")) == "account_mismatch"
    assert why(rejected(attempt=1)) == "other_task"
    assert why(rejected(), HeldAccountIds("acc-engine", None)) == "no_account_held"
    assert why(record()) == "not_auth_rejected"


async def test_reports_a_rejected_executor_once_and_never_posts_it_as_usage(
    tmp_path: Path,
) -> None:
    file = tmp_path / USAGE_RELAY_FILE
    reported: list[str] = []
    posted: list[str] = []
    fail = True

    async def post(i: str, _b: dict[str, Any]) -> None:
        posted.append(i)

    async def auth_rejected(i: str) -> None:
        nonlocal fail
        if fail:
            fail = False
            raise ConnectionError("fetch failed")
        reported.append(i)

    t = 0.0
    relay = UsageRelay(
        file,
        TASK,
        ATTEMPT,
        lambda: HELD,
        post,
        auth_rejected=auth_rejected,
        now=lambda: t,
    )
    file.write_text(f"{json.dumps(rejected())}\n{json.dumps(rejected())}\n")
    await relay.poll()  # transient failure: kept
    assert reported == []
    t += 60_000
    await relay.poll()
    assert reported == ["acc-exec"]
    with file.open("a") as f:
        f.write(f"{json.dumps(rejected())}\n")
    await relay.drain(1.0)
    assert reported == ["acc-exec"]
    assert posted == []
