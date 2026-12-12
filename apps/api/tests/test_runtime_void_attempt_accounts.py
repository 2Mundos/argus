"""Serving-account records across voided runtime-prepare claims and held leases.

A claim voided by `runtime/prepare` drops its `task_attempts` snapshot (v0.33.0 failed
on the `attempt_accounts` foreign key). The selection record of a voided claim is kept,
detached from any attempt, and an agent's held engine lease is recorded once per
attempt it serves, so no task or attempt reads another's account.
"""

from datetime import timedelta

import pytest
from api_support import FakeClock, insert_agent, insert_project
from argus_api.accounts import service as accounts
from argus_api.config import Settings
from argus_api.db import Database
from argus_api.runtime.service import RuntimeManager
from argus_api.secrets import MemorySecretStore
from argus_api.tasks import service as tasks
from argus_core.accounts import AccountCreate
from argus_core.tasks import TaskCreate, TaskResult
from test_continuation_project_runtime_integration import (  # noqa: F401 - fixtures
    world,
)
from test_project_runtime import BASE_REF, A, B, FakeDocker, create, req, task_row

PROVIDERS = ["anthropic"]


@pytest.fixture
def docker() -> FakeDocker:
    return FakeDocker()


@pytest.fixture
def manager(db: Database, docker: FakeDocker, tmp_path) -> RuntimeManager:
    return RuntimeManager(
        db, docker, Settings(data_dir=tmp_path, nanoclaw_agent_image=BASE_REF)
    )


@pytest.fixture
def store() -> MemorySecretStore:
    return MemorySecretStore()


async def add_account(db: Database, store: MemorySecretStore, name: str) -> None:
    await store.put(name, {"api_key": f"key-{name}"})
    async with db.write() as tx:
        await accounts.create_account(
            tx,
            name,
            AccountCreate(name=name, provider="anthropic", secret_ref=f"sops:{name}"),
            f"sops:{name}",
            "admin:test",
            store,
        )


async def claim(db: Database, store: MemorySecretStore, agent: str = A):
    """The worker's claim: reserves an engine lease, or keeps the one the agent holds."""
    async with db.write() as tx:
        task, engine, _ = await accounts.claim(tx, agent, [], PROVIDERS, store)
    return task, engine


async def rows(db: Database, sql: str, *args) -> list:
    async with db.read() as conn, conn.execute(sql, args) as cur:
        return list(await cur.fetchall())


async def attempt_records(db: Database, task_id: str) -> list:
    """Records tied to one of the task's attempts (what `serving_account` reads)."""
    return await rows(
        db,
        "SELECT r.*, a.id AS snap FROM attempt_accounts r"
        " JOIN task_attempts a ON a.id = r.task_attempt_id"
        " WHERE a.task_id = ? ORDER BY r.id",
        task_id,
    )


async def serving(db: Database, task_id: str):
    async with db.read() as conn:
        return (await tasks.get_task(conn, task_id)).serving_account


async def test_voided_claim_keeps_its_record_and_reclaim_after_other_task_is_own(
    db: Database, manager: RuntimeManager, store: MemorySecretStore
) -> None:
    await add_account(db, store, "acct")
    x = await create(db, "radar", priority=10)
    y = await create(db, "argus", priority=5)
    first, engine = await claim(db, store)
    assert first.id == x.id and engine is not None

    # The image is still building: the prepare voids the claim (the v0.33.0 FK error).
    held = await manager.prepare(A, req(first))
    assert held.task_held and held.state == "preparing"
    assert (await task_row(db, x.id))["attempt"] == first.attempt - 1
    assert not await rows(db, "SELECT 1 FROM task_attempts WHERE task_id = ?", x.id)
    # The selection evidence survives, detached: no attempt reads it.
    [kept] = await rows(db, "SELECT * FROM attempt_accounts WHERE task_id = ?", x.id)
    assert kept["task_attempt_id"] is None and kept["account_name"] == "acct"
    assert not await attempt_records(db, x.id)
    assert await serving(db, x.id) is None

    # Another task is served by the held lease meanwhile and finishes; the worker
    # keeps the lease until it releases it itself.
    other, _ = await claim(db, store)
    assert other.id == y.id
    async with db.write() as tx:
        await tasks.complete(tx, A, y.id, other.attempt, TaskResult(summary="done"))

    # The build finishes; x is re-claimed under the same attempt number with the
    # same held lease and records it for its own attempt.
    assert await manager.work_once()
    resumed, _ = await claim(db, store)
    assert resumed.id == x.id and resumed.attempt == first.attempt
    [own_x] = await attempt_records(db, x.id)
    [own_y] = await attempt_records(db, y.id)
    assert own_x["task_id"] == x.id and own_y["task_id"] == y.id
    assert own_x["lease_id"] == own_y["lease_id"] == kept["lease_id"]
    assert own_x["snap"] != own_y["snap"]
    assert len(await rows(db, "SELECT 1 FROM attempt_accounts")) == 3
    sel = await manager.prepare(A, req(resumed))
    assert sel.state == "ready"

    # Completion ends the lease; every record of it closes, none is rewritten.
    async with db.write() as tx:
        await tasks.complete(tx, A, x.id, resumed.attempt, TaskResult(summary="done"))
        await accounts.release(tx, A, "task_ended")
    closed = await rows(db, "SELECT * FROM attempt_accounts")
    assert len(closed) == 3
    assert {r["release_reason"] for r in closed} == {"task_ended"}
    assert {r["account_name"] for r in closed} == {"acct"}


async def test_held_lease_is_recorded_for_each_attempt_of_a_task(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    await add_account(db, store, "acct")
    y = await create(db, "argus")
    one, _ = await claim(db, store)
    clock.advance(3600)  # the lease on the claim expires; the worker still holds it
    async with db.write() as tx:
        assert await tasks.expire_leases(tx) == [y.id]
    two, _ = await claim(db, store)  # the same lease is still held
    assert (one.id, one.attempt, two.attempt) == (y.id, 1, 2)
    first, second = await attempt_records(db, y.id)
    assert (first["attempt"], second["attempt"]) == (1, 2)
    assert first["lease_id"] == second["lease_id"] and first["snap"] != second["snap"]
    latest = await serving(db, y.id)
    assert latest is not None and latest.attempt == 2


async def test_concurrent_agents_read_only_their_own_task_account(
    db: Database, store: MemorySecretStore
) -> None:
    await add_account(db, store, "acct-a")
    await add_account(db, store, "acct-b")
    x = await create(db, "radar", priority=10)
    y = await create(db, "argus", priority=5)
    t_a, _ = await claim(db, store, A)
    t_b, _ = await claim(db, store, B)
    assert {t_a.id, t_b.id} == {x.id, y.id}
    leased = {
        r["agent_id"]: r["name"]
        for r in await rows(
            db,
            "SELECT l.agent_id, a.name FROM account_leases l"
            " JOIN accounts a ON a.id = l.account_id WHERE l.released_at IS NULL",
        )
    }
    assert leased[A] != leased[B]
    for task, agent in ((t_a, A), (t_b, B)):
        [rec] = await attempt_records(db, task.id)
        assert rec["task_id"] == task.id and rec["account_name"] == leased[agent]


async def test_failed_runtime_prepare_voids_with_a_record(
    db: Database, manager: RuntimeManager, store: MemorySecretStore
) -> None:
    await add_account(db, store, "acct")
    t = await create(db, "radar")
    claimed, _ = await claim(db, store)
    sel = await manager.prepare(A, req(claimed, base_id="sha256:" + "f" * 64))
    assert sel.state == "failed" and sel.task_held
    assert (await task_row(db, t.id))["block_reason"] == "runtime_failed"
    assert not await attempt_records(db, t.id)
    [kept] = await rows(db, "SELECT * FROM attempt_accounts WHERE task_id = ?", t.id)
    assert kept["task_attempt_id"] is None


async def test_same_agent_lease_replacement_is_not_read_as_the_other_claims_account(
    db: Database, store: MemorySecretStore
) -> None:
    """One agent holds two claims on one engine lease; a failover replaces it while it
    works on x. y's own record names the first account, and a live read of y must not
    show the replacement, which was taken for x."""
    await add_account(db, store, "acct-a")
    x = await create(db, "radar", priority=10)
    y = await create(db, "argus", priority=5)
    t_x, _ = await claim(db, store)
    t_y, _ = await claim(db, store)  # the same agent, the same held lease
    assert (t_x.id, t_y.id) == (x.id, y.id)
    assert (await serving(db, y.id)).name == "acct-a"
    await add_account(db, store, "acct-b")
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE accounts SET state = 'exhausted', exhausted_until = ?"
            " WHERE name = 'acct-a'",
            ((tx.now + timedelta(hours=1)).isoformat(),),
        )
        replaced = await accounts.lease(
            tx, A, PROVIDERS, store, task_id=x.id, attempt=t_x.attempt
        )
    assert replaced.name == "acct-b"

    on_x, on_y = await serving(db, x.id), await serving(db, y.id)
    assert on_x is not None and (on_x.name, on_x.source) == ("acct-b", "lease")
    # y was selected acct-a; that lease was replaced for the agent, not for y.
    assert on_y is not None
    assert (on_y.name, on_y.source, on_y.release_reason) == (
        "acct-a",
        "attempt",
        "replaced",
    )


async def test_upgraded_claim_without_a_record_reads_unknown_not_the_live_lease(
    tmp_path, store: MemorySecretStore
) -> None:
    """On the 0106 schema a held lease serving a second task recorded nothing for it
    (`lease_id` was globally unique); 0107 cannot reconstruct that record. Once the
    lease is replaced for the other claim, y must read unknown, never the replacement."""
    from argus_api.db.migrate import load_migrations

    path, migrations = tmp_path / "upgrade.db", load_migrations()
    db = await Database.open(path, migrations=migrations[:106])
    await insert_project(db)
    await insert_agent(db, A)
    await add_account(db, store, "acct-a")
    async with db.write() as tx:
        for title in ("x", "y"):
            await tasks.create_task(
                tx,
                TaskCreate(
                    project="demo", title=title, priority=10 if title == "x" else 5
                ),
                "human:test",
            )
    t_x, _ = await claim(db, store)
    t_y, _ = await claim(db, store)  # the same held lease: no record on 0106
    assert await rows(db, "SELECT 1 FROM attempt_accounts") == await rows(
        db, "SELECT 1 FROM attempt_accounts WHERE task_id = ?", t_x.id
    )
    assert len(await rows(db, "SELECT 1 FROM attempt_accounts")) == 1
    await db.close()

    db = await Database.open(path, migrations=migrations)
    # Before any replacement the live lease is still what the claim reserved.
    await add_account(db, store, "acct-b")
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE accounts SET state = 'exhausted', exhausted_until = ?"
            " WHERE name = 'acct-a'",
            ((tx.now + timedelta(hours=1)).isoformat(),),
        )
        await accounts.lease(
            tx, A, PROVIDERS, store, task_id=t_x.id, attempt=t_x.attempt
        )
    on_x, on_y = await serving(db, t_x.id), await serving(db, t_y.id)
    assert on_x is not None and (on_x.name, on_x.source) == ("acct-b", "lease")
    assert on_y is None  # nothing attributes any account to y
    # Positive control: after the upgrade a new claim on the shared lease records it
    # (one row per attempt and lease), reads it live, and y stays unknown.
    async with db.write() as tx:
        z = await tasks.create_task(
            tx, TaskCreate(project="demo", title="z"), "human:test"
        )
    t_z, _ = await claim(db, store)
    assert t_z.id == z.id
    on_z = await serving(db, z.id)
    assert on_z is not None and (on_z.name, on_z.source) == ("acct-b", "lease")
    assert len(await attempt_records(db, z.id)) == 1
    assert await serving(db, t_y.id) is None
    assert (await serving(db, t_x.id)).name == "acct-b"
    await db.close()
