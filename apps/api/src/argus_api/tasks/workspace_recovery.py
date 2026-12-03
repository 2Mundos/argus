"""API layer for task workspace preservation (task-workspace-recovery.spec.md)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
from argus_core.fleet import POOL_NAME_PATTERN
from pydantic import BaseModel, Field

from argus_api import events
from argus_api.db import Database
from argus_api.errors import NotFoundError, ValidationFailedError
from argus_api.fleet.preservation_retention import prune_task
from argus_api.fleet.task_workspace_recovery import (
    Provenance,
    list_preservations,
    manifest_sha256,
    preserve_task_workspace,
    read_manifest,
)
from argus_api.fleet.workspace_archive import ArchiveError, Git, iter_artifacts
from argus_api.tasks.pr_binding import task_branch

log = logging.getLogger(__name__)

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# A pool name becomes a directory component (`argus-<pool>-<prefix>`): the same
# constraint the pool upsert enforces, so no separator or traversal can appear.
POOL_NAME = re.compile(POOL_NAME_PATTERN)
# The group folder is `argus-<pool>-<8 hex>`, longer than a pool name may be.
GROUP_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class WorkspacePreserveRequest(BaseModel):
    attempt: int = Field(ge=1)
    source_instance_id: str | None = Field(default=None, min_length=1, max_length=200)


class WorkspacePreservationSummary(BaseModel):
    preservation_id: str
    verified: bool
    attempt: int | None = None
    agent_id: str | None = None
    source_instance_id: str | None = None
    preserved_at: str | None = None
    has_wip: bool = False
    branch: str | None = None


class WorkspacePreserveResult(BaseModel):
    task_id: str
    preservation_id: str
    attempt: int
    source_instance_id: str
    has_wip: bool


def nanoclaw_group_folder(pool_name: str, instance_id: str) -> str:
    prefix = instance_id.replace("-", "")[:8]
    return f"argus-{pool_name}-{prefix}"


_ATTEMPT_SQL = (
    "SELECT ta.id, ta.agent_id, ta.attempt, a.instance_id, a.name AS agent_name,"
    " a.runtime, p.name AS pool_name"
    " FROM task_attempts ta"
    " JOIN agents a ON a.id = ta.agent_id"
    " JOIN instances i ON i.id = a.instance_id"
    " JOIN pools p ON p.name = i.pool"
    " WHERE ta.task_id = ? AND ta.attempt = ?"
)


async def _attempt_row(
    conn: aiosqlite.Connection,
    task_id: str,
    attempt: int,
    instance_id: str | None = None,
) -> aiosqlite.Row:
    """The attempt row; `instance_id` (platform-started preserve) pins the row to the
    terminated instance, since a retry restarts attempt numbers at 1."""
    sql, args = _ATTEMPT_SQL, [task_id, attempt]
    if instance_id:
        sql += " AND a.instance_id = ?"
        args.append(instance_id)
    async with conn.execute(sql + " ORDER BY ta.id DESC", args) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"attempt not found: {task_id} #{attempt}")
    return row


async def _pool_nanoclaw(conn: aiosqlite.Connection, pool_name: str) -> dict:
    async with conn.execute(
        "SELECT config FROM pools WHERE name = ?", (pool_name,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise ValidationFailedError("task worker is not on a nanoclaw pool")
    nc = json.loads(row["config"]).get("nanoclaw")
    if not isinstance(nc, dict):
        raise ValidationFailedError("task worker is not on a nanoclaw pool")
    return nc


def _recovery_root(nc: dict) -> str | None:
    root = nc.get("workspace_recovery_dir")
    return root if isinstance(root, str) and root else None


def _segment(value: str, what: str, pattern: re.Pattern[str]) -> str:
    """One directory name from possibly user-provided data: it must match `pattern`
    (which forbids separators and `..`) and is basenamed to drop any directory part."""
    name = os.path.basename(value)
    if name != value or not pattern.match(name):
        raise ValidationFailedError(f"{what} is not a safe directory name")
    return name


def _listed_entry(parent: Path, name: str) -> Path:
    """`parent` / the entry of `parent` whose name is exactly `name`.

    The returned path is built from the directory listing (`os.listdir`), never from
    `name`, so no caller-supplied string can add a `..` or a separator: `name` is
    only compared, never joined. Raises when the entry is absent.
    """
    try:
        return parent / next(entry for entry in os.listdir(parent) if entry == name)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ValidationFailedError(f"source path component missing: {name}") from exc
    except StopIteration as exc:
        raise ValidationFailedError(f"source path component missing: {name}") from exc


def resolve_paths(
    instances_root: str,
    pool_name: str,
    instance_id: str,
    task_id: str,
) -> tuple[Path, Path]:
    """The source group and task workspace on the host, proved to exist and stay put.

    `instance_id` may come from the request body and `pool_name` from the pool row.
    Each is only compared against the names the filesystem lists, and every returned
    path is built from listing entries, so neither a `..` nor a separator in the
    input can move the result out of `instances_root`.
    """
    task = _segment(task_id, "task id", UUID)
    instance = _segment(instance_id, "instance id", UUID)
    pool = _segment(pool_name, "pool name", POOL_NAME)
    group = _segment(nanoclaw_group_folder(pool, instance), "group folder", GROUP_NAME)
    root = Path(os.path.abspath(instances_root))
    base = _listed_entry(_listed_entry(root, instance) / "groups", group)
    workspace = _listed_entry(base / "task-workspaces", task)
    if not base.is_dir():
        raise ValidationFailedError("source group directory is not a directory")
    if not workspace.is_dir():
        raise ValidationFailedError("source task workspace missing")
    return base, workspace


async def list_for_task(
    conn: aiosqlite.Connection, task_id: str, recovery_root: str
) -> list[WorkspacePreservationSummary]:
    rows = await asyncio.to_thread(list_preservations, Path(recovery_root), task_id)
    return [
        WorkspacePreservationSummary(
            preservation_id=r["preservation_id"],
            verified=bool(r["verified"]),
            attempt=r.get("attempt"),
            agent_id=r.get("agent_id"),
            source_instance_id=r.get("source_instance_id"),
            preserved_at=r.get("preserved_at"),
            has_wip=bool(r.get("has_wip", False)),
            branch=r.get("branch"),
        )
        for r in rows
    ]


async def preserve(
    db: Database,
    task_id: str,
    body: WorkspacePreserveRequest,
    actor: str,
    *,
    max_bytes: int,
    trigger: str | None = None,
) -> WorkspacePreserveResult:
    """Archive outside the write transaction; record the audit event in a short write.

    `trigger` marks a preserve the platform started (instance termination): its event
    then also names the artifact paths and hashes."""
    if not UUID.match(task_id):
        raise ValidationFailedError("task id must be a canonical lowercase UUID")

    async with db.read() as conn:
        async with conn.execute(
            "SELECT t.id, p.repository_url FROM tasks t"
            " LEFT JOIN projects p ON p.slug = t.project WHERE t.id = ?",
            (task_id,),
        ) as cur:
            task = await cur.fetchone()
        if task is None:
            raise NotFoundError(f"task not found: {task_id}")
        if not task["repository_url"]:
            raise ValidationFailedError("task has no repository")

        row = await _attempt_row(
            conn, task_id, body.attempt, body.source_instance_id if trigger else None
        )
        instance_id = body.source_instance_id or row["instance_id"]
        if not instance_id:
            raise ValidationFailedError("source instance unknown")
        nc = await _pool_nanoclaw(conn, row["pool_name"])
        recovery_root = _recovery_root(nc)
        if not recovery_root:
            raise ValidationFailedError("pool has no workspace_recovery_dir")

        instances_root = nc["instances_root"]
        # resolve_paths returns real directories or raises; `preserve_task_workspace`
        # re-derives the task workspace under the scanned base.
        group_dir, _workspace = await asyncio.to_thread(
            resolve_paths, instances_root, row["pool_name"], instance_id, task_id
        )

        owner_node: str | None = None
        async with conn.execute(
            "SELECT runtime FROM agents WHERE id = ?", (row["agent_id"],)
        ) as cur:
            agent = await cur.fetchone()
        if agent and agent["runtime"]:
            try:
                runtime = json.loads(agent["runtime"])
                owner_node = runtime.get("node_id")
            except (TypeError, json.JSONDecodeError):
                owner_node = None

        claim_id = row["id"]
        agent_id = row["agent_id"]
        repository_url = task["repository_url"]

    provenance = Provenance(
        task_id=task_id,
        attempt=body.attempt,
        claim_id=claim_id,
        agent_id=agent_id,
        owner_node_id=owner_node,
        source_instance_id=instance_id,
        repository_url=repository_url,
        branch=task_branch(task_id),
        preserved_at=datetime.now(UTC).isoformat(),
        preserved_by=actor,
    )

    def _run() -> tuple[Path, dict]:
        archive = preserve_task_workspace(
            group_dir,
            task_id,
            Path(recovery_root),
            provenance,
            Git(),
            max_bytes=max_bytes,
        )
        return archive, read_manifest(archive)

    try:
        archive_dir, manifest = await asyncio.to_thread(_run)
    except ArchiveError as exc:
        raise ValidationFailedError(str(exc)) from exc
    has_wip = bool(manifest.get("has_wip", False))
    event: dict = {
        "attempt": body.attempt,
        "preservation_id": archive_dir.name,
        "source_instance_id": instance_id,
        "has_wip": has_wip,
    }
    if trigger:
        event["trigger"] = trigger
        event["manifest_sha256"] = await asyncio.to_thread(manifest_sha256, archive_dir)
        event["artifacts"] = [
            {
                "path": str(archive_dir / a["name"]),
                "bytes": a["bytes"],
                "sha256": a["sha256"],
            }
            for _repo, a in iter_artifacts(manifest)
        ]

    preservation_id = archive_dir.name
    async with db.write() as tx:
        await events.record(
            tx,
            actor,
            "task",
            task_id,
            "task.workspace_preserved",
            event,
        )
    # Retention is housekeeping: a failure never undoes or fails the preserve.
    try:
        await prune_task(db, task_id, recovery_root)
    except Exception:
        log.exception("preservation prune of task %s failed", task_id)
    return WorkspacePreserveResult(
        task_id=task_id,
        preservation_id=preservation_id,
        attempt=body.attempt,
        source_instance_id=instance_id,
        has_wip=has_wip,
    )
