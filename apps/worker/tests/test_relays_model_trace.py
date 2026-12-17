"""Model trace relay: delegate rows, account stamping, harness feed and drain."""

import json
from pathlib import Path
from typing import Any

from argus_core.accounts import AccountLease
from argus_core.model_trace import ModelTraceReport
from argus_core.tasks import ClaimedTask
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.relays._common import HeldAccountIds
from argus_worker.relays.live_log import TASK_LOG_RELAY_FILE
from argus_worker.relays.model_trace import ModelTraceRelay
from worker_support import lease_json, task_json

TASK = "task-1"
ATTEMPT = 2
REV = "ab" * 32


class Poster:
    def __init__(self) -> None:
        self.reports: list[dict[str, Any]] = []
        self.fail: list[Exception] = []

    async def __call__(self, report: ModelTraceReport) -> None:
        if self.fail:
            raise self.fail.pop(0)
        self.reports.append(report.model_dump(mode="json", exclude_none=True))


def execution(key: str = "d1", **kw: Any) -> dict[str, Any]:
    return {
        "key": key,
        "layer": "delegate",
        "state": "running",
        "runtime": "argus-delegate",
        "executor": "claude",
        "provider": "anthropic",
        "requested_model": "claude-sonnet-5-5",
        "configured_model": "claude-sonnet-5-5",
        "policy_revision": REV,
        **kw,
    }


def selection(key: str = "s1", **kw: Any) -> dict[str, Any]:
    return {
        "key": key,
        "layer": "delegate",
        "kind": "initial",
        "reason_code": "policy",
        "to_model": "claude-sonnet-5-5",
        "execution_key": "d1",
        "policy_revision": REV,
        **kw,
    }


async def test_delegate_records_are_filtered_capped_and_account_stamped(
    tmp_path: Path,
) -> None:
    file = tmp_path / TASK_LOG_RELAY_FILE
    rows = [
        execution("d1", account_id="forged", layer="harness"),
        *[execution(f"d{i}") for i in range(1, 25)],
    ]
    selections = [selection(f"s{i}") for i in range(1, 24)]
    rec = {
        "v": 1,
        "task_id": TASK,
        "attempt": ATTEMPT,
        "models": {"executions": rows, "selections": selections},
    }
    file.write_text(
        "\n".join(
            json.dumps(r)
            for r in (
                rec,
                {**rec, "attempt": 1},
                {**rec, "task_id": "other"},
                {"v": 1, "task_id": TASK, "attempt": ATTEMPT, "lines": ["not models"]},
                {
                    "v": 1,
                    "task_id": TASK,
                    "attempt": ATTEMPT,
                    "models": {"executions": [{"layer": "delegate"}]},
                },
            )
        )
        + "\n{torn\n"
    )
    post = Poster()
    relay = ModelTraceRelay(
        TASK,
        ATTEMPT,
        lambda: HeldAccountIds(engine="engine-acct", executor="executor-acct"),
        post,
        file=file,
    )
    await relay.poll()
    (report,) = post.reports
    assert report["attempt"] == ATTEMPT
    assert report["executions"] == [
        {
            **execution(f"d{i}", account_id="executor-acct"),
            "evidence": "not_reported",
        }
        for i in range(1, 21)
    ]
    assert report["selections"] == [
        {
            **selection(f"s{i}", to_account_id="executor-acct"),
            "alternatives": [],
            "outcome": "unknown",
        }
        for i in range(1, 21)
    ]
    assert relay.stats["reasons"].get("torn_line") == 1


async def test_delegate_records_fall_back_to_engine_account_and_skip_empty(
    tmp_path: Path,
) -> None:
    file = tmp_path / TASK_LOG_RELAY_FILE
    rec = {
        "v": 1,
        "task_id": TASK,
        "attempt": ATTEMPT,
        "models": {"executions": [execution(account_id="forged")]},
    }
    file.write_text(json.dumps(rec) + "\n")
    post = Poster()
    relay = ModelTraceRelay(
        TASK,
        ATTEMPT,
        lambda: HeldAccountIds(engine="engine-acct"),
        post,
        file=file,
    )
    await relay.poll()
    assert post.reports[0]["executions"][0]["account_id"] == "engine-acct"


class _Client:
    def __init__(self) -> None:
        self.posted: list[tuple[str, ModelTraceReport]] = []

    async def report_models(self, task_id: str, report: ModelTraceReport) -> None:
        self.posted.append((task_id, report))


class _Session:
    def __init__(self, reports: list[dict[str, Any]]) -> None:
        self.model_reports = reports


async def test_harness_feed_and_delegate_file_are_drained_before_terminal(
    tmp_path: Path,
) -> None:
    session = _Session(
        [
            {
                "attempt": ATTEMPT,
                "executions": [
                    {
                        "key": "worker:2:1",
                        "layer": "harness",
                        "state": "running",
                        "runtime": "worker",
                        "engine": "claude",
                        "provider": "anthropic",
                        "account_id": "engine-acct",
                        "configured_model": "m-1",
                        "evidence": "not_reported",
                    }
                ],
                "selections": [
                    {
                        "key": "worker:2:1:initial",
                        "layer": "harness",
                        "kind": "initial",
                        "reason_code": "policy",
                        "to_model": "m-1",
                        "execution_key": "worker:2:1",
                    }
                ],
            }
        ]
    )
    client = _Client()
    hooks = NativeAttemptHooks(client, group_dir=str(tmp_path), relay_interval_s=3600)
    hooks.bind_session(session)
    file = tmp_path / TASK_LOG_RELAY_FILE
    file.write_text(
        json.dumps(
            {
                "v": 1,
                "task_id": TASK,
                "attempt": ATTEMPT,
                "models": {"executions": [execution()]},
            }
        )
        + "\n"
    )
    task = ClaimedTask.model_validate(task_json(TASK, attempt=ATTEMPT))
    lease = AccountLease.model_validate(lease_json("engine", "engine-acct"))
    await hooks.on_started(task, "c1", {"engine": lease})
    await hooks.before_terminal(task, "c1", "complete", "done")
    assert [r.executions[0].layer for _, r in client.posted] == [
        "harness",
        "delegate",
    ]
    assert client.posted[1][1].executions[0].account_id == "engine-acct"
    await hooks.after_attempt(task, completed=True)


async def test_retry_keeps_the_report_and_claim_lost_stops() -> None:
    class Down(Exception):
        pass

    class StatusError(Exception):
        def __init__(self, status: int, code: str) -> None:
            super().__init__(str(status))
            self.status = status
            self.code = code

    now = [0]

    def clock() -> int:
        now[0] += 60_000
        return now[0]

    feed = [
        {
            "attempt": ATTEMPT,
            "executions": [execution_with_layer("worker:2:1")],
        }
    ]
    post = Poster()
    post.fail = [Down(), StatusError(409, "stale_attempt")]
    relay = ModelTraceRelay(
        TASK,
        ATTEMPT,
        lambda: HeldAccountIds(engine="engine-acct"),
        post,
        feed=lambda: feed,
        now=clock,
    )
    await relay.poll()
    assert relay.pending == 1 and post.reports == []
    await relay.poll()
    assert relay.stopped and relay.pending == 0
    assert post.reports == []


def execution_with_layer(key: str) -> dict[str, Any]:
    return {
        "key": key,
        "layer": "harness",
        "state": "running",
        "runtime": "worker",
        "engine": "claude",
        "evidence": "not_reported",
    }
