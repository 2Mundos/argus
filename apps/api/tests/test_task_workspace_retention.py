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
from argus_api.errors import ForbiddenError
from argus_api.fleet import service as _fleet  # noqa: F401 - import order (cycle)
from argus_api.fleet import task_workspace_recovery as twr
from argus_api.fleet import task_workspace_retention as retention
from argus_api.fleet.workspace_archive import ArchiveError
from argus_api.settings import service as settings_service
from argus_api.tasks import workspace_recovery as wr
from argus_core.fleet import (
    WorkspaceCacheReport,
    WorkspaceCacheResult,
    WorkspaceRetentionQuery,
    WorkspaceRetentionReport,
    WorkspaceRetentionResult,
)
from pydantic import ValidationError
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


async def _retain(db: Database, days: int) -> None:
    async with db.write() as tx:
        await settings_service.put_setting(
            tx, Path(), settings_service.GLOBAL, retention.DAYS_KEY, days, "admin:t"
        )


async def test_zero_days_turns_the_nanoclaw_sweep_off(fleet_db: Fleet) -> None:
    db, group, _, _ = fleet_db
    ws = _clean_workspace(group)
    await _task(db, "succeeded", days=400)
    await _retain(db, 0)
    assert await retention.sweep(db) == {}
    assert ws.is_dir()
    assert await _events(db, retention.EXPIRED) == []


# -- native workers: the worker removes, Argus judges --------------------------------

OTHER_TASK = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


async def _native(db: Database) -> None:
    """Agent `nw-old` (worker `worker-n1`) leased TASK_ID, then the worker restarted as
    `nw-new` with the same name; `nw-other` is another worker; `orch` is not one."""
    async with db.write() as tx:
        now = tx.now.isoformat()
        for agent_id, name, role in (
            ("nw-old", "worker-n1", "worker"),
            ("nw-new", "worker-n1", "worker"),
            ("nw-other", "worker-n2", "worker"),
            ("orch", "orch", "orchestrator"),
        ):
            await tx.conn.execute(
                "INSERT INTO agents (id, name, role, capabilities, state,"
                " last_heartbeat_at, created_at) VALUES (?, ?, ?, '[]', 'active', ?, ?)",
                (agent_id, name, role, now, now),
            )
        await tx.conn.execute(
            "INSERT INTO task_lease_grants (task_id, agent_id, attempt, leased_at)"
            " VALUES (?, 'nw-old', 1, ?)",
            (TASK_ID, now),
        )


async def _judge(db: Database, agent_id: str = "nw-new", *ids: str) -> list[tuple]:
    out = await retention.native_verdicts(db, agent_id, list(ids or [TASK_ID]))
    return [(v.task_id, v.verdict, v.reason, v.repository_url) for v in out.items]


async def test_native_expired_after_retain_days_on_the_database_clock(
    fleet_db: Fleet,
) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _task(db, "succeeded", days=7.01)
    assert await _judge(db) == [(TASK_ID, "expired", "expired", REPO)]
    await _task(db, "failed", days=6.99)
    assert await _judge(db) == [(TASK_ID, "keep", "not_expired", None)]


@pytest.mark.parametrize("state", ["succeeded", "failed", "cancelled"])
async def test_native_every_terminal_state_expires(fleet_db: Fleet, state: str) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _task(db, state)
    [(_, verdict, _, _)] = await _judge(db)
    assert verdict == "expired"


async def test_native_unknown_and_foreign_tasks_are_never_expired(
    fleet_db: Fleet,
) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _task(db, "succeeded")
    unknown = ("unknown", "unknown_task", None)
    # Never leased by this worker name, or no such task here at all.
    assert await _judge(db, "nw-other") == [(TASK_ID, *unknown)]
    assert await _judge(db, "nw-new", OTHER_TASK) == [(OTHER_TASK, *unknown)]


async def test_native_keeps_open_claimed_and_checkpointing_tasks(
    fleet_db: Fleet,
) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _task(db, "ready")
    assert (await _judge(db))[0][2] == "not_terminal"
    async with db.write() as tx:  # a retry holds the lease right now
        await tx.conn.execute(
            "UPDATE tasks SET state = 'claimed', assignee_agent_id = 'nw-new',"
            " lease_expires_at = ? WHERE id = ?",
            (tx.now.isoformat(), TASK_ID),
        )
    assert (await _judge(db))[0][2] == "not_terminal"
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = 'ready', assignee_agent_id = NULL,"
            " lease_expires_at = NULL WHERE id = ?",
            (TASK_ID,),
        )

    await _task(db, "succeeded")
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE task_attempts SET checkpoint_state = 'running' WHERE task_id = ?",
            (TASK_ID,),
        )
    assert (await _judge(db))[0][2] == "checkpoint_running"
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE task_attempts SET checkpoint_state = 'saved' WHERE task_id = ?",
            (TASK_ID,),
        )
    assert (await _judge(db))[0][1] == "expired"


async def test_native_zero_days_keeps_everything(fleet_db: Fleet) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _task(db, "succeeded", days=400)
    await _retain(db, 0)
    out = await retention.native_verdicts(db, "nw-new", [TASK_ID])
    assert out.retain_days == 0
    assert [(v.verdict, v.reason) for v in out.items] == [("keep", "disabled")]


async def test_native_only_workers_may_ask_or_report(fleet_db: Fleet) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    with pytest.raises(ForbiddenError):
        await retention.native_verdicts(db, "orch", [TASK_ID])
    with pytest.raises(ForbiddenError):
        await retention.native_report(db, "gone", WorkspaceRetentionReport(items=[]))


def test_native_query_takes_only_task_ids() -> None:
    with pytest.raises(ValidationError):
        WorkspaceRetentionQuery(task_ids=["../../etc"])
    with pytest.raises(ValidationError):
        WorkspaceRetentionQuery(task_ids=[OTHER_TASK] * 201)
    assert WorkspaceRetentionQuery(task_ids=[TASK_ID, TASK_ID]).task_ids == [TASK_ID]


async def test_native_report_records_once_and_only_in_scope(fleet_db: Fleet) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    kept = WorkspaceRetentionReport(
        items=[
            WorkspaceRetentionResult(task_id=TASK_ID, outcome="unpublished"),
            WorkspaceRetentionResult(task_id=OTHER_TASK, outcome="clean"),
        ]
    )
    assert await retention.native_report(db, "nw-new", kept) == 1
    assert await retention.native_report(db, "nw-new", kept) == 1
    [deferred] = await _events(db, retention.DEFERRED)
    assert deferred["actor"] == "system:task-workspace-retention"
    assert deferred["data"] == {"source_worker": "worker-n1", "reason": "unpublished"}
    assert await retention.native_report(db, "nw-other", kept) == 0

    removed = WorkspaceRetentionReport(
        items=[WorkspaceRetentionResult(task_id=TASK_ID, outcome="clean")]
    )
    await retention.native_report(db, "nw-new", removed)
    await retention.native_report(db, "nw-new", removed)
    [expired] = await _events(db, retention.EXPIRED)
    assert expired["subject_id"] == TASK_ID
    assert expired["data"] == {"source_worker": "worker-n1", "reason": "clean"}


# -- native workers: dependency and tool caches (spec 3.8.1) ------------------------


async def _attempt(db: Database, agent_id: str, checkpoint: str | None) -> None:
    """The newest attempt of TASK_ID was run by `agent_id` and ended its checkpoint
    step in `checkpoint`."""
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE task_attempts SET agent_id = ?, checkpoint_state = ?"
            " WHERE task_id = ?",
            (agent_id, checkpoint, TASK_ID),
        )


async def _caches(db: Database, agent_id: str = "nw-new") -> tuple[bool, str | None]:
    [v] = (await retention.native_verdicts(db, agent_id, [TASK_ID])).items
    return v.caches_reclaimable, v.repository_url


@pytest.mark.parametrize("checkpoint", ["saved", "nothing_to_save"])
async def test_native_caches_follow_the_finished_checkpoint_not_the_ttl(
    fleet_db: Fleet, checkpoint: str
) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _attempt(db, "nw-old", checkpoint)  # an earlier incarnation, same name
    await _task(db, "succeeded", days=0.01)
    assert await _judge(db) == [(TASK_ID, "keep", "not_expired", REPO)]
    assert await _caches(db) == (True, REPO)
    await _retain(db, 0)  # the TTL off does not turn the reclaim off
    assert await _caches(db) == (True, REPO)


async def _capabilities(db: Database, caps: list[str]) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET required_capabilities = ? WHERE id = ?",
            (json.dumps(caps), TASK_ID),
        )


@pytest.mark.parametrize("checkpoint", [None, "running", "failed"])
async def test_native_caches_stay_until_preservation_completed(
    fleet_db: Fleet, checkpoint: str | None
) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _capabilities(db, ["repository:write"])
    await _attempt(db, "nw-old", checkpoint)
    await _task(db, "failed", days=0.01)
    assert await _caches(db) == (False, None)


async def test_native_caches_reclaimable_for_read_only_tasks_without_checkpoint(
    fleet_db: Fleet,
) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _capabilities(db, [])
    await _attempt(db, "nw-old", None)
    await _task(db, "succeeded", days=0.01)
    assert await _caches(db) == (True, REPO)
    await _task(db, "ready", days=0.01)
    assert await _caches(db) == (False, None)
    await _task(db, "succeeded", days=0.01)
    await _attempt(db, "nw-other", None)
    assert await _caches(db) == (False, None)


async def test_native_same_node_reclaims_and_expires_across_rotated_worker_names(
    fleet_db: Fleet,
) -> None:
    """Host-supervised workers rotate random names across restarts while keeping the
    same node_id; another node still sees unknown."""
    db, _, _, _ = fleet_db
    await _native(db)
    async with db.write() as tx:
        now = tx.now.isoformat()
        await tx.conn.execute(
            "UPDATE agents SET runtime = ? WHERE id = 'nw-old'",
            (json.dumps({"node_id": "node-a"}),),
        )
        for agent_id, name, node_id in (
            ("nw-rotated", "prometheus", "node-a"),
            ("nw-remote", "hecate", "node-b"),
        ):
            await tx.conn.execute(
                "INSERT INTO agents (id, name, role, capabilities, state,"
                " last_heartbeat_at, created_at, runtime)"
                " VALUES (?, ?, 'worker', '[]', 'active', ?, ?, ?)",
                (agent_id, name, now, now, json.dumps({"node_id": node_id})),
            )
    await _capabilities(db, ["repository:write"])
    await _attempt(db, "nw-old", "nothing_to_save")
    await _task(db, "succeeded", days=8)
    assert await _judge(db, "nw-rotated") == [(TASK_ID, "expired", "expired", REPO)]
    assert await _caches(db, "nw-rotated") == (True, REPO)
    assert await _judge(db, "nw-remote") == [(TASK_ID, "unknown", "unknown_task", None)]
    assert await _caches(db, "nw-remote") == (False, None)

    report = WorkspaceCacheReport(
        items=[
            WorkspaceCacheResult(
                task_id=TASK_ID, outcome="reclaimed", bytes=1024, paths=[".venv"]
            )
        ]
    )
    assert await retention.native_cache_report(db, "nw-remote", report) == 0
    assert await retention.native_cache_report(db, "nw-rotated", report) == 1
    [event] = await _events(db, retention.CACHES_RECLAIMED)
    assert event["data"]["source_worker"] == "prometheus"


async def test_native_caches_stay_while_open_claimed_or_run_elsewhere(
    fleet_db: Fleet,
) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    await _attempt(db, "nw-old", "saved")
    await _task(db, "ready")
    assert (await _caches(db))[0] is False
    async with db.write() as tx:  # a retry holds the lease right now
        await tx.conn.execute(
            "UPDATE tasks SET state = 'claimed', assignee_agent_id = 'nw-new',"
            " lease_expires_at = ? WHERE id = ?",
            (tx.now.isoformat(), TASK_ID),
        )
    assert (await _caches(db))[0] is False
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = 'ready', assignee_agent_id = NULL,"
            " lease_expires_at = NULL WHERE id = ?",
            (TASK_ID,),
        )
    await _task(db, "succeeded")
    assert (await _caches(db))[0] is True
    # The newest attempt ran on another worker: this one's copy is not the preserved
    # one, so its caches stay until that worker's own attempt finishes.
    await _attempt(db, "nw-other", "saved")
    assert (await _caches(db))[0] is False
    assert (await _caches(db, "nw-other"))[0] is False  # never leased: unknown


async def test_native_cache_report_records_once_and_only_in_scope(
    fleet_db: Fleet,
) -> None:
    db, _, _, _ = fleet_db
    await _native(db)
    result = WorkspaceCacheResult(
        task_id=TASK_ID,
        outcome="reclaimed",
        bytes=4096,
        paths=[".venv"],
        skipped={"tracked": 1},
    )
    report = WorkspaceCacheReport(
        items=[result, result.model_copy(update={"task_id": OTHER_TASK})]
    )
    assert await retention.native_cache_report(db, "nw-new", report) == 1
    assert await retention.native_cache_report(db, "nw-new", report) == 1
    [event] = await _events(db, retention.CACHES_RECLAIMED)
    assert event["subject_id"] == TASK_ID
    assert event["data"] == {
        "source_worker": "worker-n1",
        "outcome": "reclaimed",
        "bytes": 4096,
        "paths": [".venv"],
        "skipped": {"tracked": 1},
    }
    assert await retention.native_cache_report(db, "nw-other", report) == 0
    with pytest.raises(ForbiddenError):
        await retention.native_cache_report(db, "orch", report)


def test_native_cache_report_is_bounded() -> None:
    with pytest.raises(ValidationError):
        WorkspaceCacheResult(task_id="../x", outcome="reclaimed", bytes=0)
    with pytest.raises(ValidationError):
        WorkspaceCacheResult(task_id=TASK_ID, outcome="reclaimed", bytes=-1)
    with pytest.raises(ValidationError):
        WorkspaceCacheResult(
            task_id=TASK_ID, outcome="reclaimed", bytes=0, paths=["p"] * 65
        )
