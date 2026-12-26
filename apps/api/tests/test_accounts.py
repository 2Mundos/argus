import asyncio
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from api_support import FakeClock, insert_agent, run_on_app
from argus_api.accounts import service as accounts
from argus_api.accounts.service import NoAccountError
from argus_api.db import Database, ts
from argus_api.errors import ConflictError, ForbiddenError, ValidationFailedError
from argus_api.main import app
from argus_api.reaper import reap
from argus_api.secrets import MemorySecretStore, SecretStoreError
from argus_api.tasks import service as tasks
from argus_core.accounts import (
    AccountCreate,
    AccountState,
    AccountUpdate,
    ExhaustedReport,
    UsageReport,
)
from argus_core.tasks import TaskCreate, TaskResult, Usage
from argus_core.tasks import TaskState as S
from fastapi.testclient import TestClient

A, B = "agent-a", "agent-b"


@pytest.fixture
def store() -> MemorySecretStore:
    return MemorySecretStore()


@pytest.fixture(autouse=True)
async def agents(db: Database) -> None:
    await insert_agent(db, A)
    await insert_agent(db, B)


async def add(
    db: Database, store: MemorySecretStore, name: str, provider: str, **kw
) -> str:
    await store.put(name, {"api_key": f"key-{name}"})
    async with db.write() as tx:
        account = await accounts.create_account(
            tx,
            name,
            AccountCreate(
                name=name, provider=provider, secret_ref=f"sops:{name}", **kw
            ),
            f"sops:{name}",
            "admin:test",
            store,
        )
    return account.id


async def lease(db: Database, store, agent=A, runtime=None):
    task_id, attempt = await claim_task(db, agent)
    if runtime is None:
        async with (
            db.read() as conn,
            conn.execute("SELECT DISTINCT provider FROM accounts") as cur,
        ):
            runtime = [row[0] for row in await cur.fetchall()]
    async with db.write() as tx:
        return await accounts.lease(
            tx, agent, runtime, store, task_id=task_id, attempt=attempt
        )


async def claim_task(db: Database, agent=A) -> tuple[str, int]:
    async with db.write() as tx:
        await tasks.create_task(
            tx, TaskCreate(project="demo", title="account lease test"), "admin:test"
        )
        task = await tasks.claim(tx, agent, [])
    assert task is not None
    return task.id, task.attempt


async def get(db: Database, account_id: str, clock: FakeClock):
    async with db.read() as conn:
        return await accounts.get_account(conn, account_id, clock.now)


async def exhaust(db: Database, store, account_id: str, agent=A, **kw):
    task_id = kw.pop("task_id", None)
    attempt = kw.pop("attempt", None)
    if task_id is None or attempt is None:
        task_id, attempt = await claim_task(db, agent)
    async with db.write() as tx:
        return await accounts.exhausted(
            tx,
            agent,
            account_id,
            ExhaustedReport(
                task_id=task_id,
                attempt=attempt,
                runtime_providers=[
                    "anthropic",
                    "openai",
                    "cursor",
                    "mistral",
                    "gitea",
                    "acme",
                    "zeta",
                ],
                **kw,
            ),
            store,
        )


# -- leasing --------------------------------------------------------------------------


async def test_lease_ranks_globally_by_priority_then_deterministic_ties(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "openai-1", "openai", priority=5)
    await add(db, store, "claude-1", "anthropic", priority=5)
    await add(db, store, "claude-low", "anthropic", priority=0)
    got = await lease(db, store)
    assert got.name == "claude-1"  # tie on priority and load: provider, name
    assert got.credential == {"api_key": "key-claude-1"}


async def test_higher_priority_beats_lower_across_providers(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "codex-1", "openai", priority=10)
    await add(db, store, "cursor-1", "cursor", priority=10)
    await add(db, store, "claude-1", "anthropic", priority=100)
    await add(db, store, "claude-2", "anthropic", priority=100)
    assert (await lease(db, store, A)).name == "claude-1"
    assert (await lease(db, store, B)).name == "claude-2"  # least leased tie-break


async def test_unusable_accounts_are_skipped_in_priority_order(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    disabled = await add(db, store, "claude-off", "anthropic", priority=100)
    async with db.write() as tx:
        await accounts.update_account(
            tx, disabled, AccountUpdate(enabled=False), "admin:test"
        )
    full = await add(db, store, "claude-full", "anthropic", priority=99, max_leases=1)
    await add(db, store, "claude-out", "anthropic", priority=98)
    await store.put("claude-nocred", {"api_key": "x"})
    nocred = await add(db, store, "claude-nocred", "anthropic", priority=97)
    await store.delete("claude-nocred")
    await add(db, store, "codex-1", "openai", priority=10)
    assert (await lease(db, store, B)).account_id == full  # takes the only slot
    out = await exhaust_lease(db, store, "claude-out", clock)
    assert out is not None
    got = await lease(db, store, A)
    assert got.name == "codex-1"  # off, full, exhausted and credential-less skipped
    assert (await get(db, nocred, clock)).state is AccountState.DISABLED


async def exhaust_lease(db: Database, store, name: str, clock: FakeClock):
    """Exhaust the named account through a lease of a helper agent."""
    await insert_agent(db, "agent-x")
    async with db.write() as tx:
        async with tx.conn.execute(
            "SELECT id FROM accounts WHERE name = ?", (name,)
        ) as cur:
            account_id = (await cur.fetchone())["id"]
        await tx.conn.execute(
            "INSERT INTO account_leases (id, account_id, agent_id, providers,"
            " leased_at, role) VALUES ('l-x', ?, 'agent-x', '[]', ?, 'engine')",
            (account_id, ts(clock.now)),
        )
    return await exhaust(
        db, store, account_id, agent="agent-x", until=clock.now + timedelta(hours=5)
    )


async def test_gitea_and_executor_only_accounts_never_become_model_accounts(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "repo", "gitea", priority=1000)
    await add(db, store, "cursor-1", "cursor", priority=500)
    await add(db, store, "codex-1", "openai", priority=1)
    assert (await lease(db, store, A)).name == "codex-1"  # not gitea, not an engine
    executor = await lease_role(db, store, "executor", ["gitea", "cursor", "openai"])
    assert executor.name == "cursor-1"


async def test_runtime_providers_state_capability_not_preference(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "exotic", "mistral", priority=100)
    await add(db, store, "claude-1", "anthropic", priority=50)
    assert (await lease(db, store, A, ["anthropic", "openai"])).name == "claude-1"
    assert (await lease(db, store, B, ["mistral", "anthropic"])).name == "exotic"


async def test_max_leases_and_least_used(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "solo", "anthropic", priority=1, max_leases=1)
    await add(db, store, "shared", "anthropic")
    assert (await lease(db, store, A)).name == "solo"
    assert (await lease(db, store, B)).name == "shared"  # solo is full


async def test_one_lease_per_agent(
    db: Database, store: MemorySecretStore, clock
) -> None:
    first = await add(db, store, "solo", "anthropic", max_leases=1)
    await lease(db, store, A)
    await lease(db, store, A)  # replacing its own lease frees the slot
    assert (await get(db, first, clock)).active_leases == 1


async def test_no_account(db: Database, store: MemorySecretStore) -> None:
    with pytest.raises(
        ValidationFailedError, match="runtime_providers must be non-empty"
    ):
        await lease(db, store)


# -- exhaustion and fallback ---------------------------------------------------------------


async def test_fallback_ranks_remaining_accounts_globally(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic", priority=9)
    await add(db, store, "openai-1", "openai", priority=5)
    await add(db, store, "claude-2", "anthropic", priority=1)
    assert (await lease(db, store)).account_id == c1
    result = await exhaust(db, store, c1, until=clock.now + timedelta(hours=5))
    assert result.lease is None
    assert (
        result.next_account_name == "openai-1"
    )  # no preference for the previous provider
    exhausted = await get(db, c1, clock)
    assert exhausted.state is AccountState.EXHAUSTED
    assert exhausted.exhausted_until == clock.now + timedelta(hours=5)


async def test_recovery_is_considered_at_the_next_lease_without_preemption(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic", priority=100)
    o1 = await add(db, store, "openai-1", "openai", priority=10)
    task_id, attempt = await claim_task(db, A)
    async with db.write() as tx:
        assert (
            await accounts.lease(
                tx,
                A,
                ["anthropic", "openai"],
                store,
                task_id=task_id,
                attempt=attempt,
            )
        ).account_id == c1
    async with db.write() as tx:
        fallback = await accounts.exhausted(
            tx,
            A,
            c1,
            ExhaustedReport(
                until=clock.now + timedelta(hours=1),
                runtime_providers=["anthropic", "openai"],
                task_id=task_id,
                attempt=attempt,
            ),
            store,
        )
    assert fallback.lease is None and fallback.next_account_id == o1
    # Next account ends the attempt; the next claim leases the fallback.
    async with db.write() as tx:
        task = await tasks.claim(tx, A, [])
    assert task is not None and task.id == task_id
    async with db.write() as tx:
        await accounts.lease(
            tx,
            A,
            ["anthropic", "openai"],
            store,
            task_id=task.id,
            attempt=task.attempt,
        )
    clock.advance(7200)
    async with db.write() as tx:
        await accounts.recover(tx)
    assert (await active(db, A)) == [("engine", o1)]  # active work is not preempted
    assert (await lease(db, store, B)).account_id == c1  # new work sees the recovery
    assert (await lease(db, store, A)).account_id == c1  # A's next lease, too


async def test_exhausted_report_with_nothing_left_blocks_across_providers(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic", priority=100)
    await lease(db, store, A)
    result = await exhaust(db, store, c1, until=clock.now + timedelta(hours=3))
    assert result.lease is None
    assert result.earliest_reset == clock.now + timedelta(hours=3)


async def test_default_cooldown_without_reset_time(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic")
    await lease(db, store)
    await exhaust(db, store, c1)
    assert (await get(db, c1, clock)).exhausted_until == clock.now + timedelta(hours=1)


async def test_nothing_left_blocks_task_until_an_account_recovers(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic")
    async with db.write() as tx:
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "admin:test")
        task = await tasks.claim(tx, A, [])
    assert task is not None
    await lease(db, store)
    reset = clock.now + timedelta(minutes=30)
    result = await exhaust(
        db, store, c1, until=reset, task_id=task.id, attempt=task.attempt
    )
    assert (result.lease, result.earliest_reset, result.task_blocked) == (
        None,
        reset,
        True,
    )
    async with db.read() as conn:
        blocked = await tasks.get_task(conn, task.id)
    assert (blocked.state, blocked.block_reason) == (S.BLOCKED, "awaiting_quota")

    clock.advance(30 * 60)
    async with db.write() as tx:
        result = await reap(tx)
    assert result.recovered_accounts == [c1]
    async with db.read() as conn:
        assert (await tasks.get_task(conn, task.id)).state is S.READY


async def test_exhausted_requires_holding_the_lease(
    db: Database, store: MemorySecretStore
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic")
    with pytest.raises(ConflictError) as err:
        await exhaust(db, store, c1)
    assert err.value.code == "not_leased"


async def test_lost_agent_releases_its_lease(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "solo", "anthropic", max_leases=1)
    await lease(db, store, A)
    with pytest.raises(NoAccountError):  # the only slot is A's
        await lease(db, store, B)
    clock.advance(91)
    async with db.write() as tx:
        await tx.conn.execute(  # B stays alive; A goes silent
            "UPDATE agents SET last_heartbeat_at = ? WHERE id = ?", (ts(clock.now), B)
        )
        await reap(tx)
    assert (await get(db, c1, clock)).active_leases == 0
    assert (await lease(db, store, B)).account_id == c1


# -- secrets reconciliation and admin controls ------------------------------------------------


async def test_missing_secret_disables_and_its_return_reenables(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic")
    await store.delete("claude-1")
    async with db.write() as tx:
        await accounts.reconcile_secrets(tx, store)
    gone = await get(db, c1, clock)
    assert gone.state is AccountState.DISABLED
    assert gone.disabled_reason == "secret not found: sops:claude-1"
    await store.put("claude-1", {"api_key": "new"})
    async with db.write() as tx:
        await accounts.reconcile_secrets(tx, store)
    assert (await get(db, c1, clock)).state is AccountState.AVAILABLE


async def test_admin_disable_is_not_undone_by_reconcile(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic")
    async with db.write() as tx:
        await accounts.update_account(
            tx, c1, AccountUpdate(enabled=False), "admin:test"
        )
        await accounts.reconcile_secrets(tx, store)
    assert (await get(db, c1, clock)).state is AccountState.DISABLED
    with pytest.raises(NoAccountError):
        await lease(db, store)


# -- usage and credentials ----------------------------------------------------------------------


async def test_usage_from_results_and_reports(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic")
    async with db.write() as tx:
        with pytest.raises(ForbiddenError):  # only the lease holder reports
            await accounts.record_usage(tx, c1, A, UsageReport(input_tokens=1))
    await lease(db, store, A)
    async with db.write() as tx:
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "admin:test")
        task = await tasks.claim(tx, A, [])
        assert task is not None
        await accounts.record_usage(
            tx,
            c1,
            A,
            UsageReport(input_tokens=100, cached_input_tokens=40, cost_usd=0.5),
        )
        await tasks.complete(
            tx,
            A,
            task.id,
            task.attempt,
            TaskResult(
                summary="done",
                usage=Usage(
                    account_id=c1, input_tokens=20, output_tokens=7, cost_usd=0.25
                ),
            ),
        )
    account = await get(db, c1, clock)
    assert (account.usage_total.input_tokens, account.usage_total.output_tokens) == (
        120,
        7,
    )
    assert account.usage_total.cost_usd == pytest.approx(0.75)
    assert (account.usage_total.cached_input_tokens, account.usage_total.runs) == (
        40,
        2,
    )
    clock.advance(timedelta(days=2).total_seconds())
    assert (await get(db, c1, clock)).usage_24h.input_tokens == 0


async def test_only_the_lease_holder_may_replace_a_credential(
    db: Database, store: MemorySecretStore
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic")
    await lease(db, store, A)
    async with db.read() as conn:
        assert await accounts.secret_name_for_update(conn, c1, A) == "claude-1"
        assert (
            await accounts.secret_name_for_update(conn, c1, None) == "claude-1"
        )  # admin
        with pytest.raises(ForbiddenError):
            await accounts.secret_name_for_update(conn, c1, B)


# -- HTTP -----------------------------------------------------------------------------------------

ADMIN_TOKEN = "test-admin-token-" + "a" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


class FailingStore(MemorySecretStore):
    async def put(self, name: str, value: dict) -> None:
        if name.startswith("account-") and (
            "refresh" in value or value.get("api_key") == "sk-ant-api03-y"
        ):
            raise SecretStoreError("disk full")
        await super().put(name, value)


async def lease_role(db, store, role, runtime=None, agent=A):
    task_id, attempt = await claim_task(db, agent)
    if runtime is None:
        async with (
            db.read() as conn,
            conn.execute("SELECT DISTINCT provider FROM accounts") as cur,
        ):
            runtime = [row[0] for row in await cur.fetchall()]
    async with db.write() as tx:
        return await accounts.lease(
            tx, agent, runtime, store, role, task_id=task_id, attempt=attempt
        )


async def claimed_lease(db, store, runtime, role="engine", agent=A, **kwargs):
    task_id, attempt = await claim_task(db, agent)
    async with db.write() as tx:
        return await accounts.lease(
            tx, agent, runtime, store, role, task_id=task_id, attempt=attempt, **kwargs
        )


async def active(db: Database, agent=A) -> list[tuple[str, str]]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT role, account_id FROM account_leases"
            " WHERE agent_id = ? AND released_at IS NULL ORDER BY role",
            (agent,),
        ) as cur,
    ):
        return [(r["role"], r["account_id"]) for r in await cur.fetchall()]


async def test_engine_and_executor_leases_coexist(db: Database, store) -> None:
    codex = await add(db, store, "codex-1", "openai", priority=10)
    claude = await add(db, store, "claude-1", "anthropic")
    engine = await lease_role(db, store, "engine", ["openai", "anthropic"])
    executor = await lease_role(db, store, "executor", ["anthropic"])
    assert (engine.account_id, engine.role) == (codex, "engine")
    assert (executor.account_id, executor.role) == (claude, "executor")
    assert await active(db) == [("engine", codex), ("executor", claude)]
    # Re-leasing a role replaces only that role.
    await lease_role(db, store, "engine", ["openai"])
    assert await active(db) == [("engine", codex), ("executor", claude)]
    async with db.write() as tx:
        await accounts.release(tx, A, "released", "executor")
    assert await active(db) == [("engine", codex)]
    async with db.write() as tx:
        await accounts.release(tx, A, "released")
    assert await active(db) == []


async def test_a_lower_priority_executor_never_displaces_the_held_engine_account(
    db: Database, store
) -> None:
    claude = await add(db, store, "claude-1", "anthropic", priority=100, max_leases=1)
    codex = await add(db, store, "codex-1", "openai", priority=0)
    engine = await lease_role(db, store, "engine")
    assert engine.account_id == claude
    # Plain executor lease: the engine's slot is taken, so the next best is chosen.
    plain = await claimed_lease(db, store, ["anthropic", "openai"], "executor")
    assert plain.account_id == codex
    # With reuse_held the held, higher-priority account stays the executor's pick:
    # its own lease is returned, no second row, no extra slot, no Codex lease.
    reused = await claimed_lease(
        db, store, ["anthropic", "openai"], "executor", reuse_held=True
    )
    assert (reused.account_id, reused.role) == (claude, "engine")
    assert reused.lease_id == engine.lease_id
    assert reused.credential == {"api_key": "key-claude-1"}
    assert await active(db) == [("engine", claude)]  # the codex executor was replaced
    # Another agent still finds Claude full (capacity is not inflated).
    assert (await lease(db, store, B)).account_id == codex


async def test_reuse_held_prefers_a_better_other_account_and_other_roles_ignore_it(
    db: Database, store
) -> None:
    held = await add(db, store, "codex-1", "openai", priority=10)
    better = await add(db, store, "claude-1", "anthropic", priority=100)
    await claimed_lease(db, store, ["openai"])
    executor = await claimed_lease(
        db, store, ["openai", "anthropic"], "executor", reuse_held=True
    )
    assert (executor.account_id, executor.role) == (better, "executor")
    assert ("engine", held) in await active(db)
    # reuse_held means nothing for the engine role.
    again = await claimed_lease(
        db, store, ["openai", "anthropic"], "engine", reuse_held=True
    )
    assert again.role == "engine"


async def test_executor_exhaustion_stays_in_its_role(db: Database, store) -> None:
    await add(db, store, "codex-1", "openai", priority=5)
    c1 = await add(db, store, "claude-1", "anthropic", priority=2)
    c2 = await add(db, store, "claude-2", "anthropic", priority=1)
    engine = await lease_role(db, store, "engine", ["openai", "anthropic"])
    executor = await lease_role(db, store, "executor", ["anthropic"])
    assert executor.account_id == c1
    task_id, attempt = await claim_task(db, A)
    async with db.write() as tx:
        result = await accounts.exhausted(
            tx,
            A,
            c1,
            ExhaustedReport(
                reason="limit",
                role="executor",
                runtime_providers=["anthropic"],
                task_id=task_id,
                attempt=attempt,
            ),
            store,
        )
    # Ranked globally among what the runtime can apply; the role is kept.
    assert result.lease is None
    assert result.next_account_id == c2
    assert ("engine", engine.account_id) in await active(db)
    # Next account ends the attempt; the next claim keeps the executor role.
    async with db.write() as tx:
        task = await tasks.claim(tx, A, [])
    assert task is not None and task.id == task_id
    async with db.write() as tx:
        await accounts.lease(
            tx,
            A,
            ["anthropic"],
            store,
            "executor",
            task_id=task.id,
            attempt=task.attempt,
        )
    assert ("executor", c2) in await active(db)


async def test_agents_lease_independently_and_credentials_follow_the_lease(
    db: Database, store
) -> None:
    claude = await add(db, store, "claude-1", "anthropic")
    await lease_role(db, store, "executor", ["anthropic"], agent=A)
    await lease_role(db, store, "executor", ["anthropic"], agent=B)
    assert await active(db, A) == [("executor", claude)]
    assert await active(db, B) == [("executor", claude)]
    async with db.read() as conn:
        assert await accounts.secret_name_for_update(conn, claude, A) == "claude-1"
        with pytest.raises(ForbiddenError):
            await accounts.secret_name_for_update(conn, claude, "agent-x")


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app) as c:
        app.state.secrets = FailingStore()
        yield c


def register(client: TestClient) -> dict[str, str]:
    boot = client.post("/api/agents/bootstrap-tokens", json={}, headers=ADMIN).json()
    reg = client.post("/api/agents/register", json={"bootstrap_token": boot["token"]})
    return {"Authorization": f"Bearer {reg.json()['token']}"}


def claimed_task(client: TestClient, worker: dict[str, str]) -> dict:
    created = client.post(
        "/api/tasks",
        json={"project": "demo", "title": "account test"},
        headers=ADMIN,
    )
    assert created.status_code == 201
    claimed = client.post("/api/tasks/claim", json={}, headers=worker)
    assert claimed.status_code == 200
    return claimed.json()


def lease_payload(task: dict, runtime_providers: list[str], **extra) -> dict:
    """Build a lease body. Extra keys (e.g. retired `providers=`) are attack surface."""
    return {
        "runtime_providers": runtime_providers,
        "task_id": task["id"],
        "attempt": task["attempt"],
        **extra,
    }


def test_accounts_over_http(client: TestClient) -> None:
    res = client.post(
        "/api/accounts",
        json={
            "name": "claude-1",
            "provider": "anthropic",
            "credential": {"api_key": "sk-ant-api03-fake"},
        },
        headers=ADMIN,
    )
    assert res.status_code == 201
    account = res.json()
    assert account["secret_ref"] == f"sops:account-{account['id']}"
    assert "sk-ant-api03-fake" not in res.text
    assert "sk-ant-api03-fake" not in client.get("/api/accounts", headers=ADMIN).text

    worker = register(client)
    assert client.get("/api/accounts", headers=worker).status_code == 403
    missing_runtime = client.post(
        "/api/accounts/lease",
        json={"task_id": "unclaimed", "attempt": 1},
        headers=worker,
    )
    assert missing_runtime.status_code == 422
    assert "sk-ant-api03-fake" not in missing_runtime.text
    empty_runtime = client.post(
        "/api/accounts/lease",
        json={"runtime_providers": [], "task_id": "unclaimed", "attempt": 1},
        headers=worker,
    )
    assert empty_runtime.status_code == 422
    assert "sk-ant-api03-fake" not in empty_runtime.text
    missing_claim = client.post(
        "/api/accounts/lease",
        json={"runtime_providers": ["anthropic"]},
        headers=worker,
    )
    assert missing_claim.status_code == 422
    assert "sk-ant-api03-fake" not in missing_claim.text
    other_worker = register(client)
    other_task = client.post(
        "/api/tasks",
        json={"project": "demo", "title": "owned elsewhere"},
        headers=ADMIN,
    ).json()
    other_claim = client.post("/api/tasks/claim", json={}, headers=other_worker).json()
    foreign_claim_attempt = client.post(
        "/api/accounts/lease",
        json={
            "runtime_providers": ["anthropic"],
            "task_id": other_task["id"],
            "attempt": other_claim["attempt"],
        },
        headers=worker,
    )
    assert foreign_claim_attempt.status_code == 409
    assert "sk-ant-api03-fake" not in foreign_claim_attempt.text
    task = client.post(
        "/api/tasks",
        json={"project": "demo", "title": "account test"},
        headers=ADMIN,
    ).json()
    claimed = client.post("/api/tasks/claim", json={}, headers=worker).json()
    leased = client.post(
        "/api/accounts/lease",
        json={
            "runtime_providers": ["anthropic"],
            "task_id": task["id"],
            "attempt": claimed["attempt"],
        },
        headers=worker,
    ).json()
    assert leased["credential"] == {"api_key": "sk-ant-api03-fake"}

    changed_shape = client.put(
        f"/api/accounts/{account['id']}/credential",
        json={
            "credential": {"api_key": "sk-ant-api03-new", "refresh": "x"},
            "task_id": task["id"],
            "attempt": claimed["attempt"],
        },
        headers=worker,
    )
    assert changed_shape.status_code == 422
    assert "sk-ant-api03-new" not in changed_shape.text

    # A credential that cannot be persisted disables the account loudly.
    res = client.put(
        f"/api/accounts/{account['id']}/credential",
        json={
            "credential": {"api_key": "sk-ant-api03-y"},
            "task_id": task["id"],
            "attempt": claimed["attempt"],
        },
        headers=worker,
    )
    assert res.status_code == 503
    after = client.get(f"/api/accounts/{account['id']}", headers=ADMIN).json()
    assert after["state"] == "disabled"
    assert after["disabled_reason"].startswith("credential write failed")


def test_create_needs_exactly_one_secret_source(client: TestClient) -> None:
    for body in (
        {"name": "x", "provider": "anthropic"},
        {
            "name": "x",
            "provider": "anthropic",
            "credential": {},
            "secret_ref": "sops:x",
        },
    ):
        assert client.post("/api/accounts", json=body, headers=ADMIN).status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        {"provider": "gitea", "credential": {"username": "u", "token": "dummy-tok"}},
        {"provider": "github", "credential": {"token": "dummy-tok"}},
    ],
)
def test_forge_tokens_are_integrations_not_accounts(client: TestClient, body) -> None:
    res = client.post("/api/accounts", json={"name": "repo", **body}, headers=ADMIN)
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "forge_provider_moved"
    assert "dummy-tok" not in res.text


def test_a_moved_forge_account_is_never_rotated(client: TestClient) -> None:
    async def moved() -> None:
        async with app.state.db.write() as tx:
            await tx.conn.execute(
                "INSERT INTO accounts (id, name, provider, kind, secret_ref, priority,"
                " state, disabled_reason, created_at, updated_at) VALUES ('moved',"
                " 'moved', 'gitea', 'api_key', 'sops:account-moved', 0, 'disabled',"
                " 'moved to forge integrations', ?, ?)",
                (ts(tx.now), ts(tx.now)),
            )

    client.portal.call(moved)  # ty: ignore[possibly-missing-attribute]
    res = client.put(
        "/api/accounts/moved/credential",
        json={"credential": {"username": "u", "token": "dummy-tok"}},
        headers=ADMIN,
    )
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "forge_provider_moved"


async def test_one_account_held_in_both_roles_exhausts_per_role(
    db: Database, store
) -> None:
    only = await add(db, store, "claude-1", "anthropic")
    await lease_role(db, store, "engine", ["anthropic"])
    await lease_role(db, store, "executor", ["anthropic"])
    task_id, attempt = await claim_task(db, A)
    async with db.write() as tx:
        result = await accounts.exhausted(
            tx,
            A,
            only,
            ExhaustedReport(
                reason="limit",
                role="executor",
                runtime_providers=["anthropic"],
                task_id=task_id,
                attempt=attempt,
            ),
            store,
        )
    assert result.lease is None
    assert await active(db) == [("engine", only)]


def _create(client: TestClient, name: str) -> dict:
    res = client.post(
        "/api/accounts",
        json={"name": name, "provider": "acme", "credential": {"api_key": "k"}},
        headers=ADMIN,
    )
    assert res.status_code == 201
    return res.json()


async def _usage_for_task(task_id: str) -> list[dict]:
    async with (
        app.state.db.read() as conn,
        conn.execute(
            "SELECT account_id, input_tokens, measurement FROM account_usage"
            " WHERE task_id = ?",
            (task_id,),
        ) as cur,
    ):
        return [dict(r) for r in await cur.fetchall()]


def test_rest_lease_is_global_and_the_retired_provider_list_restricts_nothing(
    client: TestClient,
) -> None:
    for name, provider, priority in (
        ("big", "acme", 100),
        ("small", "zeta", 1),
    ):
        res = client.post(
            "/api/accounts",
            json={
                "name": name,
                "provider": provider,
                "priority": priority,
                "credential": {"api_key": f"key-{name}"},
            },
            headers=ADMIN,
        )
        assert res.status_code == 201
    worker = register(client)
    task = claimed_task(client, worker)
    # The retired `providers` list is accepted and ignored.
    legacy = client.post(
        "/api/accounts/lease",
        json=lease_payload(task, ["acme", "zeta"], providers=["zeta"]),
        headers=worker,
    )
    assert legacy.status_code == 200 and legacy.json()["name"] == "big"
    # `runtime_providers` is capability: the best account the runtime can apply.
    capable = client.post(
        "/api/accounts/lease", json=lease_payload(task, ["zeta"]), headers=worker
    )
    assert capable.status_code == 200 and capable.json()["name"] == "small"
    # The credential rides only in the lease response, never in a listing.
    listing = client.get("/api/accounts", headers=ADMIN)
    assert "key-big" not in listing.text and "key-small" not in listing.text
    # No account is usable for a runtime that supports none of them.
    none = client.post(
        "/api/accounts/lease", json=lease_payload(task, ["nope"]), headers=worker
    )
    assert none.status_code == 409 and none.json()["detail"]["code"] == "no_account"


def test_edit_fields_and_name_conflict(client: TestClient) -> None:
    one, two = _create(client, "one"), _create(client, "two")
    res = client.patch(
        f"/api/accounts/{one['id']}",
        json={"name": "renamed", "priority": 5, "max_leases": 2, "enabled": False},
        headers=ADMIN,
    )
    body = res.json()
    assert (body["name"], body["priority"], body["max_leases"]) == ("renamed", 5, 2)
    assert body["state"] == "disabled"
    assert body["secret_ref"] == one["secret_ref"]
    res = client.patch(
        f"/api/accounts/{two['id']}", json={"name": "renamed"}, headers=ADMIN
    )
    assert (res.status_code, res.json()["detail"]["code"]) == (409, "name_taken")
    # Renaming to its own name is a no-op, not a conflict.
    res = client.patch(
        f"/api/accounts/{two['id']}", json={"name": "two"}, headers=ADMIN
    )
    assert res.status_code == 200


def test_delete_needs_admin_and_the_current_name(client: TestClient) -> None:
    account = _create(client, "doomed")
    url = f"/api/accounts/{account['id']}"
    assert client.delete(url, params={"confirm_name": "doomed"}).status_code == 401
    assert client.delete(url, headers=ADMIN).status_code == 422
    res = client.delete(url, params={"confirm_name": "other"}, headers=ADMIN)
    assert (res.status_code, res.json()["detail"]["code"]) == (409, "name_mismatch")
    client.patch(url, json={"name": "renamed"}, headers=ADMIN)
    res = client.delete(url, params={"confirm_name": "doomed"}, headers=ADMIN)
    assert (res.status_code, res.json()["detail"]["code"]) == (409, "name_mismatch")
    assert client.get(url, headers=ADMIN).status_code == 200
    res = client.delete(url, params={"confirm_name": "renamed"}, headers=ADMIN)
    assert res.status_code == 204
    assert client.get(url, headers=ADMIN).status_code == 404
    assert (
        client.delete(
            url, params={"confirm_name": "renamed"}, headers=ADMIN
        ).status_code
        == 404
    )


def test_delete_refuses_active_lease_then_succeeds_once_released(
    client: TestClient,
) -> None:
    account = _create(client, "busy")
    url = f"/api/accounts/{account['id']}"
    worker = register(client)
    task = claimed_task(client, worker)
    client.post(
        "/api/accounts/lease", json=lease_payload(task, ["acme"]), headers=worker
    )
    res = client.delete(url, params={"confirm_name": "busy"}, headers=ADMIN)
    assert (res.status_code, res.json()["detail"]["code"]) == (409, "account_in_use")
    assert client.get(url, headers=ADMIN).json()["active_leases"] == 1
    client.post("/api/accounts/release", headers=worker)
    assert (
        client.delete(url, params={"confirm_name": "busy"}, headers=ADMIN).status_code
        == 204
    )


def test_delete_detaches_usage_removes_leases_and_secret_but_not_other_accounts(
    client: TestClient,
) -> None:
    gone, kept = _create(client, "gone"), _create(client, "kept")
    worker = register(client)
    task = claimed_task(client, worker)
    leased = client.post(
        "/api/accounts/lease", json=lease_payload(task, ["acme"]), headers=worker
    ).json()
    client.post(
        f"/api/accounts/{leased['account_id']}/usage",
        json={
            "input_tokens": 3,
            "output_tokens": 4,
            "cost_usd": 0.1,
            "task_id": task["id"],
            "attempt": task["attempt"],
        },
        headers=worker,
    )
    client.post("/api/accounts/release", headers=worker)
    # Disabled accounts, with history, are deletable.
    for account in (gone, kept):
        client.patch(
            f"/api/accounts/{account['id']}", json={"enabled": False}, headers=ADMIN
        )
    secrets = app.state.secrets
    assert f"account-{gone['id']}" in secrets.names()
    res = client.delete(
        f"/api/accounts/{gone['id']}", params={"confirm_name": "gone"}, headers=ADMIN
    )
    assert res.status_code == 204
    assert f"account-{gone['id']}" not in secrets.names()
    assert f"account-{kept['id']}" in secrets.names()
    names = [a["name"] for a in client.get("/api/accounts", headers=ADMIN).json()]
    assert names == ["kept"]
    # Usage is detached (null account), not erased — attempt outcome remains.
    rows = run_on_app(client, _usage_for_task(task["id"]))
    assert len(rows) == 1
    assert rows[0]["account_id"] is None
    assert rows[0]["input_tokens"] == 3


def test_delete_rolls_back_when_the_secret_store_fails(client: TestClient) -> None:
    account = _create(client, "sticky")
    url = f"/api/accounts/{account['id']}"
    secrets = app.state.secrets

    async def fail(name: str) -> None:
        raise SecretStoreError("sops unset failed")

    original, secrets.delete = secrets.delete, fail
    try:
        res = client.delete(url, params={"confirm_name": "sticky"}, headers=ADMIN)
    finally:
        secrets.delete = original
    assert res.status_code == 503
    assert client.get(url, headers=ADMIN).status_code == 200
    assert f"account-{account['id']}" in secrets.names()


def test_delete_leaves_an_operator_managed_secret(
    client: TestClient,
) -> None:
    secrets = app.state.secrets
    asyncio.run(secrets.put("shared", {"api_key": "k"}))
    res = client.post(
        "/api/accounts",
        json={"name": "ref", "provider": "acme", "secret_ref": "sops:shared"},
        headers=ADMIN,
    )
    res = client.delete(
        f"/api/accounts/{res.json()['id']}",
        params={"confirm_name": "ref"},
        headers=ADMIN,
    )
    assert res.status_code == 204
    assert "shared" in secrets.names()


def test_delete_commit_failure_after_secret_removal_restores_the_exact_secret(
    client: TestClient,
) -> None:
    account = _create(client, "fragile")
    url = f"/api/accounts/{account['id']}"
    secrets = app.state.secrets
    name = f"account-{account['id']}"
    prior = dict(secrets.get(name))
    writer = app.state.db._writer
    original_execute, original_delete = writer.execute, secrets.delete
    removed = False

    async def delete(secret: str) -> None:
        nonlocal removed
        await original_delete(secret)
        removed = True

    async def boom() -> None:
        raise OSError("disk I/O error")

    def execute(sql, *args, **kwargs):
        if sql == "COMMIT" and removed:
            return boom()
        return original_execute(sql, *args, **kwargs)

    writer.execute, secrets.delete = execute, delete
    try:
        with pytest.raises(OSError, match="disk I/O"):
            client.delete(url, params={"confirm_name": "fragile"}, headers=ADMIN)
    finally:
        writer.execute, secrets.delete = original_execute, original_delete
    assert removed
    assert secrets.get(name) == prior
    after = client.get(url, headers=ADMIN)
    assert after.status_code == 200 and after.json()["name"] == "fragile"
    # The writer is usable again and the delete can be retried.
    res = client.delete(url, params={"confirm_name": "fragile"}, headers=ADMIN)
    assert res.status_code == 204 and secrets.get(name) is None


def test_delete_keeps_a_secret_another_account_still_references(
    client: TestClient,
) -> None:
    owner = _create(client, "owner")
    secrets = app.state.secrets
    name = f"account-{owner['id']}"
    sibling = client.post(
        "/api/accounts",
        json={"name": "sibling", "provider": "acme", "secret_ref": f"sops:{name}"},
        headers=ADMIN,
    ).json()
    res = client.delete(
        f"/api/accounts/{owner['id']}", params={"confirm_name": "owner"}, headers=ADMIN
    )
    assert res.status_code == 204 and secrets.get(name) is not None
    worker = register(client)
    task = claimed_task(client, worker)
    leased = client.post(
        "/api/accounts/lease", json=lease_payload(task, ["acme"]), headers=worker
    ).json()
    assert leased["account_id"] == sibling["id"] and leased["credential"]
    client.post("/api/accounts/release", headers=worker)
    # The last referrer takes the generated secret with it.
    res = client.delete(
        f"/api/accounts/{sibling['id']}",
        params={"confirm_name": "sibling"},
        headers=ADMIN,
    )
    assert res.status_code == 204 and secrets.get(name) is None


def test_replace_credential_keeps_state_and_validates_shape(
    client: TestClient,
) -> None:
    account = _create(client, "cursor-ish")
    url = f"/api/accounts/{account['id']}"
    client.patch(url, json={"enabled": False, "priority": 4}, headers=ADMIN)
    cred = f"{url}/credential"
    res = client.put(cred, json={"credential": {}}, headers=ADMIN)
    assert res.status_code == 422 and "non-empty" in res.text
    res = client.put(
        cred, json={"credential": {"accessToken": "new-secret-xyz"}}, headers=ADMIN
    )
    assert res.status_code == 204 and "new-secret-xyz" not in res.text
    assert app.state.secrets.get(f"account-{account['id']}") == {
        "accessToken": "new-secret-xyz"
    }
    after = client.get(url, headers=ADMIN).json()
    assert (after["state"], after["priority"], after["name"]) == (
        "disabled",
        4,
        "cursor-ish",
    )
    assert "new-secret-xyz" not in client.get("/api/accounts", headers=ADMIN).text


# -- claim gate while every managed account is exhausted ---------------------------------


async def _make_ready(db: Database) -> str:
    async with db.write() as tx:
        task = await tasks.create_task(
            tx, TaskCreate(project="demo", title="t", max_attempts=3), "admin:test"
        )
    return task.id


async def _claim(db: Database):
    async with db.write() as tx:
        return await tasks.claim(tx, A, [])


async def _task(db: Database, task_id: str):
    async with db.read() as conn:
        return await tasks.get_task(conn, task_id)


async def test_claim_is_held_while_all_accounts_are_exhausted_then_resumes(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    c1 = await add(db, store, "claude-1", "anthropic")
    # Fence claim only for lease+exhaust; cancel it so recovery cannot reclaim it
    # ahead of the held ready task (which must stay attempt 0 until first claim).
    setup_id, setup_attempt = await claim_task(db)
    async with db.write() as tx:
        await accounts.lease(
            tx, A, ["anthropic"], store, task_id=setup_id, attempt=setup_attempt
        )
    await exhaust(
        db,
        store,
        c1,
        until=clock.now + timedelta(minutes=30),
        task_id=setup_id,
        attempt=setup_attempt,
    )
    async with db.write() as tx:
        await tasks.cancel(tx, setup_id, "admin:test")
    task_id = await _make_ready(db)

    assert await _claim(db) is None
    held = await _task(db, task_id)
    assert (held.state, held.attempt, held.failures) == (S.READY, 0, 0)

    clock.advance(30 * 60)
    async with db.write() as tx:
        assert (await reap(tx)).recovered_accounts == [c1]
    await insert_agent(db, "agent-c")  # the idle agents lapsed with the clock
    async with db.write() as tx:
        claimed = await tasks.claim(tx, "agent-c", [])
    assert claimed is not None and claimed.id == task_id and claimed.attempt == 1


async def test_claim_is_not_held_while_an_account_is_available_or_none_exist(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    task_id = await _make_ready(db)
    claimed = await _claim(db)  # unmanaged fleet: no accounts rows
    assert claimed is not None and claimed.id == task_id
    async with db.write() as tx:
        await tasks.fail(tx, A, task_id, 1, "boom", "session_lost")

    c1 = await add(db, store, "claude-1", "anthropic")
    await add(db, store, "claude-2", "anthropic")
    await lease(db, store)
    await exhaust(db, store, c1, until=clock.now + timedelta(hours=1))
    async with db.read() as conn:
        assert not await tasks.awaiting_quota(conn, None)  # claude-2 is still available
    assert (await _claim(db)) is not None


async def test_ordinary_fail_reasons_still_consume_the_attempt(
    db: Database,
) -> None:
    for reason in ("worker_fail", "provider_failure", "channel_error"):
        task_id = await _make_ready(db)
        task = await _claim(db)
        assert task is not None
        async with db.write() as tx:
            await tasks.fail(tx, A, task.id, task.attempt, "x", reason)
        assert (await _task(db, task_id)).failures == 1
        async with db.write() as tx:
            await tx.conn.execute("UPDATE tasks SET state = 'cancelled'")


async def test_quota_fail_keeps_failures_and_requeues_even_on_the_last_attempt(
    db: Database,
) -> None:
    task_id = await _make_ready(db)
    async with db.write() as tx:
        await tx.conn.execute("UPDATE tasks SET failures = 2 WHERE id = ?", (task_id,))
    task = await _claim(db)
    assert task is not None
    async with db.write() as tx:
        await tasks.fail(tx, A, task.id, task.attempt, "hit your limit", "quota")
    after = await _task(db, task_id)
    assert (after.state, after.failures, after.attempt) == (S.READY, 2, 1)
    assert after.error == "hit your limit"
    assert (
        after.progress_message is not None
        and "hit your limit" in after.progress_message
    )


async def test_account_unavailable_fail_is_admission_not_a_failure(
    db: Database,
) -> None:
    task_id = await _make_ready(db)
    task = await _claim(db)
    assert task is not None
    async with db.write() as tx:
        await tasks.fail(
            tx, A, task.id, task.attempt, "apply failed", "account_unavailable"
        )
    after = await _task(db, task_id)
    assert (after.state, after.failures) == (S.READY, 0)
    assert (
        after.progress_message is not None and "apply failed" in after.progress_message
    )


async def test_claim_reserves_the_engine_account_in_the_same_transaction(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "main", "anthropic")
    task_id = await _make_ready(db)
    async with db.write() as tx:
        task, held, _ = await accounts.claim(tx, A, [], ["anthropic"], store)
    assert task is not None and task.id == task_id
    assert held is not None and held.name == "main" and held.role == "engine"
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT count(*) FROM account_leases WHERE agent_id = ? AND released_at IS NULL",
            (A,),
        ) as cur,
    ):
        assert (await cur.fetchone())[0] == 1


async def test_claim_does_not_take_a_task_no_account_can_lease(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "main", "anthropic")
    # The account exists but its credential is gone: the old claim test passed it.
    await store.delete("main")
    task_id = await _make_ready(db)
    async with db.write() as tx:
        task, held, _ = await accounts.claim(tx, A, [], ["anthropic"], store)
    assert task is None and held is None
    after = await _task(db, task_id)
    assert (after.state, after.attempt, after.failures) == (S.READY, 0, 0)


async def test_claim_keeps_the_engine_lease_an_agent_already_holds(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "main", "anthropic")
    await _make_ready(db)
    async with db.write() as tx:
        _, first, _ = await accounts.claim(tx, A, [], ["anthropic"], store)
    assert first is not None
    await _make_ready(db)
    async with db.write() as tx:
        task, second, _ = await accounts.claim(tx, A, [], ["anthropic"], store)
    assert task is not None and second is None


async def test_a_criteria_review_runs_only_on_a_subscription_account(
    db: Database, store: MemorySecretStore
) -> None:
    """Goals spec 3.1.2: no path hands the review a paid API key."""
    await add(db, store, "key", "anthropic", priority=100)
    await _make_ready(db)
    async with db.write() as tx:  # A now holds the key account
        _, held, _ = await accounts.claim(tx, A, [], ["anthropic"], store)
    assert held is not None and held.name == "key"
    async with db.write() as tx:
        review = await tasks.create_task(
            tx,
            TaskCreate(
                project="demo",
                title="review",
                kind="goal_criteria_review",
                input={"goal_id": "g"},
            ),
            "admin:test",
        )

    async def claim(agent: str):
        async with db.write() as tx:
            task, leased, _ = await accounts.claim(tx, agent, [], ["anthropic"], store)
        return task, leased

    assert await claim(B) == (None, None)
    waiting = await _task(db, review.id)
    assert (waiting.state, waiting.block_reason) == (S.BLOCKED, "awaiting_quota")
    async with db.write() as tx:
        assert await tasks.wake_waiting(tx) == []

    plan = await add(db, store, "plan", "anthropic", kind="subscription")
    assert (await _task(db, review.id)).state == S.READY
    assert await claim(A) == (None, None)  # A would keep the key it holds
    task, leased = await claim(B)
    assert task is not None and task.id == review.id
    assert leased is not None and leased.name == "plan"
    async with db.write() as tx:
        executor = await accounts.lease(
            tx,
            B,
            ["anthropic"],
            store,
            "executor",
            task_id=task.id,
            attempt=task.attempt,
        )
    assert executor.name == "plan"
    result = await exhaust(db, store, plan, B, task_id=task.id, attempt=task.attempt)
    assert result.next_account_id is None


# -- credential write is bound to the live claim and the same document --------------------


def _keyed(client: TestClient, name: str = "writer", priority: int = 0) -> dict:
    res = client.post(
        "/api/accounts",
        json={
            "name": name,
            "provider": "acme",
            "priority": priority,
            "credential": {"api_key": "tok-original"},
        },
        headers=ADMIN,
    )
    assert res.status_code == 201
    return res.json()


def _put(client, account, worker, credential, task=None, attempt=None):
    body: dict = {"credential": credential}
    if task is not None:
        body.update(task_id=task["id"], attempt=attempt or task["attempt"])
    return client.put(
        f"/api/accounts/{account['id']}/credential", json=body, headers=worker
    )


def _secret(account) -> dict:
    return app.state.secrets.get(f"account-{account['id']}")


def test_agent_credential_put_needs_a_live_claim_and_leaves_secret_unchanged(
    client: TestClient,
) -> None:
    account = _keyed(client)
    worker = register(client)
    task = claimed_task(client, worker)
    leased = client.post(
        "/api/accounts/lease", json=lease_payload(task, ["acme"]), headers=worker
    )
    assert leased.status_code == 200
    original = _secret(account)
    new = {"api_key": "tok-attacker"}
    # Lease alone, no task named.
    assert _put(client, account, worker, new).status_code == 422
    # Wrong attempt.
    assert _put(client, account, worker, new, task, attempt=99).status_code == 409
    # Someone else's task.
    other = register(client)
    other_task = claimed_task(client, other)
    assert _put(client, account, worker, new, other_task).status_code == 409
    assert _secret(account) == original
    # Claim ends (task completed) while the account lease survives.
    done = client.post(
        f"/api/tasks/{task['id']}/complete",
        json={"attempt": task["attempt"], "result": {"summary": "x"}},
        headers=worker,
    )
    assert done.status_code == 200, done.text
    stale = _put(client, account, worker, new, task)
    assert stale.status_code == 409 and "tok-attacker" not in stale.text
    assert _secret(account) == original


def test_agent_credential_put_rejects_other_shape_kind_identity_and_accounts(
    client: TestClient,
) -> None:
    account = _keyed(client, priority=5)
    foreign = _keyed(client, "other-writer")
    worker = register(client)
    task = claimed_task(client, worker)
    # No lease at all: a live claim is not enough.
    new = {"api_key": "tok-attacker"}
    assert _put(client, account, worker, new, task).status_code == 403
    client.post(
        "/api/accounts/lease", json=lease_payload(task, ["acme"]), headers=worker
    )
    original = _secret(account)
    # Extra field, a type change, another document: all refused, secret kept.
    for bad in (
        {**new, "extra": "x"},
        {"api_key": 5},
        {"token": "tok-attacker"},
    ):
        res = _put(client, account, worker, bad, task)
        assert res.status_code == 422 and "tok-attacker" not in res.text, bad
        assert _secret(account) == original
    # An account the agent does not lease.
    assert _put(client, foreign, worker, new, task).status_code == 403
    assert _secret(foreign)["api_key"] == "tok-original"
    # The same document, rotated, is accepted.
    assert _put(client, account, worker, new, task).status_code == 204
    assert _secret(account) == new


def test_agent_credential_put_cannot_change_kind(client: TestClient) -> None:
    created = client.post(
        "/api/accounts",
        json={
            "name": "claude-key",
            "provider": "anthropic",
            "credential": {"api_key": "sk-ant-api03-orig"},
        },
        headers=ADMIN,
    ).json()
    worker = register(client)
    task = claimed_task(client, worker)
    client.post(
        "/api/accounts/lease", json=lease_payload(task, ["anthropic"]), headers=worker
    )
    login = {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 1}}
    res = _put(client, created, worker, login, task)
    assert res.status_code == 422 and "sk-ant-api03-orig" not in res.text
    assert _secret(created) == {"api_key": "sk-ant-api03-orig"}


def test_lease_requires_a_claim_and_declared_providers_and_exhausted_hides_secrets(
    client: TestClient,
) -> None:
    client.post(
        "/api/accounts",
        json={"name": "a1", "provider": "acme", "credential": {"api_key": "sec-a1"}},
        headers=ADMIN,
    )
    worker = register(client)
    # No claim: nothing is delivered.
    unclaimed = client.post(
        "/api/accounts/lease",
        json={"runtime_providers": ["acme"], "task_id": "nope", "attempt": 1},
        headers=worker,
    )
    assert unclaimed.status_code == 404 and "sec-a1" not in unclaimed.text
    task = claimed_task(client, worker)
    # Undeclared provider: no account, no credential.
    undeclared = client.post(
        "/api/accounts/lease", json=lease_payload(task, ["other"]), headers=worker
    )
    assert undeclared.status_code == 409 and "sec-a1" not in undeclared.text
    # Without a token the lease route refuses.
    assert (
        client.post(
            "/api/accounts/lease", json=lease_payload(task, ["acme"])
        ).status_code
        == 401
    )


def test_usage_reports_over_http_reason_idempotency_and_lease(
    client: TestClient,
) -> None:
    mine, other = _create(client, "mine"), _create(client, "other")
    worker = register(client)
    task = claimed_task(client, worker)
    leased = client.post(
        "/api/accounts/lease", json=lease_payload(task, ["acme"]), headers=worker
    ).json()
    account_id = leased["account_id"]
    unleased = other["id"] if account_id == mine["id"] else mine["id"]
    url = f"/api/accounts/{account_id}/usage"
    # a reason belongs to a not_reported run only
    res = client.post(
        url, json={"input_tokens": 1, "reason": "no_usage_in_output"}, headers=worker
    )
    assert res.status_code == 422
    bad = {"measurement": "not_reported", "reason": "Not Valid"}
    assert client.post(url, json=bad, headers=worker).status_code == 422
    body = {
        "measurement": "not_reported",
        "reason": "no_usage_in_output",
        "role": "executor",
        "run_key": "r1:t:a:e:x:0",
    }
    for _ in range(2):  # same key twice: both 204, one row
        assert client.post(url, json=body, headers=worker).status_code == 204
    got = client.get(f"/api/accounts/{account_id}", headers=ADMIN).json()
    total = got["usage_total"]
    assert (total["runs"], total["unmeasured_runs"], total["measured_runs"]) == (
        1,
        1,
        0,
    )
    assert total["unmeasured_reasons"] == {"no_usage_in_output": 1}
    assert total["runs_by_role"] == {"executor": 1}
    assert got["quota_status"]["reason"] == "no_provider_source"
    now = datetime.now(UTC)
    # check-tests: allow elapsed-time — a query window around the server clock, not a delta
    since, until = now - timedelta(days=1), now + timedelta(days=1)
    series = client.get(
        "/api/accounts/usage",
        params={
            "from": since.isoformat(),
            "to": until.isoformat(),
            "bucket": "day",
            "account_id": account_id,
        },
        headers=ADMIN,
    )
    assert series.status_code == 200
    totals = series.json()["accounts"][0]["totals"]
    assert (totals["measured_runs"], totals["unmeasured_reasons"]) == (
        0,
        {"no_usage_in_output": 1},
    )
    # an account the caller holds no lease on
    res = client.post(
        f"/api/accounts/{unleased}/usage",
        json={"input_tokens": 1},
        headers=worker,
    )
    assert res.status_code == 403
    client.post("/api/accounts/release", headers=worker)  # no lease at all
    assert client.post(url, json={"input_tokens": 1}, headers=worker).status_code == 403


# -- credential proxy leases (credential-proxy spec 3.2, 6) ------------------------------


async def proxy_lease(db: Database, store, name: str = "px", agent=A):
    """A proxy lease and the account it holds, for the lease-ending tests."""
    account_id = await add(db, store, name, "anthropic")
    task_id, attempt = await claim_task(db, agent)
    async with db.write() as tx:
        leased = await accounts.lease(
            tx,
            agent,
            ["anthropic"],
            store,
            task_id=task_id,
            attempt=attempt,
            proxy=True,
        )
    return leased, account_id, task_id


async def replay_events(db: Database, resolver, after: int = 0) -> None:
    """Feed the committed events to the proxy's resolver as the bus would."""
    import json

    from argus_api.events import Event

    async with (
        db.read() as conn,
        conn.execute(
            "SELECT id, at, actor, subject_type, subject_id, kind, data FROM events"
            " WHERE id > ? ORDER BY id",
            (after,),
        ) as cur,
    ):
        for r in await cur.fetchall():
            resolver.apply_event(
                Event(
                    r["id"],
                    datetime.fromisoformat(r["at"]),
                    r["actor"],
                    r["subject_type"],
                    r["subject_id"],
                    r["kind"],
                    json.loads(r["data"]),
                )
            )


async def last_event_id(db: Database) -> int:
    async with db.read() as conn, conn.execute("SELECT max(id) FROM events") as cur:
        return (await cur.fetchone())[0] or 0


async def _release(db, store, leased, account_id, task_id) -> None:
    async with db.write() as tx:
        await accounts.release(tx, A, "released")


async def _exhausted(db, store, leased, account_id, task_id) -> None:
    await exhaust(db, store, account_id, task_id=task_id, attempt=1)


async def _auth_rejected(db, store, leased, account_id, task_id) -> None:
    from argus_core.accounts import AuthRejectedReport

    async with db.write() as tx:
        await accounts.auth_rejected(
            tx,
            A,
            account_id,
            AuthRejectedReport(task_id=task_id, attempt=1, source="structured"),
        )


async def _task_cancelled(db, store, leased, account_id, task_id) -> None:
    async with db.write() as tx:
        await tasks.release(tx, task_id, "admin:test", "operator took it back")


async def _task_completed(db, store, leased, account_id, task_id) -> None:
    async with db.write() as tx:
        await tasks.complete(tx, A, task_id, 1, TaskResult(summary="done"))


async def _agent_lost(db, store, leased, account_id, task_id) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE agents SET last_heartbeat_at = ? WHERE id = ?",
            (ts(tx.now - timedelta(hours=1)), A),
        )
        await reap(tx)


@pytest.mark.parametrize(
    "end",
    [
        _release,
        _exhausted,
        _auth_rejected,
        _task_cancelled,
        _task_completed,
        _agent_lost,
    ],
)
async def test_every_lease_ending_path_kills_the_proxy_token(
    db: Database, store: MemorySecretStore, end
) -> None:
    from argus_api.proxy.resolver import LeaseResolver, ProxyAuthError

    leased, account_id, task_id = await proxy_lease(db, store)
    resolver = LeaseResolver(db, store)
    await resolver.resolve(leased.lease_id)
    assert len(resolver) == 1
    marker = await last_event_id(db)
    await end(db, store, leased, account_id, task_id)
    assert (await active(db)) == []
    await replay_events(db, resolver, marker)
    assert len(resolver) == 0  # the events evicted the cached grant
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve(leased.lease_id)
    assert err.value.code == "proxy_lease_inactive"


async def test_deleting_the_account_evicts_its_cached_grants(
    db: Database, store: MemorySecretStore
) -> None:
    from argus_api.proxy.resolver import LeaseResolver, ProxyAuthError

    leased, account_id, _ = await proxy_lease(db, store, "doomed")
    resolver = LeaseResolver(db, store)
    await resolver.resolve(leased.lease_id)
    async with db.write() as tx:  # the lease ends without an event of its own
        await tx.conn.execute(
            "UPDATE account_leases SET released_at = ? WHERE id = ?",
            (ts(tx.now), leased.lease_id),
        )
    marker = await last_event_id(db)
    async with db.write() as tx:
        await accounts.delete_account(tx, account_id, "doomed", "admin:test")
    await replay_events(db, resolver, marker)
    assert len(resolver) == 0
    with pytest.raises(ProxyAuthError):
        await resolver.resolve(leased.lease_id)


async def test_release_event_names_only_proxy_leases(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "plain", "anthropic")
    await lease(db, store, A)  # not a proxy lease
    marker = await last_event_id(db)
    async with db.write() as tx:
        await accounts.release(tx, A, "released")
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT count(*) FROM events WHERE id > ? AND kind = 'account.lease_released'",
            (marker,),
        ) as cur,
    ):
        assert (await cur.fetchone())[0] == 0

    leased, _, _ = await proxy_lease(db, store, "proxied")
    marker = await last_event_id(db)
    async with db.write() as tx:
        await accounts.release(tx, A, "released")
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT data FROM events WHERE id > ? AND kind = 'account.lease_released'",
            (marker,),
        ) as cur,
    ):
        rows = await cur.fetchall()
    assert len(rows) == 1
    assert leased.lease_id in rows[0]["data"]


@pytest.fixture
def proxy_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[TestClient]:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{port}")
    with TestClient(app) as c:
        app.state.secrets = MemorySecretStore()
        yield c
    del app.state.credential_proxy  # `main` leaves it behind after shutdown


def _proxy_setup(client: TestClient) -> tuple[dict, dict, str]:
    secret = "sk-ant-api03-SUPER-SECRET"
    res = client.post(
        "/api/accounts",
        json={
            "name": "claude-px",
            "provider": "anthropic",
            "credential": {"api_key": secret},
        },
        headers=ADMIN,
    )
    assert res.status_code == 201
    worker = register(client)
    return worker, claimed_task(client, worker), secret


def test_inline_lease_is_unchanged_and_proxy_lease_carries_no_secret(
    proxy_client: TestClient,
) -> None:
    client = proxy_client
    worker, task, secret = _proxy_setup(client)

    plain = client.post(
        "/api/accounts/lease", json=lease_payload(task, ["anthropic"]), headers=worker
    )
    assert plain.status_code == 200
    assert plain.json()["credential"] == {"api_key": secret}
    assert plain.json()["proxy"] is None
    client.post("/api/accounts/release", headers=worker)

    leased = client.post(
        "/api/accounts/lease",
        json=lease_payload(task, ["anthropic"], credential_delivery="proxy"),
        headers=worker,
    )
    assert leased.status_code == 200
    body = leased.json()
    assert secret not in leased.text
    assert body["credential"] == {}
    port = app.state.credential_proxy.server.port
    assert body["proxy"]["base_url"] == f"http://127.0.0.1:{port}/proxy/anthropic"
    assert (
        body["settings"] is None
        or body["settings"]["base_url"] == (body["proxy"]["base_url"])
    )
    token = body["proxy"]["token"]
    assert app.state.credential_proxy.tokens.verify(token) == body["lease_id"]

    # The mid-lease refresh endpoint never hands the secret back either.
    refreshed = client.post(
        f"/api/accounts/{body['account_id']}/credential/refresh",
        json={"task_id": task["id"], "attempt": task["attempt"]},
        headers=worker,
    )
    assert secret not in refreshed.text


def test_proxy_openai_subscription_lease_exposes_workspace_id_only(
    proxy_client: TestClient,
) -> None:
    client = proxy_client
    workspace = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    secret_access = "access-token-MUST-NOT-LEAK"
    res = client.post(
        "/api/accounts",
        json={
            "name": "codex-sub",
            "provider": "openai",
            "credential": {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": SYNTHETIC_CHATGPT_ID_TOKEN,
                    "access_token": secret_access,
                    "refresh_token": "refresh-token-MUST-NOT-LEAK",
                    "account_id": workspace,
                },
            },
        },
        headers=ADMIN,
    )
    assert res.status_code == 201
    worker = register(client)
    task = claimed_task(client, worker)
    leased = client.post(
        "/api/accounts/lease",
        json=lease_payload(task, ["openai"], credential_delivery="proxy"),
        headers=worker,
    )
    assert leased.status_code == 200, leased.text
    body = leased.json()
    assert secret_access not in leased.text
    assert body["credential"] == {"chatgpt_workspace_id": workspace}
    assert body["proxy"]["connect_url"]


def test_proxy_openai_subscription_without_workspace_id_refuses_proxy_lease(
    proxy_client: TestClient,
) -> None:
    client = proxy_client
    res = client.post(
        "/api/accounts",
        json={
            "name": "codex-bad",
            "provider": "openai",
            "credential": {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": SYNTHETIC_CHATGPT_ID_TOKEN,
                    "access_token": "access-token-MUST-NOT-LEAK",
                    "refresh_token": "refresh-token-MUST-NOT-LEAK",
                },
            },
        },
        headers=ADMIN,
    )
    assert res.status_code == 201
    worker = register(client)
    task = claimed_task(client, worker)
    leased = client.post(
        "/api/accounts/lease",
        json=lease_payload(task, ["openai"], credential_delivery="proxy"),
        headers=worker,
    )
    assert leased.status_code == 409
    assert leased.json()["detail"]["code"] == "codex_workspace_routing"
    assert "access-token-MUST-NOT-LEAK" not in leased.text

    async def active_for(agent_id: str) -> int:
        async with (
            app.state.db.read() as conn,
            conn.execute(
                "SELECT count(*) FROM account_leases"
                " WHERE agent_id = ? AND released_at IS NULL",
                (agent_id,),
            ) as cur,
        ):
            return (await cur.fetchone())[0]

    assert run_on_app(proxy_client, active_for(task["assignee_agent_id"])) == 0


def test_proxy_openai_claim_without_workspace_id_voids_claim_and_leaves_no_leases(
    proxy_client: TestClient,
) -> None:
    client = proxy_client
    res = client.post(
        "/api/accounts",
        json={
            "name": "codex-claim-bad",
            "provider": "openai",
            "credential": {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": SYNTHETIC_CHATGPT_ID_TOKEN,
                    "access_token": "access-token-MUST-NOT-LEAK",
                    "refresh_token": "refresh-token-MUST-NOT-LEAK",
                },
            },
        },
        headers=ADMIN,
    )
    assert res.status_code == 201
    boot = client.post("/api/agents/bootstrap-tokens", json={}, headers=ADMIN).json()
    reg = client.post(
        "/api/agents/register", json={"bootstrap_token": boot["token"]}
    ).json()
    worker = {"Authorization": f"Bearer {reg['token']}"}
    agent_id = reg["agent"]["id"]
    created = client.post(
        "/api/tasks",
        json={"project": "demo", "title": "proxy codex claim"},
        headers=ADMIN,
    )
    assert created.status_code == 201
    task_id = created.json()["id"]
    claim = client.post(
        "/api/tasks/claim",
        json={
            "capabilities": ["repository:write"],
            "runtime_providers": ["openai"],
            "credential_delivery": "proxy",
        },
        headers=worker,
    )
    assert claim.status_code == 409
    assert claim.json()["detail"]["code"] == "codex_workspace_routing"
    assert "access-token-MUST-NOT-LEAK" not in claim.text
    task = client.get(f"/api/tasks/{task_id}", headers=ADMIN).json()
    assert task["state"] == "ready"
    assert task.get("assignee_agent_id") is None

    async def active_for(holder: str) -> int:
        async with (
            app.state.db.read() as conn,
            conn.execute(
                "SELECT count(*) FROM account_leases"
                " WHERE agent_id = ? AND released_at IS NULL",
                (holder,),
            ) as cur,
        ):
            return (await cur.fetchone())[0]

    assert run_on_app(proxy_client, active_for(agent_id)) == 0


def test_proxy_anthropic_claim_still_succeeds_alongside_openai_routing_gate(
    proxy_client: TestClient,
) -> None:
    client = proxy_client
    assert (
        client.post(
            "/api/accounts",
            json={
                "name": "anthropic-neighbor",
                "provider": "anthropic",
                "credential": {"api_key": "sk-ant-api03-neighbor-test-key"},
            },
            headers=ADMIN,
        ).status_code
        == 201
    )
    worker = register(client)
    created = client.post(
        "/api/tasks",
        json={"project": "demo", "title": "anthropic proxy claim"},
        headers=ADMIN,
    )
    assert created.status_code == 201
    claim = client.post(
        "/api/tasks/claim",
        json={
            "capabilities": ["repository:write"],
            "runtime_providers": ["anthropic"],
            "credential_delivery": "proxy",
        },
        headers=worker,
    )
    assert claim.status_code == 200, claim.text
    engine = claim.json()["engine_lease"]
    assert engine is not None
    assert engine["credential"] == {}
    assert engine["proxy"]["token"]


@pytest.fixture
def proxy_minter(tmp_path: Path):
    from argus_api.proxy.tokens import TokenMinter

    return TokenMinter(tmp_path / "proxy-ca")


PROXY_CLIENT_ADDR = "127.0.0.1:9"
# Placeholder ChatGPT id_token for proxy/routing tests (not a JWT; must stay low-entropy).
SYNTHETIC_CHATGPT_ID_TOKEN = "id-token-TEST-FIXTURE-0"
OPENAI_CHATGPT_BAD = {
    "auth_mode": "chatgpt",
    "tokens": {
        "id_token": SYNTHETIC_CHATGPT_ID_TOKEN,
        "access_token": "access-token",
        "refresh_token": "refresh-token",
    },
}
OPENAI_CHATGPT_GOOD = {
    **OPENAI_CHATGPT_BAD,
    "tokens": {
        **OPENAI_CHATGPT_BAD["tokens"],
        "account_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
    },
}


async def _add_openai_chatgpt(
    db: Database, store: MemorySecretStore, name: str, credential: dict
) -> str:
    await store.put(name, credential)
    async with db.write() as tx:
        account = await accounts.create_account(
            tx,
            name,
            AccountCreate(
                name=name,
                provider="openai",
                kind="subscription",
                secret_ref=f"sops:{name}",
            ),
            f"sops:{name}",
            "admin:test",
            store,
        )
    return account.id


async def test_proxy_claim_rejects_held_inline_openai_before_claiming_another_task(
    db: Database,
    store: MemorySecretStore,
    proxy_minter,
) -> None:
    await _add_openai_chatgpt(db, store, "codex-held", OPENAI_CHATGPT_BAD)
    await _make_ready(db)
    async with db.write() as tx:
        first, lease, _ = await accounts.claim(tx, A, [], ["openai"], store)
        assert first is not None and lease is not None
    task2_id = await _make_ready(db)
    with pytest.raises(ConflictError) as exc:
        async with db.write() as tx:
            await accounts.claim(
                tx,
                A,
                [],
                ["openai"],
                store,
                proxy=True,
                proxy_minter=proxy_minter,
                proxy_base=PROXY_CLIENT_ADDR,
            )
    assert exc.value.code == "codex_workspace_routing"
    assert await active(db, A) == [("engine", "codex-held")]
    assert (await _task(db, task2_id)).state == S.READY


async def test_proxy_claim_delivers_held_engine_in_the_claim_transaction(
    db: Database,
    store: MemorySecretStore,
    proxy_minter,
) -> None:
    workspace = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    await _add_openai_chatgpt(db, store, "codex-good", OPENAI_CHATGPT_GOOD)
    await _make_ready(db)
    async with db.write() as tx:
        first, lease, _ = await accounts.claim(
            tx,
            A,
            [],
            ["openai"],
            store,
            proxy=True,
            proxy_minter=proxy_minter,
            proxy_base=PROXY_CLIENT_ADDR,
        )
    assert first is not None and lease is not None and lease.proxy is not None
    assert lease.credential.get("chatgpt_workspace_id") == workspace
    await _make_ready(db)
    async with db.write() as tx:
        second, held, _ = await accounts.claim(
            tx,
            A,
            [],
            ["openai"],
            store,
            proxy=True,
            proxy_minter=proxy_minter,
            proxy_base=PROXY_CLIENT_ADDR,
        )
    assert second is not None and held is not None and held.proxy is not None
    assert held.credential.get("chatgpt_workspace_id") == workspace


async def test_try_lease_proxy_refuses_openai_chatgpt_without_workspace(
    db: Database, store: MemorySecretStore
) -> None:
    await _add_openai_chatgpt(db, store, "codex-exec", OPENAI_CHATGPT_BAD)
    with pytest.raises(ConflictError) as exc:
        async with db.write() as tx:
            await accounts._try_lease(tx, A, store, "engine", ["openai"], proxy=True)
    assert exc.value.code == "codex_workspace_routing"
    assert await active(db) == []


def test_proxy_lease_is_refused_while_the_proxy_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_BIND", raising=False)
    with TestClient(app) as client:
        app.state.secrets = MemorySecretStore()
        worker, task, secret = _proxy_setup(client)
        res = client.post(
            "/api/accounts/lease",
            json=lease_payload(task, ["anthropic"], credential_delivery="proxy"),
            headers=worker,
        )
        assert (res.status_code, res.json()["detail"]["code"]) == (
            409,
            "credential_proxy_disabled",
        )
        assert secret not in res.text
        # Nothing was leased by the refused request, and inline delivery still works.
        inline = client.post(
            "/api/accounts/lease",
            json=lease_payload(task, ["anthropic"]),
            headers=worker,
        )
        assert inline.json()["credential"] == {"api_key": secret}
