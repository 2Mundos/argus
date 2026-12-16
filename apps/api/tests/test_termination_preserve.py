"""Automatic preserve of a terminated instance's unpublished workspace
(task-workspace-recovery.spec.md 3.8)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from argus_api.db import Database
from argus_api.fleet.task_workspace_recovery import (
    list_preservations,
    read_manifest,
)
from argus_api.fleet.termination_preserve import preserve_terminated
from test_task_workspace_recovery import (
    BRANCH,
    INSTANCE,
    REPO,
    TASK_ID,
    _wip_workspace,
    git,
)

POOL = "nc"


@pytest.fixture
async def fleet_db(db: Database) -> AsyncGenerator[tuple[Database, Path, Path, Path]]:
    # Pool option paths are length-capped; keep the on-disk root short.
    short = Path("/tmp") / f"tp{uuid.uuid4().hex[:8]}"
    short.mkdir(mode=0o700)
    instances = short / "i"
    recovery = short / "r"
    recovery.mkdir(mode=0o700)
    group = instances / INSTANCE / "groups" / f"argus-{POOL}-{INSTANCE[:8]}"
    group.mkdir(parents=True)
    async with db.write() as tx:
        now = tx.now.isoformat()
        config = json.dumps(
            {
                "nanoclaw": {
                    "install_dir": "/opt/nc",
                    "instances_root": str(instances),
                    "agent_image": "a:1",
                    "workspace_recovery_dir": str(recovery),
                }
            }
        )
        await tx.conn.execute(
            "INSERT INTO pools (name, target, runtime, image, capabilities,"
            " agents_per_instance, desired_replicas, max_replicas, config,"
            " created_at, updated_at)"
            " VALUES (?, 'docker', 'nanoclaw', 'h:1', '[]', 1, 0, 1, ?, ?, ?)",
            (POOL, config, now, now),
        )
        await tx.conn.execute(
            "UPDATE projects SET repository_url = ? WHERE slug = 'demo'", (REPO,)
        )
        await tx.conn.execute(
            "INSERT INTO instances (id, pool, provider_ref, state, created_at,"
            " terminated_at) VALUES (?, ?, 'ref', 'terminated', ?, ?)",
            (INSTANCE, POOL, now, now),
        )
        await tx.conn.execute(
            "INSERT INTO agents (id, name, role, instance_id, capabilities, state,"
            " last_heartbeat_at, created_at) VALUES ('ag', 'ag', 'worker', ?, '[]',"
            " 'active', ?, ?)",
            (INSTANCE, now, now),
        )
        await tx.conn.execute(
            "INSERT INTO tasks (id, kind, title, spec, acceptance, input,"
            " required_capabilities, priority, state, requires_approval, review,"
            " lease_ttl_s, max_attempts, created_by, created_at, updated_at, project)"
            " VALUES (?, 'generic', 't', '', '[]', '{}', '[]', 0, 'pending', 0,"
            " 'none', 60, 3, 'test', ?, ?, 'demo')",
            (TASK_ID, now, now),
        )
        await tx.conn.execute(
            "INSERT INTO task_attempts (task_id, attempt, agent_id, claimed_at,"
            " definition) VALUES (?, 1, 'ag', ?, '{}')",
            (TASK_ID, now),
        )
    yield db, group, recovery, instances
    shutil.rmtree(short, ignore_errors=True)


async def _events(db: Database) -> list[dict]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT actor, subject_id, data FROM events"
            " WHERE kind = 'task.workspace_preserved'"
        ) as cur,
    ):
        return [dict(r) async for r in cur]


async def test_unpublished_work_is_preserved_once_with_matching_hashes(
    fleet_db: tuple[Database, Path, Path, Path],
) -> None:
    db, group, recovery, _ = fleet_db
    ws = _wip_workspace(group)
    before = git(ws, "status", "--porcelain")

    [pid] = await preserve_terminated(db, INSTANCE)
    assert await preserve_terminated(db, INSTANCE) == []  # second termination

    [entry] = list_preservations(recovery, TASK_ID)
    assert entry["preservation_id"] == pid and entry["has_wip"] is True
    assert git(ws, "status", "--porcelain") == before  # source untouched

    archive = recovery / TASK_ID / pid
    manifest = read_manifest(archive)
    stored = {a["name"]: a for repo in manifest["repos"] for a in repo["artifacts"]}
    assert stored
    for name, a in stored.items():
        data = (archive / name).read_bytes()
        assert a["bytes"] == len(data)
        assert a["sha256"] == hashlib.sha256(data).hexdigest()

    [event] = await _events(db)
    assert event["subject_id"] == TASK_ID
    assert event["actor"] == "system:instance-terminated"
    data = json.loads(event["data"])
    assert data["source_instance_id"] == INSTANCE
    assert data["trigger"] == "instance_terminated"
    assert {Path(a["path"]).name: a["sha256"] for a in data["artifacts"]} == {
        n: a["sha256"] for n, a in stored.items()
    }
    assert all(Path(a["path"]).parent == archive for a in data["artifacts"])


async def test_no_unpublished_work_preserves_nothing(
    fleet_db: tuple[Database, Path, Path, Path],
) -> None:
    db, group, recovery, _ = fleet_db
    ws = group / "task-workspaces" / TASK_ID
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", BRANCH)
    git(ws, "remote", "add", "origin", REPO)
    (ws / "f.txt").write_text("x\n")
    git(ws, "add", "f.txt")
    git(ws, "commit", "-q", "-m", "c")
    git(ws, "update-ref", f"refs/remotes/origin/{BRANCH}", "HEAD")

    assert await preserve_terminated(db, INSTANCE) == []
    assert list_preservations(recovery, TASK_ID) == []
    assert await _events(db) == []


async def test_missing_workspace_is_skipped(
    fleet_db: tuple[Database, Path, Path, Path],
) -> None:
    db, _group, recovery, _ = fleet_db
    assert await preserve_terminated(db, INSTANCE) == []
    assert list_preservations(recovery, TASK_ID) == []


async def test_retried_attempt_resolves_the_terminated_instances_row(
    fleet_db: tuple[Database, Path, Path, Path],
) -> None:
    db, group, recovery, _ = fleet_db
    _wip_workspace(group)
    async with db.write() as tx:
        now = tx.now.isoformat()
        await tx.conn.execute(
            "INSERT INTO pools (name, target, runtime, image, capabilities,"
            " max_replicas, config, created_at, updated_at)"
            " VALUES ('plain_nc', 'docker', 'plain', 'h:1', '[]', 1, '{}', ?, ?)",
            (now, now),
        )
        await tx.conn.execute(
            "INSERT INTO instances (id, pool, provider_ref, state, created_at)"
            " VALUES ('aaaaaaaa-1111-4111-8111-111111111111', 'plain_nc', 'r2',"
            " 'running', ?)",
            (now,),
        )
        await tx.conn.execute(
            "INSERT INTO agents (id, name, role, instance_id, capabilities, state,"
            " last_heartbeat_at, created_at) VALUES ('ag0', 'ag0', 'worker',"
            " 'aaaaaaaa-1111-4111-8111-111111111111', '[]', 'active', ?, ?)",
            (now, now),
        )
        # Pre-retry attempt 1 on another instance (older row), retry restarts at 1.
        await tx.conn.execute(
            "UPDATE task_attempts SET id = id + 100 WHERE task_id = ?", (TASK_ID,)
        )
        await tx.conn.execute(
            "INSERT INTO task_attempts (id, task_id, attempt, agent_id, claimed_at,"
            " definition) VALUES (1, ?, 1, 'ag0', ?, '{}')",
            (TASK_ID, now),
        )

    [pid] = await preserve_terminated(db, INSTANCE)
    [entry] = list_preservations(recovery, TASK_ID)
    assert entry["preservation_id"] == pid


async def test_termination_preserver_shutdown_cancels_and_drains(
    fleet_db: tuple[Database, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet import termination_preserve as tp

    db, *_ = fleet_db
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_preserve(_db: Database, _instance_id: str) -> list[str]:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return []

    monkeypatch.setattr(tp, "preserve_terminated", slow_preserve)
    preserver = tp.TerminationPreserver(db, lambda _iid: None)
    preserver.notify_terminated(INSTANCE)
    await entered.wait()
    await preserver.shutdown()
    assert cancelled.is_set()
    assert not preserver._tasks
