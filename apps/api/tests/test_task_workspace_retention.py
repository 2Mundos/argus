# ruff: noqa: F811
"""TTL of a finished task's live workspace (task-workspace.spec.md 3.8)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from argus_api.db import Database, ts
from argus_api.fleet import service as _fleet  # noqa: F401 - import order (cycle)
from argus_api.fleet import task_workspace_recovery as twr
from argus_api.fleet import task_workspace_retention as retention
from argus_api.fleet.workspace_archive import ArchiveError
from argus_api.settings import service as settings_service
from argus_api.tasks import workspace_recovery as wr
from test_task_workspace_recovery import (
    BRANCH,
    REPO,
    TASK_ID,
    _wip_workspace,
    git,
)
from test_termination_preserve import fleet_db  # noqa: F401 - fixture

Fleet = tuple[Database, Path, Path, Path]


async def _ago(db: Database, days: float) -> str:
    async with db.snapshot() as snap:  # the database clock is a fake one
        return ts(snap.now - timedelta(days=days))


async def _task(db: Database, state: str, days: float = 30) -> None:
    updated_at = await _ago(db, days)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = ?, updated_at = ? WHERE id = ?",
            (state, updated_at, TASK_ID),
        )


def _clean_workspace(group: Path) -> Path:
    ws = group / twr.task_workspace_rel(TASK_ID)
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", BRANCH)
    git(ws, "remote", "add", "origin", REPO)
    return ws


def _digest(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        h.update(str(p.relative_to(root)).encode())
        if p.is_file() and not p.is_symlink():
            h.update(p.read_bytes())
    return h.hexdigest()


async def _events(db: Database, kind: str) -> list[dict]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT actor, subject_id, data FROM events WHERE kind = ? ORDER BY id",
            (kind,),
        ) as cur,
    ):
        return [{**dict(r), "data": json.loads(r["data"])} async for r in cur]


async def test_setting_default_and_bounds(db: Database) -> None:
    async with db.read() as conn:
        assert await settings_service.global_value(conn, retention.DAYS_KEY) == 7


async def test_expired_clean_workspace_is_deleted(fleet_db: Fleet) -> None:
    db, group, recovery, _ = fleet_db
    ws = _clean_workspace(group)
    await _task(db, "succeeded")
    assert await retention.sweep(db) == {"clean": 1}
    assert not ws.exists()
    assert group.is_dir() and recovery.is_dir()
    [event] = await _events(db, retention.EXPIRED)
    assert event["actor"] == "system:task-workspace-retention"
    assert event["subject_id"] == TASK_ID
    assert event["data"]["reason"] == "clean"


async def test_expired_unpublished_is_preserved_then_deleted(fleet_db: Fleet) -> None:
    db, group, recovery, _ = fleet_db
    ws = _wip_workspace(group)
    await _task(db, "failed")
    assert await retention.sweep(db) == {"preserved": 1}
    assert not ws.exists()
    [entry] = twr.list_preservations(recovery, TASK_ID)
    assert entry["verified"] and entry["has_wip"]
    [event] = await _events(db, retention.EXPIRED)
    assert event["data"]["reason"] == "preserved"
    assert event["data"]["preservation_id"] == entry["preservation_id"]


async def test_failed_preserve_leaves_workspace_intact(
    fleet_db: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, group, recovery, _ = fleet_db
    ws = _wip_workspace(group)
    before = _digest(ws)

    def boom(*a: object, **k: object) -> None:
        raise ArchiveError("archive_too_large")

    monkeypatch.setattr(wr, "preserve_task_workspace", boom)
    await _task(db, "cancelled")
    assert await retention.sweep(db) == {"unpublished_no_preserve": 1}
    assert _digest(ws) == before
    assert twr.list_preservations(recovery, TASK_ID) == []
    [event] = await _events(db, retention.DEFERRED)
    assert event["data"]["reason"] == "unpublished_no_preserve"
    assert await _events(db, retention.EXPIRED) == []
    await retention.sweep(db)  # the same deferral is not reported again
    assert len(await _events(db, retention.DEFERRED)) == 1


async def test_no_recovery_dir_leaves_workspace_intact(fleet_db: Fleet) -> None:
    db, group, _, _ = fleet_db
    ws = _wip_workspace(group)
    before = _digest(ws)
    async with db.write() as tx:
        async with tx.conn.execute("SELECT config FROM pools WHERE name = 'nc'") as cur:
            config = json.loads((await cur.fetchone())["config"])
        del config["nanoclaw"]["workspace_recovery_dir"]
        await tx.conn.execute(
            "UPDATE pools SET config = ? WHERE name = 'nc'", (json.dumps(config),)
        )
    await _task(db, "succeeded")
    assert await retention.sweep(db) == {"unpublished_no_preserve": 1}
    assert _digest(ws) == before
    [event] = await _events(db, retention.DEFERRED)
    assert event["data"]["reason"] == "unpublished_no_preserve"


async def test_recent_terminal_task_is_kept(fleet_db: Fleet) -> None:
    db, group, _, _ = fleet_db
    ws = _clean_workspace(group)
    await _task(db, "succeeded", 2)
    assert await retention.sweep(db) == {}
    assert ws.is_dir()


@pytest.mark.parametrize("state", ["pending", "ready", "blocked"])
async def test_non_terminal_task_is_kept_even_when_old(
    fleet_db: Fleet, state: str
) -> None:
    db, group, _, _ = fleet_db
    ws = _clean_workspace(group)
    await _task(db, state)
    assert await retention.sweep(db) == {}
    assert ws.is_dir()


async def test_task_that_left_terminal_is_kept(fleet_db: Fleet) -> None:
    db, group, _, _ = fleet_db
    ws = _clean_workspace(group)
    await _task(db, "failed")
    await _task(db, "pending", 0)  # retried
    assert await retention.sweep(db) == {}
    assert ws.is_dir()


async def test_unknown_task_directory_is_kept(fleet_db: Fleet) -> None:
    db, group, _, _ = fleet_db
    other = group / twr.task_workspace_rel("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    other.mkdir(parents=True)
    assert await retention.sweep(db) == {}
    assert other.is_dir()


async def test_unreadable_workspace_is_kept(fleet_db: Fleet) -> None:
    db, group, _, _ = fleet_db
    ws = group / twr.task_workspace_rel(TASK_ID)
    (ws / ".git").mkdir(parents=True)  # not a repository
    (ws / "file.txt").write_text("work\n")
    await _task(db, "succeeded")
    assert await retention.sweep(db) == {"unreadable": 1}
    assert (ws / "file.txt").read_text() == "work\n"
    [event] = await _events(db, retention.DEFERRED)
    assert event["data"]["reason"] == "unreadable"


async def test_no_git_directory_is_kept(fleet_db: Fleet) -> None:
    db, group, _, _ = fleet_db
    ws = group / twr.task_workspace_rel(TASK_ID)
    ws.mkdir(parents=True)
    await _task(db, "succeeded")
    assert await retention.sweep(db) == {"unreadable": 1}
    assert ws.is_dir()


async def test_symlinked_workspace_and_siblings_are_untouched(fleet_db: Fleet) -> None:
    db, group, recovery, instances = fleet_db
    await _task(db, "succeeded")
    outside = group.parent.parent / "outside"
    (outside / ".git").mkdir(parents=True)
    root = group / twr.TASK_WORKSPACES
    root.mkdir(parents=True)
    os.symlink(outside, root / TASK_ID)
    sibling = _clean_workspace_for(group, "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    checkpoints = instances.parent / "checkpoints" / TASK_ID
    checkpoints.mkdir(parents=True)
    (checkpoints / "keep").write_text("x")
    marker = recovery / TASK_ID
    marker.mkdir()
    (marker / "keep").write_text("x")
    assert await retention.sweep(db) == {}
    assert outside.is_dir() and (root / TASK_ID).is_symlink()
    assert sibling.is_dir()
    assert (checkpoints / "keep").exists() and (marker / "keep").exists()


def _clean_workspace_for(group: Path, task_id: str) -> Path:
    ws = group / twr.task_workspace_rel(task_id)
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", "argus/task-" + task_id[:8])
    return ws


async def test_deletes_only_the_expired_workspace(fleet_db: Fleet) -> None:
    db, group, _, _ = fleet_db
    ws = _clean_workspace(group)
    sibling = _clean_workspace_for(group, "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    await _task(db, "succeeded")
    await retention.sweep(db)
    assert not ws.exists() and sibling.is_dir()


async def test_count_cap_does_not_evict(
    fleet_db: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, group, _, _ = fleet_db
    monkeypatch.setenv("ARGUS_TASK_WORKSPACE_MAX", "1")
    ws = _clean_workspace(group)
    others = [
        _clean_workspace_for(group, f"aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeee{i:02d}")
        for i in range(3)
    ]
    await _task(db, "ready")
    assert await retention.sweep(db) == {}
    assert ws.is_dir() and all(o.is_dir() for o in others)


async def test_loop_does_not_delete_preservations(fleet_db: Fleet) -> None:
    db, group, recovery, _ = fleet_db
    _wip_workspace(group)
    await _task(db, "succeeded")
    await retention.sweep(db)
    assert len(twr.list_preservations(recovery, TASK_ID)) == 1
    assert await _events(db, "task.workspace_preservations_removed") == []
