"""Retention of task workspace preservations (task-workspace-recovery.spec.md 3.10).

Keeps the last `workspace_recovery.max_preservations` verified preservations per
task and deletes a task's whole directory `workspace_recovery.retain_days` after it
reached a terminal state. Only `<workspace_recovery_dir>/<task uuid>/` is touched:
never a checkpoint directory and never a source instance workspace.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import timedelta
from pathlib import Path

from argus_core.tasks import TERMINAL

from argus_api import events
from argus_api.db import Database, ts
from argus_api.fleet import task_workspace_recovery as twr
from argus_api.ops import LoopStats
from argus_api.settings import service as settings_service

log = logging.getLogger(__name__)

ACTOR = "system:workspace-retention"
INTERVAL_S = 3600.0
MAX_KEY = "workspace_recovery.max_preservations"
DAYS_KEY = "workspace_recovery.retain_days"


async def _limits(db: Database) -> tuple[int, int]:
    async with db.read() as conn:
        return (
            int(await settings_service.global_value(conn, MAX_KEY)),
            int(await settings_service.global_value(conn, DAYS_KEY)),
        )


async def _record(db: Database, task_id: str, removed: list[str], reason: str) -> None:
    async with db.write() as tx:
        await events.record(
            tx,
            ACTOR,
            "task",
            task_id,
            "task.workspace_preservations_removed",
            {"preservation_ids": removed, "reason": reason},
        )


async def prune_task(db: Database, task_id: str, recovery_root: str) -> list[str]:
    """The count cap for one task, read from the settings now. Returns removed ids."""
    keep, _ = await _limits(db)
    removed = await asyncio.to_thread(
        twr.prune_preservations, Path(recovery_root), task_id, keep
    )
    if removed:
        await _record(db, task_id, removed, "count")
    return removed


async def _recovery_roots(db: Database) -> list[str]:
    """Each distinct absolute `workspace_recovery_dir` of a nanoclaw or native worker
    pool, leaving out one that is, or contains or sits inside, the pool's
    `checkpoint_dir`."""
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT runtime, config FROM pools"
            " WHERE runtime IN ('nanoclaw', 'worker') ORDER BY name"
        ) as cur,
    ):
        configs = [json.loads(r["config"]).get(r["runtime"]) or {} async for r in cur]
    return _usable_roots(configs)


def _usable_roots(configs: list[dict]) -> list[str]:
    roots: list[str] = []
    for nc in configs:
        root, checkpoints = nc.get("workspace_recovery_dir"), nc.get("checkpoint_dir")
        if not isinstance(root, str) or not os.path.isabs(root):
            continue
        root = os.path.abspath(root)
        if isinstance(checkpoints, str) and checkpoints:
            other = os.path.abspath(checkpoints)
            if os.path.commonpath([root, other]) in (root, other):
                continue
        if root not in roots:
            roots.append(root)
    return roots


def _task_dirs(root: str) -> list[str]:
    try:
        names = os.listdir(root)
    except OSError:
        return []
    return sorted(n for n in names if re.fullmatch(twr.UUID.pattern, n))


async def sweep(db: Database) -> int:
    """One pass over every pool's recovery store; returns the preservations removed."""
    keep, days = await _limits(db)
    total = 0
    for root in await _recovery_roots(db):
        for task_id in await asyncio.to_thread(_task_dirs, root):
            async with db.snapshot() as snap:
                async with snap.conn.execute(
                    "SELECT state, updated_at FROM tasks WHERE id = ?", (task_id,)
                ) as cur:
                    row = await cur.fetchone()
                cutoff = ts(snap.now - timedelta(days=days))
            if row is None:
                continue  # not a task of this install: leave it alone
            expired = row["state"] in TERMINAL and row["updated_at"] < cutoff
            if expired:
                removed = await asyncio.to_thread(
                    twr.delete_task_preservations, Path(root), task_id
                )
            else:
                removed = await asyncio.to_thread(
                    twr.prune_preservations, Path(root), task_id, keep
                )
            if removed:
                await _record(db, task_id, removed, "ttl" if expired else "count")
                total += len(removed)
    return total


async def run(db: Database, stats: LoopStats | None = None) -> None:
    while True:
        started = time.monotonic()
        try:
            await sweep(db)
            ok = True
        except Exception:
            log.exception("workspace preservation retention failed")
            ok = False
        if stats:
            stats.record(time.monotonic() - started, ok=ok)
        await asyncio.sleep(INTERVAL_S)
