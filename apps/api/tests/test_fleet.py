from dataclasses import replace
from pathlib import Path

import pytest
from api_support import DONE, FakeClock, FakeTarget
from argus_api.agents import service as agents
from argus_api.auth import Identity
from argus_api.db import Database, ts
from argus_api.decisions import service as decisions
from argus_api.errors import ConflictError, NotFoundError, UnauthorizedError
from argus_api.fleet import service as fleet
from argus_api.fleet.reconciler import FleetSettings, reconcile_pool
from argus_api.fleet.targets import TargetRegistry, container_name
from argus_api.reaper import reap
from argus_api.tasks import service as tasks
from argus_core.agents import AgentRegister
from argus_core.auth import Scope
from argus_core.decisions import DecisionAnswer
from argus_core.fleet import Pool, PoolUpsert
from argus_core.tasks import TaskCreate

SETTINGS = FleetSettings(argus_url="http://argus.test:8000", max_starts_in_flight=64)
ADMIN = Identity("t", Scope.ADMIN, None, "test")


@pytest.fixture
def target() -> FakeTarget:
    return FakeTarget()


@pytest.fixture
def registry(target: FakeTarget) -> TargetRegistry:
    r = TargetRegistry()
    r.override("docker", None, target)
    return r


async def make_pool(db: Database, desired: int, max_replicas: int = 5, **kw) -> None:
    async with db.write() as tx:
        await fleet.upsert_pool(
            tx,
            "web",
            PoolUpsert(
                image="worker:1",
                desired_replicas=desired,
                max_replicas=max_replicas,
                **kw,
            ),
            "admin:test",
        )


async def tick(db: Database, registry: TargetRegistry, settings=SETTINGS) -> None:
    await reconcile_pool(db, "web", registry, settings)


async def instances(db: Database, include_terminated: bool = False):
    async with db.read() as conn:
        return await fleet.list_instances(conn, "web", include_terminated)


async def register_from(db: Database, target: FakeTarget, name: str) -> str:
    """What the worker in the container does: redeem its bootstrap token."""
    token = target.specs[name].env["ARGUS_BOOTSTRAP_TOKENS"].split(",")[0]
    async with db.write() as tx:
        reg = await agents.register(tx, AgentRegister(bootstrap_token=token))
    return reg.agent.id


async def scale(db: Database, desired: int, scope: Scope = Scope.ADMIN):
    async with db.write() as tx:
        return await fleet.scale(tx, "web", desired, "test", scope)


# -- scaling up ---------------------------------------------------------------------


async def test_scale_up_starts_instances_with_working_bootstrap_tokens(
    db: Database, registry: TargetRegistry, target: FakeTarget
) -> None:
    await make_pool(db, desired=2, capabilities=["python"], env={"MODE": "x"})
    await tick(db, registry)
    assert [i.state for i in await instances(db)] == ["reserved", "reserved"]
    await tick(db, registry)  # the listing confirms both
    live = await instances(db)
    assert [i.state for i in live] == ["running", "running"]
    assert len(target.started) == 2
    spec = target.specs[live[0].provider_ref]
    assert spec.env["ARGUS_URL"] == "http://argus.test:8000"
    assert (spec.env["ARGUS_CAPABILITIES"], spec.env["MODE"]) == ("python", "x")
    agent_id = await register_from(db, target, live[0].provider_ref)
    async with db.read() as conn:
        assert (await agents.get_agent(conn, agent_id)).instance_id == live[0].id
    await tick(db, registry)
    assert len(target.started) == 2  # converged: nothing more to do


async def test_no_public_url_means_no_starts(
    db: Database, registry: TargetRegistry
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry, FleetSettings(argus_url=None, max_starts_in_flight=64))
    async with db.read() as conn:
        pool = await fleet.get_pool(conn, "web")
    assert (pool.status, pool.live_instances) == ("failing", 0)
    assert "ARGUS_PUBLIC_URL" in (pool.last_error or "")


async def test_ambiguous_start_never_creates_a_second_container(
    db: Database, registry: TargetRegistry, target: FakeTarget, clock: FakeClock
) -> None:
    await make_pool(db, desired=1)
    target.ambiguous_start = True
    await tick(db, registry)
    [inst] = await instances(db)
    assert inst.state == "reserved"  # unknown outcome: slot kept, not confirmed
    assert inst.last_error
    target.ambiguous_start = False
    clock.advance(5)
    await tick(db, registry)  # the lookup finds it
    [inst] = await instances(db)
    assert inst.state == "running"
    assert len(target.containers) == 1


async def test_failing_starts_back_off(
    db: Database, registry: TargetRegistry, target: FakeTarget, clock: FakeClock
) -> None:
    await make_pool(db, desired=1)
    target.fail_start = True
    await tick(db, registry)
    await tick(db, registry)  # too soon to retry
    [inst] = await instances(db)
    assert inst.start_attempts == 1
    clock.advance(5)
    await tick(db, registry)
    [inst] = await instances(db)
    assert inst.start_attempts == 2
    async with db.read() as conn:
        assert (await fleet.get_pool(conn, "web")).status == "failing"


# -- provider failures ------------------------------------------------------------------


async def test_unreachable_target_changes_nothing(
    db: Database, registry: TargetRegistry, target: FakeTarget
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry)
    await tick(db, registry)  # confirmed running
    target.reachable = False
    await scale(db, 3)
    await tick(db, registry)
    async with db.read() as conn:
        pool = await fleet.get_pool(conn, "web")
    assert (pool.status, pool.live_instances) == ("unreachable", 1)
    [inst] = await instances(db)
    assert inst.state == "running"  # not presumed dead
    target.reachable = True
    await tick(db, registry)
    assert len(await instances(db)) == 3


async def test_lost_agent_terminates_and_keeps_the_slot_until_confirmed(
    db: Database, registry: TargetRegistry, target: FakeTarget, clock: FakeClock
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry)
    await tick(db, registry)  # confirmed running
    [inst] = await instances(db)
    agent_id = await register_from(db, target, inst.provider_ref)
    clock.advance(91)
    async with db.write() as tx:
        assert (await reap(tx)).lost_agents == [agent_id]
    target.fail_stop = True
    await tick(db, registry)
    [inst] = await instances(db)
    assert inst.state == "terminating"
    assert len(await instances(db)) == 1  # no replacement while unconfirmed
    await tick(db, registry)  # stop retried, still failing
    assert len(await instances(db)) == 1
    target.fail_stop = False
    await tick(db, registry)  # stop succeeds; not yet confirmed
    [still] = await instances(db)
    assert still.id == inst.id
    await tick(db, registry)  # the listing confirms it is gone; replace it
    live = await instances(db)
    assert len(live) == 1
    assert live[0].id != inst.id


async def test_unexpected_exit_ends_agents_and_replaces(
    db: Database, registry: TargetRegistry, target: FakeTarget
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry)
    await tick(db, registry)  # confirmed running
    [inst] = await instances(db)
    agent_id = await register_from(db, target, inst.provider_ref)
    async with db.write() as tx:
        token = (await agents.create_bootstrap_token(tx, _boot(inst.id), "t")).token
    target.exit(inst.provider_ref, code=137)
    await tick(db, registry)
    [old] = [i for i in await instances(db, True) if i.id == inst.id]
    assert (old.state, old.exit_reason) == ("terminated", "exited (137)")
    async with db.read() as conn:
        assert (await agents.get_agent(conn, agent_id)).state == "lost"
    with pytest.raises(UnauthorizedError):  # the instance's spare bootstrap is revoked
        async with db.write() as tx:
            await agents.register(tx, AgentRegister(bootstrap_token=token))
    assert inst.provider_ref not in target.containers  # exited container removed
    assert len(await instances(db)) == 1  # replacement


async def test_restart_during_termination_continues(
    db: Database, target: FakeTarget
) -> None:
    await make_pool(db, desired=1)
    first = TargetRegistry()
    first.override("docker", None, target)
    await tick(db, first)
    [inst] = await instances(db)
    async with db.write() as tx:
        await fleet.request_termination(tx, inst.id, "test")
    target.fail_stop = True
    await tick(db, first)
    # Argus restarts: fresh registry and reconciler, same database and provider.
    target.fail_stop = False
    second = TargetRegistry()
    second.override("docker", None, target)
    await tick(db, second)
    await tick(db, second)
    assert [i.state for i in await instances(db, True) if i.id == inst.id] == [
        "terminated"
    ]


# -- scaling down -----------------------------------------------------------------------


async def test_scale_down_drains_idle_and_spares_busy(
    db: Database, registry: TargetRegistry, target: FakeTarget
) -> None:
    await make_pool(db, desired=2)
    await tick(db, registry)
    a, b = await instances(db)
    agent_a = await register_from(db, target, a.provider_ref)
    agent_b = await register_from(db, target, b.provider_ref)
    async with db.write() as tx:  # agent_b is busy
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "admin:test")
        task = await tasks.claim(tx, agent_b, [])
    assert task is not None
    await scale(db, 1)
    await tick(db, registry)
    async with db.read() as conn:
        states = {
            i: (await agents.get_agent(conn, i)).state for i in (agent_a, agent_b)
        }
    assert states == {agent_a: "draining", agent_b: "active"}
    async with db.write() as tx:
        await agents.leave(tx, agent_a)  # the drained worker exits cleanly
    await tick(db, registry)  # all its agents left: stop the container
    await tick(db, registry)  # confirmed
    live = await instances(db)
    assert [i.id for i in live] == [b.id]
    async with db.write() as tx:  # busy work finished undisturbed
        await tasks.complete(tx, agent_b, task.id, task.attempt, DONE)


async def test_agent_never_registers(
    db: Database, registry: TargetRegistry, target: FakeTarget, clock: FakeClock
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry)
    await tick(db, registry)  # confirmed running
    clock.advance(301)
    await tick(db, registry)
    [inst] = await instances(db)
    assert (inst.state, inst.exit_reason) == (
        "terminating",
        "no agent registered in time",
    )


async def test_orphan_containers_are_stopped(
    db: Database, registry: TargetRegistry, target: FakeTarget
) -> None:
    await make_pool(db, desired=0)
    target.containers[container_name("ghost")] = {
        "instance_id": "ghost",
        "pool": "web",
        "status": "running",
        "exit_code": None,
    }
    await tick(db, registry)
    assert target.stopped == [container_name("ghost")]


# -- the cap and the policy gate -----------------------------------------------------------


async def test_orchestrator_above_cap_needs_a_human(
    db: Database, registry: TargetRegistry
) -> None:
    await make_pool(db, desired=1, max_replicas=2)
    pool, decision_id = await scale(db, 2, Scope.ORCHESTRATOR)
    assert (pool.desired_replicas, decision_id) == (2, None)
    pool, decision_id = await scale(db, 6, Scope.ORCHESTRATOR)
    assert decision_id is not None
    assert (pool.desired_replicas, pool.max_replicas) == (2, 2)
    async with db.write() as tx:
        await decisions.answer(tx, decision_id, DecisionAnswer(choice="approve"), ADMIN)
    async with db.read() as conn:
        pool = await fleet.get_pool(conn, "web")
    assert (pool.desired_replicas, pool.max_replicas) == (6, 6)


def _boot(instance_id: str):
    from argus_core.agents import BootstrapTokenCreate

    return BootstrapTokenCreate(instance_id=instance_id)


async def test_crash_looping_instances_back_off(
    db: Database, registry: TargetRegistry, target: FakeTarget, clock: FakeClock
) -> None:
    await make_pool(db, desired=1)

    async def crash_once() -> None:
        await tick(db, registry)  # start (or replace)
        [inst] = await instances(db)
        clock.advance(3)  # dies within seconds of starting
        target.exit(inst.provider_ref, code=1)
        await tick(db, registry)  # confirmed exited; maybe replaced

    for _ in range(3):
        await crash_once()
    started = len(target.started)
    await tick(db, registry)
    assert len(target.started) == started  # held: three quick crashes in a row
    async with db.read() as conn:
        pool = await fleet.get_pool(conn, "web")
    assert pool.status == "failing"
    assert "exited within a minute" in (pool.last_error or "")
    clock.advance(11)  # the first hold is 10 s
    await tick(db, registry)
    assert len(target.started) == started + 1


def test_agent_name_prefers_assigned_mythology_word() -> None:
    from argus_api.fleet.runtimes import agent_name

    assert agent_name("web", "deadbeef-1", "atlas") == "atlas"
    assert agent_name("web", "deadbeef-1", None) == "web-deadbeef"


async def test_two_workers_get_distinct_mythology_names(
    db: Database, registry: TargetRegistry
) -> None:
    from argus_api.fleet.names import WORDS

    await make_pool(db, desired=2, max_replicas=2)
    await tick(db, registry)
    async with (
        db.read() as conn,
        conn.execute("SELECT agent_name FROM instances WHERE pool = 'web'") as cur,
    ):
        names = {r["agent_name"] for r in await cur.fetchall()}
    assert len(names) == 2 and names <= set(WORDS)


async def test_plain_pool_gets_no_model_policy_env(
    db: Database, registry: TargetRegistry, target: FakeTarget, tmp_path: Path
) -> None:
    await make_pool(db, 1)
    settings = replace(SETTINGS, model_policy_path=tmp_path / "model-policy.json")
    await tick(db, registry, settings)
    [spec] = target.specs.values()
    assert "ARGUS_MODEL_POLICY" not in spec.env


async def test_exits_after_a_drain_are_not_crashes(
    db: Database, registry: TargetRegistry, target: FakeTarget, clock: FakeClock
) -> None:
    """A drained host may exit non-zero (SIGTERM) soon after starting."""
    await make_pool(db, desired=1)
    for _ in range(4):
        await tick(db, registry)
        [inst] = await instances(db)
        async with db.write() as tx:
            await tx.conn.execute(
                "UPDATE instances SET draining = 1 WHERE id = ?", (inst.id,)
            )
        clock.advance(2)
        target.exit(inst.provider_ref, code=143)
        await tick(db, registry)
    # Four drained exits, each replaced at once: five starts, never held (three
    # real crashes would have held the fourth).
    assert len(target.started) == 5
    async with db.read() as conn:
        assert (await fleet.get_pool(conn, "web")).status == "ok"


async def test_operator_recycle_is_not_a_crash(
    db: Database, registry: TargetRegistry, target: FakeTarget, clock: FakeClock
) -> None:
    """Both replicas stopped cleanly (exit 0, SIGTERM handled), twice inside the window."""
    await make_pool(db, desired=2)
    await tick(db, registry)
    for _ in range(2):
        for inst in await instances(db):
            clock.advance(2)
            target.exit(inst.provider_ref, code=0)
        await tick(db, registry)  # confirmed stopped; replaced at once
        await tick(db, registry)
    assert len(target.started) == 6
    async with db.read() as conn:
        pool = await fleet.get_pool(conn, "web")
    assert pool.status == "ok"
    assert pool.last_error is None


def _pool_from_upsert(name: str, upsert: PoolUpsert, **overrides: object) -> Pool:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    return Pool(
        name=name,
        status="ok",
        last_error=None,
        live_instances=0,
        created_at=now,
        updated_at=now,
        version="v1",
        **{**upsert.model_dump(), **overrides},
    )


# -- termination notifications (workspace-cleanup.spec.md 3.2) --------------------------


async def test_confirmed_termination_notifies_after_commit(
    db: Database, registry: TargetRegistry, target: FakeTarget
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry)
    [inst] = await instances(db)
    seen: list[str] = []

    def on_terminated(instance_id: str) -> None:
        assert db.write_held_for() == 0  # never inside the write transaction
        assert inst.provider_ref not in target.containers  # exited one removed
        seen.append(instance_id)

    await reconcile_pool(db, "web", registry, SETTINGS, on_terminated)
    assert seen == []  # running
    target.exit(inst.provider_ref, code=1)
    await reconcile_pool(db, "web", registry, SETTINGS, on_terminated)
    assert seen == [inst.id]
    [old] = [i for i in await instances(db, True) if i.id == inst.id]
    assert old.state == "terminated"


async def test_rolled_back_pass_does_not_notify(
    db: Database,
    registry: TargetRegistry,
    target: FakeTarget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet import reconciler

    await make_pool(db, desired=1)
    await tick(db, registry)
    [inst] = await instances(db)
    target.exit(inst.provider_ref, code=1)

    async def boom(*args: object) -> list:
        raise RuntimeError("after confirm_terminated, before commit")

    monkeypatch.setattr(reconciler, "_scale", boom)
    seen: list[str] = []
    with pytest.raises(RuntimeError):
        await reconcile_pool(db, "web", registry, SETTINGS, seen.append)
    assert seen == []
    [cur] = [i for i in await instances(db, True) if i.id == inst.id]
    # Start leaves the row reserved until a listing confirms it; either live
    # state proves the rolled-back pass did not terminate.
    assert cur.state in ("reserved", "running")
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT count(*) AS n FROM events WHERE subject_id = ?"
            " AND kind = 'instance.terminated'",
            (inst.id,),
        ) as cur_ev,
    ):
        row = await cur_ev.fetchone()
        assert row is not None
        assert row["n"] == 0


async def test_terminating_does_not_notify_until_confirmed(
    db: Database, registry: TargetRegistry, target: FakeTarget
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry)
    [inst] = await instances(db)
    async with db.write() as tx:
        await fleet.request_termination(tx, inst.id, "test")
    target.fail_stop = True
    seen: list[str] = []
    await reconcile_pool(db, "web", registry, SETTINGS, seen.append)
    await reconcile_pool(db, "web", registry, SETTINGS, seen.append)
    [cur] = [i for i in await instances(db, True) if i.id == inst.id]
    assert cur.state == "terminating"
    assert seen == []  # the container may still exist
    target.fail_stop = False
    await reconcile_pool(db, "web", registry, SETTINGS, seen.append)  # stops it
    await reconcile_pool(db, "web", registry, SETTINGS, seen.append)  # confirms
    assert seen == [inst.id]


def test_only_the_system_pool_runs_as_orchestrator() -> None:
    """internal-orchestrator.spec.md 3.1: the host picks persona and MCP by role."""
    from argus_api.fleet.runtimes import container_spec

    pool = _pool_from_upsert("web", PoolUpsert(image="worker:1", max_replicas=1))
    worker = container_spec(pool, "i-1", ["argus_boot_x"], "http://argus")
    assert "ARGUS_AGENT_ROLE" not in worker.env
    system = pool.model_copy(update={"system": "orchestrator"})
    orchestrator = container_spec(system, "i-1", ["argus_boot_x"], "http://argus")
    assert orchestrator.env["ARGUS_AGENT_ROLE"] == "orchestrator"


# -- delete -----------------------------------------------------------------------


async def test_delete_pool_refuses_name_mismatch_system_and_live(
    db: Database, registry: TargetRegistry
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry)
    await tick(db, registry)
    with pytest.raises(ConflictError) as wrong:
        async with db.write() as tx:
            await fleet.delete_pool(tx, "web", "other", "admin:test")
    assert wrong.value.code == "name_mismatch"
    with pytest.raises(ConflictError) as live:
        async with db.write() as tx:
            await fleet.delete_pool(tx, "web", "web", "admin:test")
    assert live.value.code == "pool_in_use"
    assert "1 live" in live.value.message

    async with db.write() as tx:
        await fleet.upsert_pool(
            tx,
            "orchestrator",
            PoolUpsert(image="orch:1", desired_replicas=0, max_replicas=1),
            "admin:test",
            system="orchestrator",
        )
    with pytest.raises(ConflictError) as system:
        async with db.write() as tx:
            await fleet.delete_pool(tx, "orchestrator", "orchestrator", "admin:test")
    assert system.value.code == "system_pool"


async def test_delete_pool_removes_terminated_instances(db: Database) -> None:
    await make_pool(db, desired=0)
    async with db.write() as tx:
        now = ts(tx.now)
        await tx.conn.execute(
            "INSERT INTO instances (id, pool, provider_ref, state,"
            " created_at, terminated_at) VALUES (?, 'web', 'c-1', 'terminated', ?, ?)",
            ("i-gone", now, now),
        )
    async with db.write() as tx:
        await fleet.delete_pool(tx, "web", "web", "admin:test")
    async with db.read() as conn:
        with pytest.raises(NotFoundError):
            await fleet.get_pool(conn, "web")
        async with conn.execute(
            "SELECT count(*) FROM instances WHERE pool = 'web'"
        ) as cur:
            assert (await cur.fetchone() or (0,))[0] == 0
        async with conn.execute(
            "SELECT kind FROM events WHERE subject_id = 'web' AND kind = 'pool.deleted'"
        ) as cur:
            assert (await cur.fetchone())[0] == "pool.deleted"


def test_container_spec_carries_the_pools_extra_networks() -> None:
    from argus_api.fleet.runtimes import container_spec
    from argus_core.fleet import DockerOptions

    upsert = PoolUpsert(
        image="worker:1",
        max_replicas=1,
        docker=DockerOptions(
            runtime="sysbox-runc", network="onecli", extra_networks=["bridge"]
        ),
    )
    spec = container_spec(
        _pool_from_upsert("web", upsert), "i-1", ["argus_boot_x"], "http://argus"
    )
    assert (spec.network, spec.extra_networks) == ("onecli", ["bridge"])


async def test_idle_persistent_instance_is_neither_a_crash_nor_replaced(
    db: Database, registry: TargetRegistry, target: FakeTarget, clock: FakeClock
) -> None:
    await make_pool(db, desired=1)
    await tick(db, registry)
    [inst] = await instances(db)
    agent = await register_from(db, target, inst.provider_ref)
    async with db.write() as tx:  # it served a task, then sits idle
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "admin:test")
        task = await tasks.claim(tx, agent, [])
        assert task is not None
        await tasks.complete(tx, agent, task.id, task.attempt, DONE)
    for _ in range(3):
        clock.advance(120)
        await tick(db, registry)
    [still] = await instances(db)
    assert still.id == inst.id and still.state == "running"
    assert len(target.started) == 1 and target.stopped == []
    async with db.read() as conn:
        assert (await agents.get_agent(conn, agent)).state == "active"
    await scale(db, 0)  # scale-down still drains it
    await tick(db, registry)
    async with db.read() as conn:
        assert (await agents.get_agent(conn, agent)).state == "draining"
