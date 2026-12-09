import asyncio
import json

import pytest
from api_support import DONE, FakeClock
from argus_api import reaper
from argus_api.agents import service as agents
from argus_api.agents.service import LOST_AFTER_S
from argus_api.auth import authenticate as auth_authenticate
from argus_api.db import Database
from argus_api.errors import ConflictError, LeaseConflictError, UnauthorizedError
from argus_api.modeltrace import service as modeltrace
from argus_api.tasks import service as tasks
from argus_core.agents import AgentRegister, AgentState, BootstrapTokenCreate, Role
from argus_core.model_trace import ExecutionReport
from argus_core.tasks import TaskCreate
from argus_core.tasks import TaskState as S


async def bootstrap(db: Database, **kw) -> str:
    async with db.write() as tx:
        issued = await agents.create_bootstrap_token(
            tx, BootstrapTokenCreate(**kw), "human:test"
        )
    return issued.token


async def register(db: Database, caps: list[str] | None = None, **kw):
    token = await bootstrap(db, **kw)
    async with db.write() as tx:
        return await agents.register(
            tx, AgentRegister(bootstrap_token=token, capabilities=caps or [])
        )


async def authenticate(db: Database, token: str):
    async with db.read() as conn:
        return await auth_authenticate(conn, token, now=db.now())


async def reap(db: Database) -> reaper.ReapResult:
    async with db.write() as tx:
        return await reaper.reap(tx)


async def claim_one(db: Database, agent_id: str):
    async with db.write() as tx:
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "human:test")
        task = await tasks.claim(tx, agent_id, [])
    assert task is not None
    return task


async def heartbeat(db: Database, agent_id: str, leases=()):
    async with db.write() as tx:
        return await agents.heartbeat(tx, agent_id, list(leases))


async def agent_events(db: Database, agent_id: str, kind: str) -> list[dict]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT data FROM events WHERE subject_id = ? AND kind = ?",
            (agent_id, kind),
        ) as cur,
    ):
        rows = await cur.fetchall()
    return [
        {k: v for k, v in json.loads(r["data"]).items() if k == "reason"} for r in rows
    ]


# -- registration ------------------------------------------------------------------


async def test_register_returns_working_token(db: Database) -> None:
    reg = await register(db, caps=["python"], role=Role.ORCHESTRATOR)
    assert reg.agent.state is AgentState.ACTIVE
    assert reg.agent.role is Role.ORCHESTRATOR
    assert reg.agent.capabilities == ["python"]
    assert reg.token.startswith("argus_agent_")
    identity = await authenticate(db, reg.token)
    assert identity.agent_id == reg.agent.id


async def test_bootstrap_token_is_single_use(db: Database) -> None:
    token = await bootstrap(db)
    async with db.write() as tx:
        await agents.register(tx, AgentRegister(bootstrap_token=token))
    with pytest.raises(UnauthorizedError):
        async with db.write() as tx:
            await agents.register(tx, AgentRegister(bootstrap_token=token))


async def test_bootstrap_token_expires(db: Database, clock: FakeClock) -> None:
    token = await bootstrap(db, ttl_s=60)
    clock.advance(60)
    with pytest.raises(UnauthorizedError):
        async with db.write() as tx:
            await agents.register(tx, AgentRegister(bootstrap_token=token))


async def test_bootstrap_token_cannot_authenticate_requests(db: Database) -> None:
    with pytest.raises(UnauthorizedError):
        await authenticate(db, await bootstrap(db))


# -- heartbeat and leases ----------------------------------------------------------------


async def test_heartbeat_renews_listed_leases(db: Database, clock: FakeClock) -> None:
    reg = await register(db)
    task = await claim_one(db, reg.agent.id)
    clock.advance(100)  # past the 90 s loss threshold, but the heartbeat lands first
    hb = await heartbeat(db, reg.agent.id, [(task.id, task.attempt)])
    assert [r.task_id for r in hb.renewed] == [task.id]
    assert hb.rejected == []
    result = await reap(db)
    assert result.lost_agents == []
    assert result.expired_tasks == []


async def test_reaper_expires_overdue_lease_of_a_live_agent(
    db: Database, clock: FakeClock
) -> None:
    reg = await register(db)
    task = await claim_one(db, reg.agent.id)
    clock.advance(task.lease_ttl_s)
    await heartbeat(db, reg.agent.id)  # alive, but did not renew this lease
    result = await reap(db)
    assert result.expired_tasks == [task.id]
    assert result.lost_agents == []


# -- loss -----------------------------------------------------------------------------


async def test_silent_agent_is_lost_and_everything_is_revoked(
    db: Database, clock: FakeClock
) -> None:
    reg = await register(db, instance_id="inst-1")
    spare_bootstrap = await bootstrap(db, instance_id="inst-1")
    other_instance_bootstrap = await bootstrap(db, instance_id="inst-2")
    task = await claim_one(db, reg.agent.id)

    clock.advance(LOST_AFTER_S - 1)
    assert (await reap(db)).lost_agents == []
    clock.advance(2)
    result = await reap(db)
    assert result.lost_agents == [reg.agent.id]

    async with db.read() as conn:
        agent = await agents.get_agent(conn, reg.agent.id)
        released = await tasks.get_task(conn, task.id)
    assert agent.state is AgentState.LOST
    assert agent.end_reason == "heartbeat timeout"
    assert await agent_events(db, reg.agent.id, "agent.lost") == [
        {"reason": "heartbeat timeout"}
    ]
    assert released.state is S.READY
    assert released.failures == 1
    with pytest.raises(UnauthorizedError):
        await authenticate(db, reg.token)
    # The lost instance cannot register a replacement identity…
    with pytest.raises(UnauthorizedError):
        async with db.write() as tx:
            await agents.register(tx, AgentRegister(bootstrap_token=spare_bootstrap))
    # …while other instances are unaffected.
    async with db.write() as tx:
        await agents.register(
            tx, AgentRegister(bootstrap_token=other_instance_bootstrap)
        )


async def test_lost_is_irreversible(db: Database, clock: FakeClock) -> None:
    reg = await register(db)
    task = await claim_one(db, reg.agent.id)
    clock.advance(LOST_AFTER_S + 1)
    await reap(db)
    with pytest.raises(ConflictError) as err:
        await heartbeat(db, reg.agent.id, [(task.id, task.attempt)])
    assert err.value.code == "agent_lost"
    with pytest.raises(ConflictError):
        async with db.write() as tx:
            await tasks.claim(tx, reg.agent.id, [])


async def test_lost_agent_cannot_write_even_before_its_task_is_reassigned(
    db: Database,
) -> None:
    reg = await register(db)
    task = await claim_one(db, reg.agent.id)
    async with db.write() as tx:  # simulate the loss transaction without expiry
        await tx.conn.execute(
            "UPDATE agents SET state = 'lost', ended_at = ? WHERE id = ?",
            ("2026-01-01T00:00:00.000000Z", reg.agent.id),
        )
    with pytest.raises(LeaseConflictError) as err:
        async with db.write() as tx:
            await tasks.complete(tx, reg.agent.id, task.id, task.attempt, DONE)
    assert err.value.code == "agent_lost"


# -- draining and leaving -------------------------------------------------------------


async def test_draining_agent_finishes_work_but_claims_nothing_new(
    db: Database,
) -> None:
    reg = await register(db)
    task = await claim_one(db, reg.agent.id)
    async with db.write() as tx:
        drained = await agents.drain(tx, reg.agent.id, "human:test")
    assert drained.state is AgentState.DRAINING
    assert drained.claimed_tasks == 1
    async with db.write() as tx:
        await tasks.complete(tx, reg.agent.id, task.id, task.attempt, DONE)
    with pytest.raises(ConflictError) as err:
        async with db.write() as tx:
            await tasks.claim(tx, reg.agent.id, [])
    assert err.value.code == "agent_draining"


async def test_leave_ends_identity_and_releases_tasks(db: Database) -> None:
    reg = await register(db)
    task = await claim_one(db, reg.agent.id)
    async with db.write() as tx:
        left = await agents.leave(tx, reg.agent.id)
    assert left.state is AgentState.GONE
    assert left.claimed_tasks == 0
    async with db.read() as conn:
        assert (await tasks.get_task(conn, task.id)).state is S.READY
    with pytest.raises(UnauthorizedError):
        await authenticate(db, reg.token)


async def test_agent_that_left_after_its_task_is_never_reported_lost(
    db: Database, clock: FakeClock
) -> None:
    reg = await register(db, instance_id="inst-1")
    task = await claim_one(db, reg.agent.id)
    async with db.write() as tx:
        await tasks.complete(tx, reg.agent.id, task.id, task.attempt, DONE)
    async with db.write() as tx:
        await agents.leave(tx, reg.agent.id)
    clock.advance(LOST_AFTER_S + 1)
    assert (await reap(db)).lost_agents == []
    async with db.read() as conn:
        agent = await agents.get_agent(conn, reg.agent.id)
    assert agent.state is AgentState.GONE
    assert agent.end_reason == "left"
    assert await agent_events(db, reg.agent.id, "agent.lost") == []


async def test_reaper_loop_runs_passes_and_survives_errors(
    db: Database, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = await register(db)
    clock.advance(LOST_AFTER_S + 1)
    real_reap, calls = reaper.reap, []
    third_pass = asyncio.Event()

    async def flaky_reap(tx, local=None, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("transient")
        if len(calls) == 3:
            third_pass.set()  # the second pass has committed
        return await real_reap(tx, local, **kw)

    monkeypatch.setattr(reaper, "reap", flaky_reap)
    loop = asyncio.create_task(reaper.run(db, interval=0.01))
    try:
        await third_pass.wait()
    finally:
        loop.cancel()
    async with db.read() as conn:
        assert (await agents.get_agent(conn, reg.agent.id)).state is AgentState.LOST


async def test_agent_read_reports_claimed_project_and_latest_delegate_model(
    db: Database,
) -> None:
    busy = await register(db)
    idle = await register(db)
    task = await claim_one(db, busy.agent.id)
    async with db.write() as tx:
        # A harness run and a newer delegate run: the delegate layer wins, and
        # its provider is derived from the executor when none was reported.
        await modeltrace.record_execution(
            tx,
            busy.agent.id,
            task.id,
            task.attempt,
            ExecutionReport(
                key="harness-1",
                layer="harness",
                state="running",
                engine="claude",
                observed_model="claude-opus-4-5",
                evidence="cli_output",
            ),
        )
        await modeltrace.record_execution(
            tx,
            busy.agent.id,
            task.id,
            task.attempt,
            ExecutionReport(
                key="delegate-1",
                layer="delegate",
                state="running",
                executor="codex",
                configured_model="gpt-5-codex",
            ),
        )
    async with db.read() as conn:
        listed = {a.id: a for a in await agents.list_agents(conn)}
        got = await agents.get_agent(conn, busy.agent.id)
    me = listed[busy.agent.id]
    assert me.current_project == "demo"
    assert (me.provider, me.model, me.model_observed) == (
        "openai",
        "gpt-5-codex",
        False,
    )
    assert (got.provider, got.model) == ("openai", "gpt-5-codex")
    other = listed[idle.agent.id]
    assert other.current_project is None
    assert (other.provider, other.model, other.model_observed) == (None, None, False)


async def test_agent_read_falls_back_to_harness_run(db: Database) -> None:
    reg = await register(db)
    task = await claim_one(db, reg.agent.id)
    async with db.write() as tx:
        await modeltrace.record_execution(
            tx,
            reg.agent.id,
            task.id,
            task.attempt,
            ExecutionReport(
                key="harness-1",
                layer="harness",
                state="running",
                engine="agy",
                provider="google",
                requested_model="gemini-3-pro",
            ),
        )
    async with db.read() as conn:
        me = await agents.get_agent(conn, reg.agent.id)
    assert (me.provider, me.model, me.model_observed) == (
        "google",
        "gemini-3-pro",
        False,
    )
