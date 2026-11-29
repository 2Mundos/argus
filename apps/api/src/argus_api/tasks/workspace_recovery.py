"""API layer for task workspace preservation (task-workspace-recovery.spec.md)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiosqlite
from pydantic import BaseModel, Field

from argus_api import events
from argus_api.db import Tx
from argus_api.errors import NotFoundError, ValidationFailedError
from argus_api.fleet.task_workspace_recovery import (
    Provenance,
    list_preservations,
    preserve_task_workspace,
    read_manifest,
)
from argus_api.fleet.workspace_archive import ArchiveError, Git
from argus_api.tasks.pr_binding import task_branch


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


async def _attempt_row(
    conn: aiosqlite.Connection, task_id: str, attempt: int
) -> aiosqlite.Row:
    async with conn.execute(
        "SELECT ta.id, ta.agent_id, ta.attempt, a.instance_id, a.name AS agent_name,"
        " a.runtime, p.name AS pool_name"
        " FROM task_attempts ta"
        " JOIN agents a ON a.id = ta.agent_id"
        " JOIN pools p ON p.id = a.pool_id"
        " WHERE ta.task_id = ? AND ta.attempt = ?",
        (task_id, attempt),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"attempt not found: {task_id} #{attempt}")
    return row


async def _pool_row(conn: aiosqlite.Connection, pool_name: str) -> aiosqlite.Row:
    async with conn.execute(
        "SELECT nanoclaw FROM pools WHERE name = ?", (pool_name,)
    ) as cur:
        row = await cur.fetchone()
    if row is None or row["nanoclaw"] is None:
        raise ValidationFailedError("task worker is not on a nanoclaw pool")
    return row


def _recovery_root(nc_json: str) -> str | None:
    data = json.loads(nc_json)
    return data.get("workspace_recovery_dir")


def resolve_paths(
    instances_root: str,
    pool_name: str,
    instance_id: str,
    task_id: str,
) -> tuple[Path, Path]:
    group = nanoclaw_group_folder(pool_name, instance_id)
    base = Path(instances_root) / instance_id / "groups" / group
    workspace = base / "task-workspaces" / task_id
    return base, workspace


async def list_for_task(
    conn: aiosqlite.Connection, task_id: str, recovery_root: str
) -> list[WorkspacePreservationSummary]:
    rows = await asyncio.to_thread(list_preservations, Path(recovery_root), task_id)
    return [WorkspacePreservationSummary(**r) for r in rows]


async def preserve(
    tx: Tx,
    task_id: str,
    body: WorkspacePreserveRequest,
    actor: str,
    *,
    max_bytes: int,
) -> WorkspacePreserveResult:
    async with tx.conn.execute(
        "SELECT repository_url FROM tasks WHERE id = ?", (task_id,)
    ) as cur:
        task = await cur.fetchone()
    if task is None:
        raise NotFoundError(f"task not found: {task_id}")
    if not task["repository_url"]:
        raise ValidationFailedError("task has no repository")

    row = await _attempt_row(tx.conn, task_id, body.attempt)
    instance_id = body.source_instance_id or row["instance_id"]
    if not instance_id:
        raise ValidationFailedError("source instance unknown")
    pool = await _pool_row(tx.conn, row["pool_name"])
    recovery_root = _recovery_root(pool["nanoclaw"])
    if not recovery_root:
        raise ValidationFailedError("pool has no workspace_recovery_dir")

    nc = json.loads(pool["nanoclaw"])
    instances_root = nc["instances_root"]
    group_dir, workspace = resolve_paths(
        instances_root, row["pool_name"], instance_id, task_id
    )
    if not group_dir.is_dir():
        raise ValidationFailedError("source group directory missing")
    if not workspace.is_dir():
        raise ValidationFailedError("source task workspace missing")

    owner_node: str | None = None
    async with tx.conn.execute(
        "SELECT runtime FROM agents WHERE id = ?", (row["agent_id"],)
    ) as cur:
        agent = await cur.fetchone()
    if agent and agent["runtime"]:
        try:
            runtime = json.loads(agent["runtime"])
            owner_node = runtime.get("node_id")
        except (TypeError, json.JSONDecodeError):
            owner_node = None

    provenance = Provenance(
        task_id=task_id,
        attempt=body.attempt,
        claim_id=row["id"],
        agent_id=row["agent_id"],
        owner_node_id=owner_node,
        source_instance_id=instance_id,
        repository_url=task["repository_url"],
        branch=task_branch(task_id),
        preserved_at=tx.now.isoformat(),
        preserved_by=actor,
    )

    def _run() -> tuple[Path, bool]:
        archive = preserve_task_workspace(
            group_dir,
            task_id,
            Path(recovery_root),
            provenance,
            Git(),
            max_bytes=max_bytes,
        )
        manifest = read_manifest(archive)
        repo = manifest["repos"][0] if manifest.get("repos") else {}
        return archive, bool(repo.get("has_wip"))

    try:
        archive_dir, has_wip = await asyncio.to_thread(_run)
    except ArchiveError as exc:
        raise ValidationFailedError(str(exc)) from exc

    preservation_id = archive_dir.name
    events.record(
        tx,
        "task.workspace_preserved",
        task_id,
        {
            "attempt": body.attempt,
            "preservation_id": preservation_id,
            "source_instance_id": instance_id,
            "has_wip": has_wip,
        },
        actor=actor,
    )
    return WorkspacePreserveResult(
        task_id=task_id,
        preservation_id=preservation_id,
        attempt=body.attempt,
        source_instance_id=instance_id,
        has_wip=has_wip,
    )