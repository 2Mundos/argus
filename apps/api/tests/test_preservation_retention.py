"""Retention of workspace preservations (task-workspace-recovery.spec.md 3.10)."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from argus_api.db import Database, ts
from argus_api.fleet import preservation_retention as retention
from argus_api.fleet import service as fleet
from argus_api.fleet.task_workspace_recovery import (
    list_preservations,
    preserve_task_workspace,
)
from argus_api.fleet.workspace_archive import Git
from argus_api.settings import service as settings_service
from argus_core.fleet import PoolUpsert, WorkerOptions
from test_task_workspace_recovery import (
    INSTANCE,
    OTHER_TASK,
    REPO,
    TASK_ID,
    _provenance,
    _wip_workspace,
)

Fleet = tuple[Database, Path, Path, Path]
POOL = "w"


@pytest.fixture
async def fleet_db(db: Database) -> AsyncGenerator[Fleet]:
    short = Path("/tmp") / f"pr{uuid.uuid4().hex[:8]}"
    short.mkdir(mode=0o700)
    instances = short / "i"
    recovery = short / "r"
    recovery.mkdir(mode=0o700)
    group = instances / INSTANCE
    group.mkdir(parents=True)
    async with db.write() as tx:
        await fleet.upsert_pool(
            tx,
            POOL,
            PoolUpsert(
                runtime="worker",
                image="h:1",
                max_replicas=1,
                worker=WorkerOptions(
                    workspaces_root=str(instances),
                    agent_image="a:1",
                    workspace_recovery_dir=str(recovery),
                ),
            ),
            "admin:test",
        )
        await tx.conn.execute(
            "UPDATE projects SET repository_url = ? WHERE slug = 'demo'", (REPO,)
        )
        now = tx.now.isoformat()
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


def _make(group: Path, recovery: Path, count: int) -> list[str]:
    """`count` verified preservations with ordered ids, oldest first."""
    _wip_workspace(group)
    ids = []
    for i in range(count):
        archive = preserve_task_workspace(
            group, TASK_ID, recovery, _provenance(attempt=i + 1), Git()
        )
        new = archive.with_name(f"2026120{i + 1}000000-{i:012x}")
        archive.rename(new)
        ids.append(new.name)
    return ids


async def _removed(db: Database) -> list[dict]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT subject_id, data FROM events"
            " WHERE kind = 'task.workspace_preservations_removed' ORDER BY id"
        ) as cur,
    ):
        return [{**dict(r), "data": json.loads(r["data"])} async for r in cur]


async def _set(db: Database, key: str, value: int) -> None:
    async with db.write() as tx:
        await settings_service.put_setting(
            tx, Path(), settings_service.GLOBAL, key, value, "admin:test"
        )


async def _terminal(db: Database, state: str, updated_at: str) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = ?, updated_at = ? WHERE id = ?",
            (state, updated_at, TASK_ID),
        )


async def test_cap_after_preserve_keeps_newest_verified_only(fleet_db: Fleet) -> None:
    db, group, recovery, _ = fleet_db
    ids = _make(group, recovery, 5)
    leftover = recovery / TASK_ID / "20260101000000-ffffffffffff"
    leftover.mkdir()

    removed = await retention.prune_task(db, TASK_ID, str(recovery))

    assert sorted(removed) == sorted(ids[:2])
    kept = [r["preservation_id"] for r in list_preservations(recovery, TASK_ID)]
    assert kept == ids[:1:-1]  # newest first, three of them
    assert leftover.is_dir()  # unverified: not counted, not deleted
    [event] = await _removed(db)
    assert event["subject_id"] == TASK_ID
    assert event["data"] == {"preservation_ids": removed, "reason": "count"}


async def test_lowered_setting_is_enforced_by_the_loop(fleet_db: Fleet) -> None:
    db, group, recovery, _ = fleet_db
    ids = _make(group, recovery, 3)
    assert await retention.sweep(db) == 0
    await _set(db, retention.MAX_KEY, 1)

    assert await retention.sweep(db) == 2
    assert [r["preservation_id"] for r in list_preservations(recovery, TASK_ID)] == [
        ids[2]
    ]


async def test_ttl_after_terminal_age_deletes_the_whole_task_tree(
    fleet_db: Fleet,
) -> None:
    db, group, recovery, _ = fleet_db
    ids = _make(group, recovery, 2)
    leftover = recovery / TASK_ID / "20260101000000-ffffffffffff"
    leftover.mkdir()
    (leftover / "x").write_text("partial")
    now = await _now(db)

    await _terminal(db, "failed", ts(now - timedelta(days=3)))  # under 7 days: kept
    assert await retention.sweep(db) == 0
    assert (recovery / TASK_ID).is_dir()

    await _set(db, retention.DAYS_KEY, 1)
    assert await retention.sweep(db) == 3
    assert not (recovery / TASK_ID).exists()
    [event] = await _removed(db)
    assert event["data"]["reason"] == "ttl"
    assert set(event["data"]["preservation_ids"]) == {*ids, leftover.name}


async def _now(db: Database) -> datetime:
    async with db.snapshot() as snap:
        return snap.now


async def test_non_terminal_task_is_not_ttl_deleted(fleet_db: Fleet) -> None:
    db, group, recovery, _ = fleet_db
    _make(group, recovery, 2)
    await _terminal(db, "blocked", "2000-01-01T00:00:00.000000Z")

    assert await retention.sweep(db) == 0
    assert len(list_preservations(recovery, TASK_ID)) == 2


async def test_path_refusals(fleet_db: Fleet, tmp_path: Path) -> None:
    db, group, recovery, _ = fleet_db
    _make(group, recovery, 5)
    # Not a task of this install, a non-uuid directory and a symlinked task directory.
    stranger = recovery / OTHER_TASK
    stranger.mkdir()
    (stranger / "20260101000000-aaaaaaaaaaaa").mkdir()
    (recovery / "not-a-task").mkdir()
    outside = tmp_path / "outside"
    (outside / "20260101000000-bbbbbbbbbbbb").mkdir(parents=True)
    link = recovery / "11111111-1111-4111-8111-111111111111"
    link.symlink_to(outside)

    assert await retention.prune_task(db, TASK_ID, "relative/dir") == []
    await retention.sweep(db)

    assert (stranger / "20260101000000-aaaaaaaaaaaa").is_dir()
    assert (recovery / "not-a-task").is_dir()
    assert (outside / "20260101000000-bbbbbbbbbbbb").is_dir()
    assert len(list_preservations(recovery, TASK_ID)) == 3
    # Source instance workspaces are never read or written by retention.
    assert (group / "task-workspaces" / TASK_ID / "tracked.txt").is_file()


async def test_checkpoint_dir_is_never_a_target(fleet_db: Fleet) -> None:
    db, _group, recovery, _ = fleet_db
    async with db.write() as tx:
        async with tx.conn.execute(
            "SELECT config FROM pools WHERE name = ?", (POOL,)
        ) as c:
            config = json.loads((await c.fetchone())["config"])
        config["worker"]["checkpoint_dir"] = str(recovery)
        await tx.conn.execute(
            "UPDATE pools SET config = ? WHERE name = ?", (json.dumps(config), POOL)
        )
    assert await retention._recovery_roots(db) == []

    checkpoints = recovery.parent / "ck"
    checkpoints.mkdir()
    (checkpoints / TASK_ID).mkdir()
    (checkpoints / TASK_ID / "20260101000000-cccccccccccc").mkdir()
    async with db.write() as tx:
        config["worker"]["checkpoint_dir"] = str(checkpoints)
        await tx.conn.execute(
            "UPDATE pools SET config = ? WHERE name = ?", (json.dumps(config), POOL)
        )
    assert await retention._recovery_roots(db) == [os.path.abspath(recovery)]
    await _terminal(db, "failed", "2000-01-01T00:00:00.000000Z")
    await retention.sweep(db)
    assert (checkpoints / TASK_ID / "20260101000000-cccccccccccc").is_dir()
