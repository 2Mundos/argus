"""Engine-role usage of a native worker reaches `POST /accounts/{id}/usage` once."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_core.tasks import ClaimedTask
from argus_worker.relays._common import HeldAccountIds
from argus_worker.relays.usage import UsageRelay
from argus_worker.sessions.agy import AgyEngine
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.claude import ClaudeEngine
from argus_worker.sessions.codex import CodexEngine
from argus_worker.sessions.engine import EngineSession
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.wiring import ProxySettings, Wiring
from worker_support import task_json

ROOT = Path(__file__).resolve().parents[4]
FIXTURES = ROOT / "packages" / "worker-tools" / "engines" / "fixtures"
NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)
CODEX_OUT = "\n".join(
    json.dumps(e)
    for e in (
        {"type": "thread.started", "thread_id": "th-1"},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "done"},
        },
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 1000,
                "cached_input_tokens": 400,
                "output_tokens": 50,
            },
        },
    )
)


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
    """A real engine's command line and output parser without its container wiring."""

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


def _lease(account_id: str) -> AccountLease:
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


def _task() -> ClaimedTask:
    return ClaimedTask.model_validate(task_json(id="t1", attempt=2))


async def _turn(engine: Any, stdout: str, account: str = "acct-1") -> EngineSession:
    session = EngineSession(_Wrapped(engine), _task(), model="m-1")
    session.attach(
        SessionContext(
            exec=_Exec(stdout),
            leases={"engine": _lease(account)},
            workdir="/ws",
            proxy=ProxySettings(),
            now=lambda: NOW,
        )
    )
    await session.start(_task(), {})
    d = await session.next_directive()
    assert d is not None and d.kind == "complete"
    return session


def _relay(
    root: Path,
    session: EngineSession,
    posts: list[tuple[str, dict[str, Any]]],
    fail: int = 0,
) -> UsageRelay:
    failures = [fail]

    async def post(acct: str, body: Any) -> None:
        if failures[0] > 0:
            failures[0] -= 1
            raise RuntimeError("down")
        posts.append((acct, dict(body)))

    now = [0]

    def clock() -> int:
        now[0] += 60_000
        return now[0]

    return UsageRelay(
        root / "argus-usage.jsonl",
        "t1",
        2,
        lambda: HeldAccountIds(engine="acct-1"),
        post,
        feed=lambda: session.usage_records,
        now=clock,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "fixture", "engine_name", "expected"),
    [
        (
            ClaudeEngine(),
            (FIXTURES / "claude-result.json").read_text(),
            "claude",
            (61637, 18073, 1156589, 0.5325657, "claude-sonnet-5-5"),
        ),
        (CodexEngine(), CODEX_OUT, "codex", (600, 50, 400, None, "m-1")),
        (
            AgyEngine(),
            (FIXTURES / "agy-stream.jsonl").read_text(),
            "agy",
            (900, 60, 300, None, "gemini-3.1-pro"),
        ),
    ],
)
async def test_a_turn_posts_one_usage_body(
    engine: Any,
    fixture: str,
    engine_name: str,
    expected: tuple[Any, ...],
    tmp_path: Path,
) -> None:
    session = await _turn(engine, fixture)
    posts: list[tuple[str, dict[str, Any]]] = []
    relay = _relay(tmp_path, session, posts)
    await relay.drain(timeout_s=1)
    await relay.drain(timeout_s=1)  # a second read never reposts
    inp, out, cached, cost, model = expected
    assert posts == [
        (
            "acct-1",
            {
                "task_id": "t1",
                "attempt": 2,
                "model": model,
                "engine": engine_name,
                "role": "engine",
                "measurement": "measured",
                "input_tokens": inp,
                "output_tokens": out,
                "cached_input_tokens": cached,
                "cost_usd": cost,
                "run_key": "n1:t1:2:engine:1",
            },
        )
    ]


@pytest.mark.asyncio
async def test_a_failed_post_retries_and_an_account_switch_posts_to_the_new_account(
    tmp_path: Path,
) -> None:
    session = await _turn(CodexEngine(), CODEX_OUT, "acct-1")
    session._ctx().leases["engine"] = _lease("acct-2")  # a lease switch after turn 1
    session._ctx().exec = _Exec(CODEX_OUT)
    await session.apply_lease(_lease("acct-2"))
    assert (await session.next_directive()) is not None
    posts: list[tuple[str, dict[str, Any]]] = []
    relay = _relay(tmp_path, session, posts, fail=2)
    assert await relay.drain(timeout_s=5) == 0
    assert [(a, b["run_key"]) for a, b in posts] == [
        ("acct-1", "n1:t1:2:engine:1"),
        ("acct-2", "n1:t1:2:engine:2"),
    ]
