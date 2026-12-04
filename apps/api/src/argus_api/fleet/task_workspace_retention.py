"""TTL of a finished task's live workspace (task-workspace.spec.md 3.8).

`task_workspace.retain_days` after a task reached a terminal state, its live workspace
`<instances_root>/<instance>/groups/<group>/task-workspaces/<task uuid>` is removed:
at once when it holds no unpublished work, after a verified preserve when it does,
and never when the work cannot be preserved or the workspace cannot be read. Only
that one directory is deleted: never a checkpoint directory, never the recovery store
(except through the existing preserve), never a sibling.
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

from argus_core.tasks import TERMINAL

from argus_api import events
from argus_api.db import Database, ts
from argus_api.errors import ValidationFailedError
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
