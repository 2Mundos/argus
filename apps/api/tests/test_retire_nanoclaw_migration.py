"""Migration 0108 (Phase 6 NanoClaw retirement) and Copilot retirement behaviour."""

from __future__ import annotations

import json
from pathlib import Path

import aiosqlite
from api_support import insert_agent, insert_project
from argus_api.accounts import service as accounts
from argus_api.db import Database, ts
from argus_api.db.migrate import load_migrations
from argus_api.fleet import service as fleet
from argus_api.secrets import MemorySecretStore
from argus_api.tasks import execution_routes as routes
from argus_api.tasks import service as tasks
from argus_api.tasks.independent_review.routing import review_route, usable_providers
from argus_api.tasks.route import diagnose_route
from argus_core.accounts import AccountCreate
from argus_core.execution_chains import (
    COPILOT_ROUTE_SKIP_REASON,
    EXECUTION_CAPABILITIES,
    WORKER_EXECUTION_CAPABILITIES,
    ExecutionChains,
)
from argus_core.tasks import TaskCreate

PRESERVED_TABLES = ("tasks", "instances", "events", "model_executions")
ALL_CAPS = [
    "execution-chains-v1",
    *[c.id for c in EXECUTION_CAPABILITIES],
    *[c.id for c in WORKER_EXECUTION_CAPABILITIES],
]


async def _snapshot_tables(conn: aiosqlite.Connection) -> dict[str, list[tuple]]:
    snap: dict[str, list[tuple]] = {}
    for table in PRESERVED_TABLES:
        async with conn.execute(f"SELECT * FROM {table} ORDER BY rowid") as cur:
            snap[table] = [tuple(row) for row in await cur.fetchall()]
    return snap


async def _seed_pre108(path: Path) -> dict[str, list[tuple]]:
    """Build a realistic pre-0108 database with NanoClaw pools, chains and history."""
    t0 = "2026-12-01T00:00:00+00:00"
    migrations = load_migrations()
    pre = [m for m in migrations if m.version < 108]
    db = await Database.open(path, migrations=pre)
    try:
        await insert_project(db, "demo")
        await insert_project(db, "other")
        await insert_agent(db, "ag1")

        global_chains = {
            "version": 1,
            "difficulties": {
                "simple": [
                    {
                        "id": "nc-claude",
                        "mode": "single",
                        "runtime": "nanoclaw",
                        "harness": {
                            "adapter": "claude",
                            "provider": "anthropic",
                            "model": {"source": "explicit", "id": "claude-haiku-5-5"},
                        },
                    }
                ],
                "hard": [
                    {
                        "id": "nc-copilot",
                        "mode": "paired",
                        "runtime": "nanoclaw",
                        "harness": {
                            "adapter": "claude",
                            "provider": "anthropic",
                            "model": {"source": "explicit", "id": "claude-opus-5-5"},
                        },
                        "executor": {
                            "adapter": "copilot",
                            "provider": "copilot",
                            "model": {"source": "explicit", "id": "gpt-5"},
                        },
                    }
                ],
            },
        }
        project_chains = {
            "version": 1,
            "difficulties": {
                "standard": [
                    {
                        "id": "proj-codex",
                        "mode": "single",
                        "runtime": "nanoclaw",
                        "harness": {
                            "adapter": "codex",
                            "provider": "openai",
                            "model": {"source": "explicit", "id": "gpt-6-luna"},
                        },
                    }
                ]
            },
        }
        nanoclaw_opts = {
            "install_dir": "/opt/nanoclaw",
            "instances_root": "/tmp/nc",
            "agent_image": "ghcr.io/2mundos/argus-nanoclaw-agent:v0.39.0",
            "onecli_url": "http://onecli:10254",
            "docker_socket": "/var/run/docker.sock",
            "keep_alive": True,
            "repositories": {},
        }
        worker_opts = {
            "workspaces_root": "/var/lib/argus/workspaces",
            "agent_image": "ghcr.io/2mundos/argus-worker-agent:v0.39.0",
            "keep_alive": True,
            "repositories": {},
        }
        insert_pool = (
            "INSERT INTO pools (name, target, runtime, image, capabilities,"
            " agents_per_instance, desired_replicas, max_replicas, config,"
            " created_at, updated_at, system)"
            " VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)"
        )
        async with db.write() as tx:
            await tx.conn.execute(
                insert_pool,
                (
                    "prometheus",
                    "docker",
                    "nanoclaw",
                    "ghcr.io/2mundos/argus-nanoclaw-host:v0.39.0",
                    json.dumps(
                        [
                            "execution-chains-v1",
                            "nanoclaw:harness:claude:anthropic",
                            "nanoclaw:executor:codex:openai",
                            "repository:write",
                        ]
                    ),
                    3,
                    4,
                    json.dumps(
                        {
                            "env": {},
                            "docker": {"network": "argus-onecli-control"},
                            "nanoclaw": nanoclaw_opts,
                            "template": "nanoclaw-socket",
                        }
                    ),
                    t0,
                    t0,
                    None,
                ),
            )
            await tx.conn.execute(
                insert_pool,
                (
                    "orchestrator",
                    "docker",
                    "nanoclaw",
                    "ghcr.io/2mundos/argus-nanoclaw-host:v0.39.0",
                    "[]",
                    1,
                    1,
                    json.dumps(
                        {
                            "env": {},
                            "docker": {"network": "onecli-control"},
                            "nanoclaw": nanoclaw_opts,
                            "template": "nanoclaw-orchestrator",
                        }
                    ),
                    t0,
                    t0,
                    "orchestrator",
                ),
            )
            await tx.conn.execute(
                insert_pool,
                (
                    "native",
                    "docker",
                    "worker",
                    "ghcr.io/2mundos/argus-worker:v0.39.0",
                    json.dumps(["worker:harness:claude:anthropic", "repository:write"]),
                    0,
                    2,
                    json.dumps({"env": {}, "worker": worker_opts}),
                    t0,
                    t0,
                    None,
                ),
            )
            await tx.conn.execute(
                "INSERT INTO instances (id, pool, provider_ref, state, created_at, terminated_at)"
                " VALUES ('inst-1', 'prometheus', 'docker:old-1', 'terminated', ?, ?)",
                (t0, t0),
            )
            task = await tasks.create_task(
                tx,
                TaskCreate(project="demo", title="historical task"),
                "admin:test",
            )
            await tx.conn.execute(
                "INSERT INTO model_executions"
                " (id, task_id, attempt, key, layer, state, engine, provider,"
                "  recorded_at, updated_at)"
                " VALUES ('exec-1', ?, 1, 'k1', 'harness', 'succeeded', 'claude',"
                "  'anthropic', ?, ?)",
                (task.id, t0, t0),
            )
            # Global compact JSON and project spaced JSON both normalize cleanly.
            await tx.conn.execute(
                "INSERT INTO settings (scope, key, value, updated_by, updated_at)"
                " VALUES ('global', 'execution.chains', ?, 'admin:test', ?)",
                (json.dumps(global_chains, separators=(",", ":")), t0),
            )
            await tx.conn.execute(
                "INSERT INTO settings (scope, key, value, updated_by, updated_at)"
                " VALUES ('demo', 'execution.chains', ?, 'admin:test', ?)",
                (json.dumps(project_chains), t0),
            )
            await tx.conn.execute(
                "INSERT INTO settings (scope, key, value, updated_by, updated_at)"
                " VALUES ('global', 'orchestrator.runtime', '\"nanoclaw\"', 'admin:test', ?)",
                (t0,),
            )

        async with db.read() as conn:
            before = await _snapshot_tables(conn)
        assert all(len(rows) >= 1 for rows in before.values())
        return before
    finally:
        await db.close()


async def test_retire_nanoclaw_migration_preserves_history_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "argus.db"
    before = await _seed_pre108(db_path)

    # Upgrade to HEAD (applies 0108_retire_nanoclaw.sql).
    db = await Database.open(db_path)
    try:
        async with db.read() as conn:
            # 1. Historical rows preserved bit-for-bit.
            after = await _snapshot_tables(conn)
            assert after == before

            # 2. Non-system NanoClaw pool: zeroed, retired, normalized caps, readable via Pool
            #    (loader tolerance exposes retired `runtime='nanoclaw'` rows as `plain`).
            prom = await fleet.get_pool(conn, "prometheus")
            assert prom.runtime == "plain"
            assert prom.desired_replicas == 0
            assert prom.max_replicas == 0
            assert prom.capabilities == [
                "execution-chains-v1",
                "worker:harness:claude:anthropic",
                "worker:executor:codex:openai",
                "repository:write",
            ]
            async with conn.execute(
                "SELECT config FROM pools WHERE name = 'prometheus'"
            ) as cur:
                prom_cfg = json.loads((await cur.fetchone())[0])
            assert prom_cfg["retired"] is True
            assert prom_cfg["retired_reason"] == "phase6_nanoclaw"

            # 3. System orchestrator pool converted cleanly to builtin.
            orch = await fleet.get_pool(conn, "orchestrator")
            assert (orch.target, orch.runtime, orch.image) == (
                "inprocess",
                "builtin",
                "builtin",
            )
            assert orch.template is None
            assert orch.capabilities == []
            assert orch.system == "orchestrator"

            # 4. Native worker pool untouched.
            native = await fleet.get_pool(conn, "native")
            assert native.runtime == "worker"
            assert native.max_replicas == 2

            # 5. Global & per-project execution.chains normalized and still valid.
            for scope in ("global", "demo"):
                async with conn.execute(
                    "SELECT value FROM settings WHERE scope = ? AND key = 'execution.chains'",
                    (scope,),
                ) as cur:
                    raw = (await cur.fetchone())[0]
                assert "nanoclaw" not in raw
                parsed = ExecutionChains.model_validate_json(raw)
                assert parsed.difficulties

            # 6. orchestrator.runtime moved from nanoclaw to builtin.
            async with conn.execute(
                "SELECT value FROM settings WHERE scope = 'global' AND key = 'orchestrator.runtime'"
            ) as cur:
                assert json.loads((await cur.fetchone())[0]) == "builtin"
    finally:
        await db.close()

    # 7. Idempotency: re-running 0108 SQL directly on the upgraded DB changes zero rows.
    mig108 = next(m for m in load_migrations() if m.version == 108)
    conn = await aiosqlite.connect(db_path)
    try:
        before_pools = await (
            await conn.execute("SELECT * FROM pools ORDER BY name")
        ).fetchall()
        before_settings = await (
            await conn.execute("SELECT * FROM settings ORDER BY scope, key")
        ).fetchall()
        await conn.execute("PRAGMA foreign_keys = OFF")
        await conn.executescript(mig108.sql)
        await conn.commit()
        after_pools = await (
            await conn.execute("SELECT * FROM pools ORDER BY name")
        ).fetchall()
        after_settings = await (
            await conn.execute("SELECT * FROM settings ORDER BY scope, key")
        ).fetchall()
        assert after_pools == before_pools
        assert after_settings == before_settings
    finally:
        await conn.close()


async def test_copilot_chain_entries_are_skipped_with_visible_reason_and_never_leased(
    db: Database,
) -> None:
    await insert_agent(db, "ag1")
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE agents SET capabilities = ?, runtime_providers = ? WHERE id = 'ag1'",
            (json.dumps(ALL_CAPS), json.dumps(["anthropic", "copilot"])),
        )
    store = MemorySecretStore()
    await store.put("copilot-1", {"token": "github_pat_" + "a" * 30})
    await store.put("claude-1", {"api_key": "sk-ant-api03-fake"})
    async with db.write() as tx:
        await accounts.create_account(
            tx,
            "acc-copilot",
            AccountCreate(
                name="copilot-top",
                provider="copilot",
                kind="subscription",
                secret_ref="sops:copilot-1",
                priority=100,
            ),
            "sops:copilot-1",
            "admin:test",
            store,
        )
        claude = await accounts.create_account(
            tx,
            "acc-claude",
            AccountCreate(
                name="claude-1",
                provider="anthropic",
                kind="api_key",
                secret_ref="sops:claude-1",
                priority=10,
            ),
            "sops:claude-1",
            "admin:test",
            store,
        )
        chains = {
            "version": 1,
            "difficulties": {
                "standard": [
                    {
                        "id": "copilot-pair",
                        "mode": "paired",
                        "runtime": "worker",
                        "harness": {
                            "adapter": "claude",
                            "provider": "anthropic",
                            "model": {"source": "explicit", "id": "claude-sonnet-5-5"},
                        },
                        "executor": {
                            "adapter": "copilot",
                            "provider": "copilot",
                            "model": {"source": "explicit", "id": "gpt-5"},
                        },
                    },
                    {
                        "id": "claude-only",
                        "mode": "single",
                        "runtime": "worker",
                        "harness": {
                            "adapter": "claude",
                            "provider": "anthropic",
                            "model": {"source": "explicit", "id": "claude-sonnet-5-5"},
                        },
                    },
                ]
            },
        }
        await tx.conn.execute(
            "INSERT INTO settings (scope, key, value, updated_by, updated_at)"
            " VALUES ('global', 'execution.chains', ?, 'admin:test', ?)",
            (json.dumps(chains), ts(tx.now)),
        )
        task = await tasks.create_task(
            tx,
            TaskCreate(project="demo", title="skip copilot", difficulty="standard"),
            "admin:test",
        )

    async with db.read() as conn:
        row = await tasks.task_row(conn, task.id)
        policy = await routes.resolve(conn, row)
        assert policy is not None
        # Copilot alternative alone is never eligible even if a worker advertises copilot.
        assert not await routes.alternative_eligible(
            conn,
            tx.now,
            policy.alternatives[0],
            None,
            ALL_CAPS,
            ["anthropic", "copilot"],
        )
        assert "copilot" not in await usable_providers(conn, ts(tx.now))

    # Admission skips Copilot with a visible reason and leases Claude instead.
    async with db.write() as tx:
        row = await tasks.task_row(tx.conn, task.id)
        policy = await routes.resolve(tx.conn, row)
        assert policy is not None
        reserved = await routes.reserve(
            tx,
            row,
            policy,
            "ag1",
            ["anthropic", "copilot"],
            ALL_CAPS,
            store,
            None,
        )
        assert reserved is not None
        selection, engine_lease, executor_lease = reserved
        assert selection.alternative.id == "claude-only"
        assert engine_lease.account_id == claude.id
        assert executor_lease is None

    # The visible skip reason appears in GET /api/tasks/{id}/route diagnostics.
    async with db.read() as conn:
        diag = await diagnose_route(conn, tx.now, task.id)
        assert diag.execution is not None
        assert diag.execution.skips == [
            {
                "index": 0,
                "id": "copilot-pair",
                "reason": COPILOT_ROUTE_SKIP_REASON,
            }
        ]
        # No copilot lease was ever issued.
        async with conn.execute(
            "SELECT count(*) FROM account_leases l JOIN accounts a ON a.id = l.account_id"
            " WHERE a.provider = 'copilot'"
        ) as cur:
            assert (await cur.fetchone())[0] == 0

        # Independent reviewer also skips Copilot alternatives.
        rev = await review_route(
            conn,
            tx.now,
            row,
            mode="different_model",
            models={"gpt-5-other"},
            providers={"openai"},
            accounts=set(),
        )
        assert rev is not None
        rev_alts, rev_meta = rev
        assert [a.id for a in rev_alts] == ["claude-only"]
        assert any(
            s.id == "copilot-pair" and s.reason == "unavailable"
            for s in rev_meta.skipped
        )


async def test_loader_tolerates_unmigrated_nanoclaw_rows_and_settings(
    tmp_path: Path,
) -> None:
    """Even before migration 0108 runs (or on a restored backup), stored
    `nanoclaw` pool rows, `orchestrator.runtime = "nanoclaw"`, and legacy
    `"runtime": "nanoclaw"` chains load cleanly without crashing."""
    from argus_api.settings import service as settings_service

    db_path = tmp_path / "pre108.db"
    await _seed_pre108(db_path)

    migrations = [m for m in load_migrations() if m.version < 108]
    db = await Database.open(db_path, migrations=migrations)
    try:
        async with db.read() as conn:
            prom = await fleet.get_pool(conn, "prometheus")
            assert prom.runtime == "plain"
            assert prom.desired_replicas == 0
            assert prom.max_replicas == 0
            assert "worker:harness:claude:anthropic" in prom.capabilities

            orch = await fleet.get_pool(conn, "orchestrator")
            assert (orch.target, orch.runtime, orch.image) == (
                "inprocess",
                "builtin",
                "builtin",
            )

            assert (
                await settings_service.global_value(conn, "orchestrator.runtime")
                == "builtin"
            )

            global_chains = await routes.policy_setting(conn, "global")
            assert (
                global_chains.value["difficulties"]["simple"][0]["runtime"] == "worker"
            )
            demo_chains = await routes.policy_setting(conn, "demo")
            assert (
                demo_chains.value["difficulties"]["standard"][0]["runtime"] == "worker"
            )
    finally:
        await db.close()
