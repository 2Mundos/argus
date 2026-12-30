"""Instance export and import through the real services (instance-export.spec.md)."""

import json
import zipfile
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from api_support import FakeClock, insert_agent
from argus_api.accounts import service as accounts
from argus_api.config import Settings
from argus_api.db import Database
from argus_api.fleet import service as fleet
from argus_api.portability.export import build_export
from argus_api.portability.import_ import run_import
from argus_api.secrets import MemorySecretStore
from argus_api.tasks import service as tasks
from argus_core.accounts import AccountCreate
from argus_core.fleet import PoolUpsert
from argus_core.tasks import TaskCreate

PASS = "correct horse battery"
ENV_SENTINEL = "SENTINEL-pool-env-value"
KEY_SENTINEL = "SENTINEL-account-key"


@pytest.fixture
async def target(tmp_path: Path, clock: FakeClock) -> AsyncGenerator[Database]:
    database = await Database.open(tmp_path / "target" / "argus.db", clock=clock)
    async with database.write() as tx:
        await tx.conn.execute("DELETE FROM projects WHERE slug != 'global'")
    yield database
    await database.close()


def settings_for(root: Path) -> Settings:
    root.mkdir(parents=True, exist_ok=True)
    return Settings(data_dir=root)


LAND = {
    "mode": "land",
    "base": "main",
    "merge_style": "squash",
    "forge_checks": ["ci"],
    "checks": [{"name": "tests", "command": "make test", "timeout_s": 60}],
    "resources": {"cpus": 1, "memory_mb": 1024, "disk_mb": 1024},
}


async def seed(db: Database, store: MemorySecretStore) -> dict[str, str]:
    await insert_agent(db, "agent-a")
    await store.put("acct", {"api_key": KEY_SENTINEL})
    async with db.write() as tx:
        account = await accounts.create_account(
            tx,
            "acct",
            AccountCreate(name="acct", provider="anthropic", secret_ref="sops:acct"),
            "sops:acct",
            "admin:test",
            store,
        )
        workers = PoolUpsert(
            image="img:1",
            max_replicas=3,
            desired_replicas=2,
            env={"API_TOKEN": ENV_SENTINEL},
        )
        await fleet.create_pool(tx, "workers", workers, "admin:test")
        await tx.conn.execute(
            "INSERT INTO settings (scope, key, value, updated_at, updated_by)"
            " VALUES ('demo', 'delivery.merge_queue', ?, '2026-12-29T12:00:00Z', 'x')",
            (json.dumps(LAND),),
        )
        await tasks.create_task(
            tx, TaskCreate(project="demo", title="first"), "admin:test"
        )
        claimed = await tasks.claim(tx, "agent-a", [])
        queued = await tasks.create_task(
            tx, TaskCreate(project="demo", title="second"), "admin:test"
        )
    assert claimed is not None
    return {"account": account.id, "claimed": claimed.id, "queued": queued.id}


async def export_zip(db, tmp_path, store, **kw) -> Path:
    result = await build_export(
        db, settings_for(tmp_path / "src"), store, actor="admin:test",
        secrets_mode="passphrase", passphrase=PASS, **kw,
    )  # fmt: skip
    return result.path


async def test_round_trip(db: Database, target: Database, tmp_path: Path) -> None:
    src_store = MemorySecretStore()
    ids = await seed(db, src_store)
    path = await export_zip(db, tmp_path, src_store)
    with zipfile.ZipFile(path) as zf:
        assert "manifest.json" in zf.namelist()
        for name in zf.namelist():
            assert KEY_SENTINEL.encode() not in zf.read(name)
            assert ENV_SENTINEL.encode() not in zf.read(name)
        doc = json.loads(zf.read("manifest.json"))
    assert doc["format_version"] == 1

    dst_store = MemorySecretStore()
    report = await run_import(
        target, settings_for(tmp_path / "dst"), dst_store, upload=path,
        passphrase=PASS, dry_run=False, actor="admin:test",
    )  # fmt: skip
    assert report["requeued_tasks"] == [ids["claimed"]]
    assert {a["kind"] for a in report["activate"]} == {"pool"}
    assert dst_store.get("acct") == {"api_key": KEY_SENTINEL}
    async with target.read() as conn:
        async with conn.execute(
            "SELECT id, state, assignee_agent_id FROM tasks"
        ) as cur:
            rows = {
                r["id"]: (r["state"], r["assignee_agent_id"])
                for r in await cur.fetchall()
            }
        async with conn.execute(
            "SELECT desired_replicas FROM pools WHERE name='workers'"
        ) as cur:
            assert (await cur.fetchone())[0] == 0
        async with conn.execute(
            "SELECT value FROM settings WHERE key = 'delivery.merge_queue'"
        ) as cur:
            assert json.loads((await cur.fetchone())[0]) == {**LAND, "mode": "shadow"}
        async with conn.execute("SELECT config FROM pools WHERE name='workers'") as cur:
            assert ENV_SENTINEL in (await cur.fetchone())[0]
        async with conn.execute(
            "SELECT count(*) FROM events WHERE kind='task.import_requeued'"
        ) as cur:
            assert (await cur.fetchone())[0] == 1
    assert rows[ids["claimed"]] == ("ready", None)
    assert rows[ids["queued"]][0] == "ready"


async def chunks(data: bytes):
    yield data


async def test_bytes_round_trip(db: Database, target: Database, tmp_path: Path) -> None:
    from argus_api.artifacts import service as artifacts
    from argus_api.artifacts.store import LocalArtifactStore

    src = settings_for(tmp_path / "src")
    store = MemorySecretStore()
    ids = await seed(db, store)
    artifact = await artifacts.upload(
        db, LocalArtifactStore(src.artifacts_dir, 1 << 20), agent_id="agent-a",
        task_id=ids["claimed"], attempt=1, name="report.txt",
        media_type="text/plain", chunks=chunks(b"hello bytes"),
    )  # fmt: skip
    # Without `bytes` the rows travel and the files stay behind, with a warning.
    plain = await build_export(db, src, store, actor="admin:test", secrets_mode="none")
    assert any("not in this export" in w for w in plain.warnings)
    full = await build_export(
        db, src, store, actor="admin:test", secrets_mode="none", include_bytes=True
    )
    dst = settings_for(tmp_path / "dst")
    await run_import(
        target, dst, MemorySecretStore(), upload=full.path, passphrase=None,
        dry_run=False, actor="admin:test",
    )  # fmt: skip
    async with target.read() as conn:
        restored = await artifacts.get_artifact(conn, artifact.id)
    check = await artifacts.verify(
        LocalArtifactStore(dst.artifacts_dir, 1 << 20), restored
    )
    assert check.ok
