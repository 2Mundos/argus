"""TTL of a finished task's live workspace (task-workspace.spec.md 3.8).

`task_workspace.retain_days` after a task reached a terminal state, its live workspace
`<instances_root>/<instance>/groups/<group>/task-workspaces/<task uuid>` is removed:
at once when it holds no unpublished work, after a verified preserve when it does,
and never when the work cannot be preserved or the workspace cannot be read. Only
that one directory is deleted: never a checkpoint directory, never the recovery store
(except through the existing preserve), never a sibling.

Native workers (`worker` pools) may run on a host this process cannot see, so their
workspaces are never read from here: each worker sweeps its own registered
`<workspaces_root>/<instance>/task-workspaces` between claims and asks
`native_verdicts` which of them are expired, then reports what it did
(`native_report`). The clock and the task state stay on this side. The same verdict
says whether a terminal task's dependency and tool caches may be reclaimed before
the TTL (spec 3.8.1); the worker reports that through `native_cache_report`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import stat
import time
from datetime import timedelta
from pathlib import Path

import aiosqlite
from argus_core.fleet import (
    WorkspaceCacheReport,
    WorkspaceRetentionKeep,
    WorkspaceRetentionReport,
    WorkspaceRetentionVerdict,
    WorkspaceRetentionVerdicts,
)
from argus_core.tasks import TERMINAL

from argus_api import events
from argus_api.db import Database, ts
from argus_api.errors import ForbiddenError, ValidationFailedError
from argus_api.fleet import task_workspace_recovery as twr
from argus_api.fleet.termination_preserve import _unpublished
from argus_api.fleet.workspace_archive import ArchiveError
from argus_api.ops import LoopStats
from argus_api.settings import service as settings_service
from argus_api.tasks import workspace_recovery as wr

log = logging.getLogger(__name__)

ACTOR = "system:task-workspace-retention"
INTERVAL_S = 3600.0
DAYS_KEY = "task_workspace.retain_days"
TRIGGER = "task_workspace_ttl"
EXPIRED = "task.workspace_expired"
CACHES_RECLAIMED = "task.workspace_caches_reclaimed"
DEFERRED = "task.workspace_expiry_deferred"


def _real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _names(path: Path, pattern: re.Pattern[str]) -> list[str]:
    try:
        return sorted(n for n in os.listdir(path) if pattern.match(n))
    except OSError:
        return []


def live_workspaces(instances_root: str) -> list[tuple[str, str, Path, Path]]:
    """`(instance id, task id, group dir, workspace)` for each live task workspace under
    an absolute `instances_root`. A symlink anywhere on the way is skipped."""
    if not os.path.isabs(instances_root):
        return []
    root = Path(os.path.abspath(instances_root))
    found = []
    for instance in _names(root, wr.UUID):
        if not _real_dir(root / instance / "groups"):
            continue
        for folder in _names(root / instance / "groups", wr.GROUP_NAME):
            group = root / instance / "groups" / folder
            if not _real_dir(group) or not _real_dir(group / twr.TASK_WORKSPACES):
                continue
            for task_id in _names(group / twr.TASK_WORKSPACES, wr.UUID):
                workspace = group / twr.TASK_WORKSPACES / task_id
                if _real_dir(workspace):
                    found.append((instance, task_id, group, workspace))
    return found


async def _pools(db: Database) -> list[dict]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT config FROM pools WHERE runtime = 'nanoclaw' ORDER BY name"
        ) as cur,
    ):
        return [json.loads(r["config"]).get("nanoclaw") or {} async for r in cur]


def _roots(pools: list[dict]) -> list[str]:
    roots: list[str] = []
    for nc in pools:
        root = nc.get("instances_root")
        if isinstance(root, str) and os.path.isabs(root):
            root = os.path.abspath(root)
            if root not in roots:
                roots.append(root)
    return roots


async def _record(
    db: Database, task_id: str, kind: str, data: dict, *, once: bool = False
) -> None:
    async with db.write() as tx:
        if once:
            async with tx.conn.execute(
                "SELECT data FROM events WHERE subject_id = ? AND kind = ?"
                " ORDER BY id DESC LIMIT 1",
                (task_id, kind),
            ) as cur:
                last = await cur.fetchone()
            if last and json.loads(last["data"]) == data:
                return  # already reported; do not repeat it every hour
        await events.record(tx, ACTOR, "task", task_id, kind, data)


async def _newest_attempt(db: Database, task_id: str, instance_id: str) -> int | None:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT ta.attempt FROM task_attempts ta"
            " JOIN agents a ON a.id = ta.agent_id"
            " WHERE ta.task_id = ? AND a.instance_id = ? ORDER BY ta.id DESC LIMIT 1",
            (task_id, instance_id),
        ) as cur,
    ):
        row = await cur.fetchone()
    return row["attempt"] if row else None


def _remove(workspace: Path) -> None:
    if not _real_dir(workspace):
        raise OSError("workspace is not a plain directory")
    shutil.rmtree(workspace)


async def _expire(
    db: Database, instance_id: str, task_id: str, group: Path, workspace: Path
) -> str:
    """Apply the TTL to one expired workspace; returns the outcome."""
    try:
        if not _real_dir(workspace / ".git"):
            raise OSError("workspace is not a git repository")
        unpublished = await asyncio.to_thread(_unpublished, group, task_id)
    except (ArchiveError, OSError, ValueError) as exc:
        await _record(
            db,
            task_id,
            DEFERRED,
            {"reason": "unreadable", "source_instance_id": instance_id},
            once=True,
        )
        log.info("task workspace %s unreadable, left in place: %s", task_id, exc)
        return "unreadable"
    data: dict = {"source_instance_id": instance_id}
    if unpublished:
        attempt = await _newest_attempt(db, task_id, instance_id)
        reason = "unpublished_no_preserve"
        try:
            if attempt is None:
                raise ValidationFailedError(
                    "no attempt of this task ran on the instance"
                )
            result = await wr.preserve(
                db,
                task_id,
                wr.WorkspacePreserveRequest(
                    attempt=attempt, source_instance_id=instance_id
                ),
                ACTOR,
                max_bytes=twr.DEFAULT_MAX_BYTES,
                trigger=TRIGGER,
            )
            recovery = await _recovery_dir(db, instance_id)
            known = await asyncio.to_thread(
                twr.list_preservations, Path(recovery or ""), task_id
            )
            if not any(
                p["preservation_id"] == result.preservation_id and p["verified"]
                for p in known
            ):
                raise ValidationFailedError("preservation did not verify")
        except Exception as exc:
            log.info("task workspace %s not preserved, left in place: %s", task_id, exc)
            await _record(db, task_id, DEFERRED, {**data, "reason": reason}, once=True)
            return reason
        data.update(reason="preserved", preservation_id=result.preservation_id)
    else:
        data["reason"] = "clean"
    try:
        await asyncio.to_thread(_remove, workspace)
    except OSError as exc:
        log.warning("task workspace %s not removed: %s", task_id, exc)
        await _record(
            db, task_id, DEFERRED, {**data, "reason": "remove_failed"}, once=True
        )
        return "remove_failed"
    await _record(db, task_id, EXPIRED, data)
    return data["reason"]


async def _recovery_dir(db: Database, instance_id: str) -> str | None:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT p.config FROM instances i JOIN pools p ON p.name = i.pool"
            " WHERE i.id = ?",
            (instance_id,),
        ) as cur,
    ):
        row = await cur.fetchone()
    nc = (json.loads(row["config"]).get("nanoclaw") if row else None) or {}
    return nc.get("workspace_recovery_dir") or None


async def sweep(db: Database) -> dict[str, int]:
    """One pass over every pool's instances root; returns the outcome counts."""
    async with db.read() as conn:
        days = int(await settings_service.global_value(conn, DAYS_KEY))
    outcomes: dict[str, int] = {}
    if days <= 0:
        return outcomes  # retention is off: every workspace stays
    for root in _roots(await _pools(db)):
        for instance_id, task_id, group, workspace in await asyncio.to_thread(
            live_workspaces, root
        ):
            async with db.snapshot() as snap:
                async with snap.conn.execute(
                    "SELECT state, updated_at FROM tasks WHERE id = ?", (task_id,)
                ) as cur:
                    row = await cur.fetchone()
                cutoff = ts(snap.now - timedelta(days=days))
            if row is None or row["state"] not in TERMINAL:
                continue
            if row["updated_at"] >= cutoff:
                continue
            try:
                outcome = await _expire(db, instance_id, task_id, group, workspace)
            except Exception:
                log.exception("task workspace retention of %s failed", task_id)
                outcome = "error"
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return outcomes


# -- native workers ---------------------------------------------------------------

_NATIVE_TASK = (
    "SELECT t.state, t.updated_at, t.lease_expires_at, t.required_capabilities,"
    " p.repository_url,"
    " EXISTS (SELECT 1 FROM task_lease_grants g JOIN agents a ON a.id = g.agent_id"
    "  WHERE g.task_id = t.id AND a.role = 'worker' AND (a.name = ?1"
    "   OR (?2 IS NOT NULL AND json_valid(a.runtime)"
    "    AND json_extract(a.runtime, '$.node_id') = ?2))) AS mine,"
    " EXISTS (SELECT 1 FROM task_attempts ta WHERE ta.task_id = t.id"
    "  AND ta.checkpoint_state = 'running') AS checkpoint_running,"
    " EXISTS (SELECT 1 FROM task_attempts ta JOIN agents a ON a.id = ta.agent_id"
    "  WHERE ta.task_id = t.id AND a.role = 'worker' AND (a.name = ?1"
    "   OR (?2 IS NOT NULL AND json_valid(a.runtime)"
    "    AND json_extract(a.runtime, '$.node_id') = ?2))) AS own_attempt,"
    " (SELECT ta.checkpoint_state FROM task_attempts ta JOIN agents a"
    "  ON a.id = ta.agent_id WHERE ta.task_id = t.id AND a.role = 'worker'"
    "   AND (a.name = ?1 OR (?2 IS NOT NULL AND json_valid(a.runtime)"
    "    AND json_extract(a.runtime, '$.node_id') = ?2))"
    "  ORDER BY ta.id DESC LIMIT 1) AS own_checkpoint"
    " FROM tasks t LEFT JOIN projects p ON p.slug = t.project WHERE t.id = ?3"
)
# The newest attempt in scope finished saving what it had to save.
_PRESERVED = frozenset({"saved", "nothing_to_save"})


def _node_id(runtime: str | None) -> str | None:
    if not runtime:
        return None
    try:
        parsed = json.loads(runtime)
    except (TypeError, ValueError):
        return None
    node = parsed.get("node_id") if isinstance(parsed, dict) else None
    return node.strip() if isinstance(node, str) and node.strip() else None


def _needs_checkpoint(raw_caps: str | None) -> bool:
    """Only `repository:write` tasks run a checkpoint step; fail closed on unreadable
    capabilities."""
    if not raw_caps:
        return True
    try:
        caps = json.loads(raw_caps)
    except (TypeError, ValueError):
        return True
    return not isinstance(caps, list) or "repository:write" in caps


async def _worker_scope(
    conn: aiosqlite.Connection, agent_id: str
) -> tuple[str, str | None]:
    async with conn.execute(
        "SELECT name, role, runtime FROM agents WHERE id = ?", (agent_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None or row["role"] != "worker":
        raise ForbiddenError("workspace retention is for worker agents")
    return row["name"], _node_id(row["runtime"])


def _verdict(
    task_id: str, row: aiosqlite.Row | None, cutoff: str, days: int
) -> WorkspaceRetentionVerdict:
    # A task of another install, or one no worker in this scope ever leased,
    # is not this worker's to judge: it stays.
    if row is None or not row["mine"]:
        return WorkspaceRetentionVerdict(
            task_id=task_id, verdict="unknown", reason="unknown_task"
        )
    # Caches (spec 3.8.1) follow the terminal state and finished preservation, not
    # the TTL: they are judged even when the TTL is off. Read-only tasks never run
    # a checkpoint step, so they only need an attempt in scope with no failed step.
    own_cp = row["own_checkpoint"]
    preserved = (
        own_cp in _PRESERVED
        if _needs_checkpoint(row["required_capabilities"])
        else bool(row["own_attempt"]) and (own_cp is None or own_cp in _PRESERVED)
    )
    caches = (
        row["state"] in TERMINAL
        and row["lease_expires_at"] is None
        and not row["checkpoint_running"]
        and preserved
    )
    repository_url = row["repository_url"] if caches else None

    def keep(reason: WorkspaceRetentionKeep) -> WorkspaceRetentionVerdict:
        return WorkspaceRetentionVerdict(
            task_id=task_id,
            verdict="keep",
            reason=reason,
            repository_url=repository_url,
            caches_reclaimable=caches,
        )

    if days <= 0:
        return keep("disabled")
    if row["state"] not in TERMINAL:
        return keep("not_terminal")
    if row["lease_expires_at"] is not None:
        return keep("leased")
    if row["checkpoint_running"]:
        return keep("checkpoint_running")
    if row["updated_at"] >= cutoff:
        return keep("not_expired")
    return WorkspaceRetentionVerdict(
        task_id=task_id,
        verdict="expired",
        reason="expired",
        repository_url=row["repository_url"],
        caches_reclaimable=caches,
    )


async def native_verdicts(
    db: Database, agent_id: str, task_ids: list[str]
) -> WorkspaceRetentionVerdicts:
    """Which of a native worker's task workspaces have outlived their task by
    `task_workspace.retain_days`, read in one snapshot with the database clock.

    The scope is the caller's worker name and, when reported, its `node_id`: host-
    supervised native workers rotate random names across restarts while reusing the
    same node's instance directories. Everything else is `unknown` and stays."""
    async with db.snapshot() as snap:
        days = int(await settings_service.global_value(snap.conn, DAYS_KEY))
        name, node = await _worker_scope(snap.conn, agent_id)
        cutoff = ts(snap.now - timedelta(days=max(days, 0)))
        items = []
        for task_id in task_ids:
            async with snap.conn.execute(_NATIVE_TASK, (name, node, task_id)) as cur:
                row = await cur.fetchone()
            items.append(_verdict(task_id, row, cutoff, days))
    return WorkspaceRetentionVerdicts(retain_days=max(days, 0), items=items)


async def native_report(
    db: Database, agent_id: str, report: WorkspaceRetentionReport
) -> int:
    """Record what a native worker did: `task.workspace_expired` for a removed
    workspace, `task.workspace_expiry_deferred` once per reason for one it kept.
    Items for tasks outside the worker's scope are ignored; returns the count kept."""
    async with db.read() as conn:
        name, node = await _worker_scope(conn, agent_id)
        mine = []
        for item in report.items:
            async with conn.execute(_NATIVE_TASK, (name, node, item.task_id)) as cur:
                row = await cur.fetchone()
            if row is not None and row["mine"]:
                mine.append(item)
    for item in mine:  # a repeated report records nothing new
        kind = EXPIRED if item.outcome == "clean" else DEFERRED
        data = {"source_worker": name, "reason": item.outcome}
        await _record(db, item.task_id, kind, data, once=True)
    return len(mine)


async def native_cache_report(
    db: Database, agent_id: str, report: WorkspaceCacheReport
) -> int:
    """Record a native worker's cache reclaim (spec 3.8.1) as
    `task.workspace_caches_reclaimed`, once per distinct result. Items for tasks
    outside the worker's scope are ignored; returns the count kept."""
    async with db.read() as conn:
        name, node = await _worker_scope(conn, agent_id)
        mine = []
        for item in report.items:
            async with conn.execute(_NATIVE_TASK, (name, node, item.task_id)) as cur:
                row = await cur.fetchone()
            if row is not None and row["mine"]:
                mine.append(item)
    for item in mine:
        data = {"source_worker": name, **item.model_dump(exclude={"task_id"})}
        await _record(db, item.task_id, CACHES_RECLAIMED, data, once=True)
    return len(mine)


async def run(db: Database, stats: LoopStats | None = None) -> None:
    while True:
        started = time.monotonic()
        try:
            await sweep(db)
            ok = True
        except Exception:
            log.exception("task workspace retention failed")
            ok = False
        if stats:
            stats.record(time.monotonic() - started, ok=ok)
        await asyncio.sleep(INTERVAL_S)
