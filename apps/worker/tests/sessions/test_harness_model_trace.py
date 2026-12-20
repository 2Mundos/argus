"""The native harness reports its model execution and initial selection."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_core.model_trace import ModelTraceReport
from argus_core.tasks import ClaimedTask
from argus_worker.sessions.agy import AgyEngine
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.claude import ClaudeEngine
from argus_worker.sessions.engine import EngineSession
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.wiring import ProxySettings, Wiring
from worker_support import task_json

ROOT = Path(__file__).resolve().parents[4]
FIXTURES = ROOT / "packages" / "worker-tools" / "engines" / "fixtures"
NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)
REV = "ab" * 32


class _Exec:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout

    def allow(self, values: Any) -> None:
        pass

    async def write_file(self, path: str, content: str, mode: str = "600") -> None:
        pass

    async def run(self, argv: Any, **kw: Any) -> ExecResult:
        return ExecResult(0, self.stdout, "")


class _Wrapped:
    def __init__(self, real: Any) -> None:
        self.real = real
        self.name = real.name
        self.resumable = real.resumable

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        return Wiring()

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        pass

    def command(self, run: Any) -> Any:
        return self.real.command(run)

    def parse(self, result: ExecResult, now: datetime) -> Any:
        return self.real.parse(result, now)

    async def close(self) -> None:
        pass


def _lease(account_id: str = "acct-1") -> AccountLease:
    return AccountLease(
        lease_id=f"lease-{account_id}",
        account_id=account_id,
        name="main",
        provider="anthropic",
        kind=AccountKind.API_KEY,
        role="engine",
        credential={},
        proxy=ProxyDelivery(token="pt", base_url="http://127.0.0.1:1/proxy/x"),
    )


def _execution() -> dict[str, Any]:
    selector = {
        "adapter": "claude",
        "provider": "anthropic",
        "model": {"source": "explicit", "id": "m-1"},
    }
    return {
        "version": 1,
        "source": "global",
        "revision": REV,
        "difficulty": "standard",
        "alternative": {
            "id": "alt",
            "mode": "single",
            "runtime": "worker",
            "harness": selector,
        },
        "index": 0,
        "generation": 1,
        "harness": {
            "selector": selector,
            "account_id": "acct-1",
            "model": "m-1",
            "lease_id": "lease-acct-1",
        },
    }


def _task(execution: dict[str, Any] | None) -> ClaimedTask:
    extra = {"execution": execution} if execution is not None else {}
    return ClaimedTask.model_validate(task_json(id="t1", attempt=2, **extra))


async def _turn(task: ClaimedTask) -> EngineSession:
    fixture = (FIXTURES / "claude-result.json").read_text()
    session = EngineSession(_Wrapped(ClaudeEngine()), task, model="m-1")
    session.attach(
        SessionContext(
            exec=_Exec(fixture),
            leases={"engine": _lease()},
            workdir="/ws",
            proxy=ProxySettings(),
            now=lambda: NOW,
        )
    )
    await session.start(task, {})
    directive = await session.next_directive()
    assert directive is not None and directive.kind == "complete"
    return session


@pytest.mark.asyncio
async def test_harness_execution_and_selection_match_the_contract() -> None:
    session = await _turn(_task(_execution()))
    reports = [ModelTraceReport.model_validate(r) for r in session.model_reports]
    assert len(reports) == 2
    assert reports[1].execution_generation == 1
    running, done = reports[0], reports[1]
    (started,) = running.executions
    assert (started.key, started.runtime, started.engine) == (
        "worker:2:1",
        "worker",
        "claude",
    )
    assert (started.state, started.provider, started.account_id) == (
        "running",
        "anthropic",
        "acct-1",
    )
    assert started.configured_model == "m-1"
    assert started.policy_revision == REV
    (selection,) = running.selections
    assert (selection.kind, selection.execution_key) == ("initial", "worker:2:1")
    assert selection.to_model == "m-1" and selection.to_account_id == "acct-1"
    (ended,) = done.executions
    assert (ended.state, ended.observed_model) == ("succeeded", "claude-sonnet-5-5")
    assert ended.evidence == "cli_output"
    assert ended.evidence_reason is None


@pytest.mark.asyncio
async def test_legacy_harness_reports_without_an_execution_contract() -> None:
    session = await _turn(_task(None))
    reports = [ModelTraceReport.model_validate(r) for r in session.model_reports]
    assert all(r.execution_generation is None for r in reports)
    execution = reports[1].executions[0]
    assert (execution.runtime, execution.engine, execution.configured_model) == (
        "worker",
        "claude",
        "m-1",
    )
    assert execution.observed_model == "claude-sonnet-5-5"


@pytest.mark.asyncio
async def test_agy_harness_reports_observed_model_from_init() -> None:
    fixture = (FIXTURES / "agy-stream.jsonl").read_text()
    task = _task(None)
    session = EngineSession(_Wrapped(AgyEngine()), task, model="gemini-3.1-pro")
    lease = AccountLease(
        lease_id="lease-google-1",
        account_id="acct-google-1",
        name="google",
        provider="google",
        kind=AccountKind.API_KEY,
        role="engine",
        credential={},
        proxy=ProxyDelivery(token="pt", base_url=None),
    )
    session.attach(
        SessionContext(
            exec=_Exec(fixture),
            leases={"engine": lease},
            workdir="/ws",
            proxy=ProxySettings(connect_url="http://agent:pw@127.0.0.1:10256"),
            now=lambda: NOW,
        )
    )
    await session.start(task, {})
    directive = await session.next_directive()
    assert directive is not None and directive.kind == "complete"
    reports = [ModelTraceReport.model_validate(r) for r in session.model_reports]
    execution = reports[1].executions[0]
    assert execution.engine == "agy"
    assert execution.observed_model == "gemini-3.1-pro"
    assert execution.evidence == "cli_output"
    assert execution.evidence_reason is None
