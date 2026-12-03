"""Preserve a terminated instance's unpublished task workspaces
(task-workspace-recovery.spec.md 3.8).

The reconciler tells us after commit that an instance is terminated. For every task
that ran on it whose workspace still holds unpublished work, this runs the operator
preserve path (`tasks.workspace_recovery.preserve`); no second archive code exists.
Local filesystem only. The source workspace is only read.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from pathlib import Path

from argus_api.db import Database
from argus_api.errors import ValidationFailedError
from argus_api.fleet.task_workspace_recovery import (
    DEFAULT_MAX_BYTES,
    list_preservations,
    task_workspace_rel,
)
from argus_api.fleet.workspace_archive import ArchiveError, Git, scan
from argus_api.tasks import workspace_recovery as wr

log = logging.getLogger(__name__)

ACTOR = "system:instance-terminated"
TRIGGER = "instance_terminated"


async def _targets(
    db: Database, instance_id: str
) -> tuple[list[tuple[str, int]], dict]:
    """The (task, newest attempt) pairs that ran on the instance and its pool's
    nanoclaw options; empty when the pool is not a nanoclaw pool."""
    async with db.read() as conn:
        async with conn.execute(
            "SELECT pool FROM instances WHERE id = ?", (instance_id,)
        ) as cur:
            inst = await cur.fetchone()
        if inst is None:
            return [], {}
        async with conn.execute(
            "SELECT config FROM pools WHERE name = ? AND runtime = 'nanoclaw'",
            (inst["pool"],),
        ) as cur:
            pool = await cur.fetchone()
        nc = (json.loads(pool["config"]).get("nanoclaw") if pool else None) or {}
        if not nc.get("workspace_recovery_dir"):
            return [], {}
        async with conn.execute(
            "SELECT ta.task_id, ta.attempt FROM task_attempts ta"
            " JOIN agents a ON a.id = ta.agent_id WHERE a.instance_id = ?"
            " AND ta.id = (SELECT max(t2.id) FROM task_attempts t2"
            " JOIN agents a2 ON a2.id = t2.agent_id"
            " WHERE t2.task_id = ta.task_id AND a2.instance_id = a.instance_id)"
            " ORDER BY ta.task_id",
            (instance_id,),
        ) as cur:
            rows = [(r["task_id"], r["attempt"]) async for r in cur]
    return rows, {**nc, "pool": inst["pool"]}


def _unpublished(group_dir: Path, task_id: str) -> bool:
    repos = scan(group_dir / task_workspace_rel(task_id), Git()).repos
    return any(r.rel == "." and r.has_wip for r in repos)


async def preserve_terminated(
    db: Database, instance_id: str, *, max_bytes: int = DEFAULT_MAX_BYTES
) -> list[str]:
    """Preserve each unpublished task workspace of `instance_id` once; return the
    preservation ids made now. A task already preserved from this instance is skipped,
    so a repeated termination records nothing."""
    tasks, nc = await _targets(db, instance_id)
    made: list[str] = []
    for task_id, attempt in tasks:
        try:
            group_dir, _ = await asyncio.to_thread(
                wr.resolve_paths,
                nc["instances_root"],
                nc["pool"],
                instance_id,
                task_id,
            )
            known = await asyncio.to_thread(
                list_preservations, Path(nc["workspace_recovery_dir"]), task_id
            )
            if any(p.get("source_instance_id") == instance_id for p in known):
                continue
            if not await asyncio.to_thread(_unpublished, group_dir, task_id):
                continue
            result = await wr.preserve(
                db,
                task_id,
                wr.WorkspacePreserveRequest(
                    attempt=attempt, source_instance_id=instance_id
                ),
                ACTOR,
                max_bytes=max_bytes,
                trigger=TRIGGER,
            )
            made.append(result.preservation_id)
        except (ValidationFailedError, ArchiveError, KeyError, OSError) as exc:
            # Missing workspace or unconfigured pool: nothing to preserve.
            log.info("no preserve for task %s on %s: %s", task_id, instance_id, exc)
        except Exception:
            log.exception("preserve of task %s on %s failed", task_id, instance_id)
    return made


class TerminationPreserver:
    """Runs `preserve_terminated`, then hands the instance to `then` (workspace
    cleanup) so cleanup never removes a workspace before it was preserved."""

    def __init__(self, db: Database, then: Callable[[str], None]) -> None:
        self.db = db
        self.then = then
        self._tasks: set[asyncio.Task] = set()

    def notify_terminated(self, instance_id: str) -> None:
        task = asyncio.create_task(self._run(instance_id), name="termination-preserve")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def shutdown(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self, instance_id: str) -> None:
        try:
            await preserve_terminated(self.db, instance_id)
        except Exception:
            log.exception("termination preserve of %s failed", instance_id)
        finally:
            with contextlib.suppress(Exception):
                self.then(instance_id)
