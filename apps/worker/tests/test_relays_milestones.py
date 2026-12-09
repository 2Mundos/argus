"""The milestone relay: record checks against the host's view, posting, back-off."""

import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from argus_worker.relays._common import Refused
from argus_worker.relays.milestones import (
    MILESTONE_RELAY_FILE,
    CheckedMilestone,
    MilestoneRelay,
    check_milestone_record,
)

REPO = "https://forge.example/acme/app"
SHA = "a" * 40
TASK = "task-1"
ATTEMPT = 2


def record(kind: str, data: dict[str, Any], **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "v": 1,
        "task_id": "task-1",
        "attempt": 2,
        "run_key": "r1:task-1:a:codex:claude:s",
        "kind": kind,
        "data": data,
        "message": "ignored",
        "at": "2026-11-11T00:00:00.000Z",
    }
    return {**base, **over}


def commit(**over: Any) -> dict[str, Any]:
    return record("commit_created", {"branch": "feat/x", "sha": SHA}, **over)


def check(rec: object, repo: str | None = REPO) -> CheckedMilestone | Refused:
    return check_milestone_record(rec, TASK, ATTEMPT, repo)


class StatusError(Exception):
    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"http {status}")
        self.status = status
        self.code = code


def test_rebuilds_the_body_and_the_message_itself() -> None:
    c = check(commit(message="Bearer abc"))
    assert isinstance(c, CheckedMilestone)
    assert c.body == {
        "attempt": 2,
        "kind": "commit_created",
        "message": f"Commit {SHA[:7]} created on feat/x",
        "data": {"branch": "feat/x", "sha": SHA},
    }


def test_accepts_every_relayed_kind_matching_the_repository_in_any_casing() -> None:
    ok = [
        record("pr_opened", {"number": 7, "url": f"{REPO}/pulls/7"}),
        record(
            "pr_opened", {"number": 8, "url": "https://FORGE.example/Acme/App/pulls/8"}
        ),
        record("ci_running", {"sha": SHA}),
        record("ci_passed", {"sha": SHA}),
        record("ci_failed", {"sha": SHA}),
        record("gate_failed", {"gate": "lint"}),
        record("looping", {"tool": "Bash", "count": 8}),
    ]
    for r in ok:
        assert isinstance(check(r), CheckedMilestone)


@pytest.mark.parametrize(
    ("rec", "why"),
    [
        (commit(task_id="other"), "other_task"),
        (commit(attempt=1), "other_task"),
        (commit(run_key="x:task-1"), "bad_run_key"),
        (commit(run_key="r1:task-9:a"), "run_mismatch"),
        (record("waiting", {"reason": "x"}), "bad_kind"),
        (record("waiting_input", {}), "bad_kind"),
        (record("deploy", {}), "bad_kind"),
        (record("ci_passed", {"sha": "abc1234"}), "bad_sha"),
        (record("ci_passed", {"sha": "A" * 40}), "bad_sha"),
        (record("ci_passed", {"sha": SHA, "extra": 1}), "bad_data"),
        (record("commit_created", {"sha": SHA}), "bad_data"),
        (record("looping", {"tool": "Bash", "count": 8, "note": "x"}), "bad_data"),
        (record("looping", {"tool": "rm -rf", "count": 8}), "bad_data"),
        (record("gate_failed", {"gate": "g" * 201}), "bad_data"),
        (record("gate_failed", {"gate": "a\nb"}), "bad_data"),
        (record("gate_failed", {"gate": "Bearer abcdef"}), "credential_like"),
        (
            record(
                "pr_opened",
                {"number": 7, "url": "https://x:tok@forge.example/acme/app/pulls/7"},
            ),
            "foreign_repository",
        ),
        (
            record(
                "pr_opened",
                {"number": 7, "url": "https://forge.example/evil/app/pulls/7"},
            ),
            "foreign_repository",
        ),
        (
            record("pr_opened", {"number": 8, "url": f"{REPO}/pulls/7"}),
            "foreign_repository",
        ),
    ],
)
def test_rejects(rec: dict[str, Any], why: str) -> None:
    assert check(rec) == Refused(why)


def test_rejects_a_pull_request_when_the_task_has_no_repository() -> None:
    rec = record("pr_opened", {"number": 7, "url": f"{REPO}/pulls/7"})
    assert check(rec, None) == Refused("foreign_repository")


def test_keys_on_task_attempt_kind_and_data_not_on_run_or_time() -> None:
    a = check(commit())
    b = check(commit(run_key="r1:task-1:z", at="later"))
    assert isinstance(a, CheckedMilestone)
    assert isinstance(b, CheckedMilestone)
    assert a.key == b.key


class Setup:
    def __init__(
        self,
        tmp_path: Path,
        post: Callable[[dict[str, Any]], Awaitable[object]],
        **extra: Any,
    ) -> None:
        self.file = tmp_path / MILESTONE_RELAY_FILE
        self.t = 1_000_000.0
        self.relay = MilestoneRelay(
            self.file, TASK, ATTEMPT, REPO, post, now=lambda: self.t, **extra
        )

    def add(self, *recs: object) -> None:
        with self.file.open("a") as f:
            f.write("".join(f"{json.dumps(r)}\n" for r in recs))


async def test_posts_each_valid_milestone_once_in_order(tmp_path: Path) -> None:
    posted: list[dict[str, Any]] = []

    async def post(b: dict[str, Any]) -> None:
        posted.append(b)

    s = Setup(tmp_path, post)
    s.add(
        commit(),
        record("ci_failed", {"sha": SHA}),
        record("gate_failed", {"gate": "lint"}),
    )
    await s.relay.poll()
    await s.relay.poll()
    assert [b["kind"] for b in posted] == ["commit_created", "ci_failed", "gate_failed"]
    assert posted[0] == {
        "attempt": 2,
        "kind": "commit_created",
        "message": f"Commit {SHA[:7]} created on feat/x",
        "data": {"branch": "feat/x", "sha": SHA},
    }


async def test_does_not_post_a_replayed_record_again_after_a_rewrite(
    tmp_path: Path,
) -> None:
    posted: list[dict[str, Any]] = []

    async def post(b: dict[str, Any]) -> None:
        posted.append(b)

    s = Setup(tmp_path, post)
    s.add(commit())
    await s.relay.poll()
    s.add(commit(run_key="r1:task-1:again"))  # same milestone, another run key
    s.file.write_text(
        f"{json.dumps(commit())}\n{json.dumps(commit())}\n"
    )  # rotated, replayed
    await s.relay.poll()
    assert len(posted) == 1


async def test_does_not_post_a_pull_request_the_channel_already_relayed(
    tmp_path: Path,
) -> None:
    posted: list[dict[str, Any]] = []
    relayed = {f"{REPO}/pulls/7"}

    async def post(b: dict[str, Any]) -> None:
        posted.append(b)

    def on_posted(b: dict[str, Any]) -> None:
        if b["kind"] == "pr_opened":
            relayed.add(str(b["data"]["url"]))

    s = Setup(
        tmp_path,
        post,
        already_posted=lambda b: (
            b["kind"] == "pr_opened" and str(b["data"]["url"]) in relayed
        ),
        on_posted=on_posted,
    )
    s.add(
        record("pr_opened", {"number": 7, "url": f"{REPO}/pulls/7"}),
        record("pr_opened", {"number": 8, "url": f"{REPO}/pulls/8"}),
    )
    await s.relay.poll()
    assert [b["data"]["number"] for b in posted] == [8]
    assert f"{REPO}/pulls/8" in relayed


async def test_keeps_a_record_and_backs_off_on_network_error_429_and_5xx(
    tmp_path: Path,
) -> None:
    answers: list[Exception | None] = [
        ConnectionResetError("ECONNRESET"),
        StatusError(429),
        StatusError(503),
        None,
    ]
    calls = 0

    async def post(_b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        a = answers.pop(0)
        if a:
            raise a

    s = Setup(tmp_path, post)
    s.add(commit())
    await s.relay.poll()
    assert s.relay.pending == 1
    await s.relay.poll()  # same instant: backing off
    assert calls == 1
    for wait in (2_100, 4_100, 8_100):
        s.t += wait
        await s.relay.poll()
    assert calls == 4
    assert s.relay.pending == 0
    assert s.relay.stats["posted"] == 1
    assert s.relay.stats["dropped"] == 0


@pytest.mark.parametrize("code", ["stale_attempt", "not_assignee", "not_claimed"])
async def test_stops_on_a_lost_claim(tmp_path: Path, code: str) -> None:
    async def post(_b: dict[str, Any]) -> None:
        raise StatusError(409, code)

    s = Setup(tmp_path, post)
    s.add(commit())
    await s.relay.poll()
    assert s.relay.stopped
    assert s.relay.pending == 0


async def test_stops_on_401(tmp_path: Path) -> None:
    async def post(_b: dict[str, Any]) -> None:
        raise StatusError(401)

    s = Setup(tmp_path, post)
    s.add(commit())
    await s.relay.poll()
    assert s.relay.stopped


async def test_drops_a_record_for_any_other_4xx(tmp_path: Path) -> None:
    refusals: list[Exception] = [StatusError(422), StatusError(404)]
    posted: list[str] = []

    async def post(b: dict[str, Any]) -> None:
        if refusals:
            raise refusals.pop(0)
        posted.append(b["kind"])

    s = Setup(tmp_path, post)
    s.add(
        commit(),
        record("ci_passed", {"sha": SHA}),
        record("gate_failed", {"gate": "lint"}),
    )
    await s.relay.poll()
    assert not s.relay.stopped
    assert posted == ["gate_failed"]
    assert s.relay.stats["reasons"] == {"http_422": 1, "http_404": 1}


async def test_retries_a_409_that_is_not_a_lost_claim(tmp_path: Path) -> None:
    calls = 0

    async def post(_b: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise StatusError(409, "rate_limited")

    s = Setup(tmp_path, post)
    s.add(commit())
    await s.relay.poll()
    assert not s.relay.stopped
    assert s.relay.pending == 1


async def test_drops_bad_lines_with_a_reason_and_ignores_other_tasks(
    tmp_path: Path,
) -> None:
    posted: list[dict[str, Any]] = []

    async def post(b: dict[str, Any]) -> None:
        posted.append(b)

    s = Setup(tmp_path, post)
    s.file.write_text("not json\n")
    s.add(
        commit(task_id="other"),
        commit(attempt=1),
        record("waiting_input", {}),
        record("ci_passed", {"sha": "short"}),
        commit(),
    )
    with s.file.open("a") as f:
        f.write(f"{'x' * 9000}\n")
    await s.relay.poll()
    assert len(posted) == 1
    assert s.relay.stats["reasons"] == {
        "torn_line": 1,
        "bad_kind": 1,
        "bad_sha": 1,
        "line_too_long": 1,
    }


async def test_stops_when_the_file_is_a_symlink_and_never_reads_through_it(
    tmp_path: Path,
) -> None:
    posted: list[dict[str, Any]] = []

    async def post(b: dict[str, Any]) -> None:
        posted.append(b)

    s = Setup(tmp_path, post)
    target = tmp_path / "elsewhere"
    target.write_text(f"{json.dumps(commit())}\n")
    os.symlink(target, s.file)
    await s.relay.poll()
    assert s.relay.stopped
    assert posted == []


async def test_bounds_the_pending_queue(tmp_path: Path) -> None:
    async def post(_b: dict[str, Any]) -> None:
        raise StatusError(503)

    s = Setup(tmp_path, post)
    for i in range(250):
        s.add(record("gate_failed", {"gate": f"g{i}"}))
    await s.relay.poll()
    assert s.relay.pending == 200


async def test_drain_posts_what_is_left_waiting_out_a_backoff(tmp_path: Path) -> None:
    fail = 1

    async def post(_b: dict[str, Any]) -> None:
        nonlocal fail
        if fail > 0:
            fail -= 1
            raise StatusError(503)

    s = Setup(tmp_path, post)
    s.add(commit())
    assert await s.relay.drain(0.06) == 1
    s.t += 60_000
    assert await s.relay.drain(0.5) == 0
