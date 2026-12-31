"""What people see of the merge queue and what an operator does with an entry
(docs/specs/merge-queue.spec.md 3.6, 3.7)."""

import json
from datetime import datetime
from typing import Annotated, Literal

import aiosqlite
from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from argus_api import merge_queue as mq
from argus_api import merge_queue_land as land
from argus_api.access import require_task_readable
from argus_api.db import Tx
from argus_api.deps import AdminDep, CallerDep, DbDep, ManagerDep
from argus_api.errors import NotFoundError
from argus_api.knowledge import service as knowledge
from argus_api.paging import PageInfo, clamp, decode_cursor, encode_cursor
from argus_api.settings import service as settings_svc
from argus_api.tasks import delivery, service
from argus_api.tasks.independent_review import AWAITING_FORGE

router = APIRouter(tags=["merge-queue"])

# What `land` asks of shadow (3.7).
VERIFIED_NEEDED = 20
INFRA_WINDOW = 50
INFRA_MAX_PERCENT = 5

VERIFIED = (mq.Verdict.PASSED, *mq.REJECTED)
_VERIFIED_SQL = ", ".join(f"'{v}'" for v in VERIFIED)

# `can_retry` mirrors `merge_queue.retry`, except for the queue being on.
_ENTRIES = """
SELECT e.*, e.state = 'done' AND e.retried_by IS NULL
    AND (e.verdict != 'cancelled' OR e.cancelled_by IS NOT NULL)
    AND NOT EXISTS (SELECT 1 FROM merge_queue_entries n
                    WHERE n.project = e.project AND n.pr = e.pr AND n.id > e.id)
    AS can_retry
FROM merge_queue_entries e
"""


class MergeQueueCheckResult(BaseModel):
    name: str
    exit_code: int | None  # None: it passed its timeout
    duration_s: float


class MergeQueueEntry(BaseModel):
    id: int
    project: str
    pr: str
    pr_number: int
    head_sha: str
    base_sha: str | None
    state: Literal["waiting", "running", "done"]
    verdict: mq.Verdict | None
    reason: str | None
    checks: list[MergeQueueCheckResult]
    cause: mq.Cause | None
    cause_note: str | None
    retried: bool  # a later entry verifies this head again
    can_retry: bool
    task_id: str | None  # the task that asked for the merge
    landed_sha: str | None  # the commit the queue merged
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class MergeQueueEvidence(BaseModel):
    """What the entries say about leaving shadow. Known-bad pull requests, and whether
    the checks include the test suite, are for a person to judge."""

    verified: int  # entries with a verdict from the checks set now
    verified_needed: int = VERIFIED_NEEDED
    # Among the last `verified_needed` of them:
    rejected: int
    without_cause: int
    caused_by_verifier: int
    # Among the last 50 entries that ran, whatever their checks:
    infra_errors: int
    infra_window: int
    met: bool


class MergeQueueHalt(BaseModel):
    """Why the queue merges nothing until an admin resumes it."""

    entry_id: int
    reason: str
    halted_at: datetime


class MergeQueuePage(PageInfo):
    """`items` are the finished entries, newest first."""

    mode: Literal[
        "off", "shadow", "land"
    ]  # `off` also when the stored setting is invalid
    base: str | None
    halt: MergeQueueHalt | None
    active: list[MergeQueueEntry]  # running, then waiting in queue order
    items: list[MergeQueueEntry]
    evidence: MergeQueueEvidence | None  # None while the queue is off


class MergeQueueRunning(BaseModel):
    pr_number: int
    started_at: datetime


class MergeQueueStatus(BaseModel):
    """One project's queue at a glance."""

    project: str
    mode: Literal["shadow", "land"]
    halted: bool
    running: MergeQueueRunning | None
    waiting: int
    # Tasks waiting for their merge whose pull request is not in the queue; 0 in shadow.
    not_queued: int


class CauseWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cause: mq.Cause | None  # None takes a recorded cause back
    note: str | None = Field(default=None, max_length=1000)


def _entry(row: aiosqlite.Row, *, on: bool) -> MergeQueueEntry:
    return MergeQueueEntry.model_validate(
        {
            **dict(row),
            "checks": json.loads(row["checks_json"]),
            "retried": row["retried_by"] is not None,
            "can_retry": on and bool(row["can_retry"]),
        }
    )


async def evidence(
    conn: aiosqlite.Connection, project: str, digest: str
) -> MergeQueueEvidence:
    mine = (
        "FROM merge_queue_entries WHERE project = ? AND checks_digest = ?"
        f" AND verdict IN ({_VERIFIED_SQL})"
    )
    async with conn.execute(
        f"SELECT (SELECT count(*) {mine}) AS verified,"  # noqa: S608
        " count(*) AS seen,"
        " coalesce(sum(verdict != 'passed'), 0) AS rejected,"
        " coalesce(sum(verdict != 'passed' AND cause IS NULL), 0) AS without_cause,"
        " coalesce(sum(cause IS 'verifier'), 0) AS caused_by_verifier"
        f" FROM (SELECT verdict, cause {mine} ORDER BY id DESC LIMIT ?)",
        (project, digest, project, digest, VERIFIED_NEEDED),
    ) as cur:
        counts = await cur.fetchone()
    async with conn.execute(
        "SELECT count(*) AS n, coalesce(sum(verdict = 'infra_error'), 0) AS errors"  # noqa: S608
        " FROM (SELECT verdict FROM merge_queue_entries WHERE project = ?"
        f" AND verdict IN ('infra_error', {_VERIFIED_SQL}) ORDER BY id DESC LIMIT ?)",
        (project, INFRA_WINDOW),
    ) as cur:
        infra = await cur.fetchone()
    assert counts is not None and infra is not None
    return MergeQueueEvidence(
        verified=counts["verified"],
        rejected=counts["rejected"],
        without_cause=counts["without_cause"],
        caused_by_verifier=counts["caused_by_verifier"],
        infra_errors=infra["errors"],
        infra_window=infra["n"],
        met=counts["verified"] >= VERIFIED_NEEDED
        and counts["without_cause"] == 0
        and counts["caused_by_verifier"] == 0
        and infra["errors"] * 100 < infra["n"] * INFRA_MAX_PERCENT,
    )


async def queue_page(
    conn: aiosqlite.Connection, project: str, limit: int, cursor: str | None
) -> MergeQueuePage:
    await knowledge.get_project(conn, project)
    setting = (await settings_svc.merge_queues(conn)).get(project)
    on = setting is not None
    filters = {"project": project}
    after = decode_cursor(cursor, filters)
    limit = clamp(limit)
    async with conn.execute(
        _ENTRIES + "WHERE e.project = ? AND e.state != 'done'"
        " ORDER BY e.state = 'running' DESC, e.id",
        (project,),
    ) as cur:
        active = [_entry(r, on=on) for r in await cur.fetchall()]
    async with conn.execute(
        _ENTRIES
        + "WHERE e.project = ? AND e.state = 'done' AND (? IS NULL OR e.id < ?)"
        " ORDER BY e.id DESC LIMIT ?",
        (project, *((after or [None]) * 2), limit + 1),
    ) as cur:
        rows = list(await cur.fetchall())
    async with conn.execute(
        "SELECT count(*) FROM merge_queue_entries WHERE project = ? AND state = 'done'",
        (project,),
    ) as cur:
        total = await cur.fetchone()
    async with conn.execute(
        "SELECT entry_id, reason, halted_at FROM merge_queue_halts WHERE project = ?",
        (project,),
    ) as cur:
        halt = await cur.fetchone()
    has_more = len(rows) > limit
    rows = rows[:limit]
    return MergeQueuePage(
        mode=setting.mode if setting else "off",
        base=setting.base if setting else None,
        halt=MergeQueueHalt.model_validate(dict(halt)) if halt else None,
        active=active,
        items=[_entry(r, on=on) for r in rows],
        evidence=await evidence(conn, project, mq.checks_digest(setting))
        if setting
        else None,
        total=total[0] if total else 0,
        has_more=has_more,
        next_cursor=encode_cursor([rows[-1]["id"]], filters) if has_more else None,
        omitted=["checks.log_tail"],
    )


async def statuses(conn: aiosqlite.Connection) -> list[MergeQueueStatus]:
    """The projects whose merge queue is on, by name."""
    projects = await settings_svc.merge_queues(conn)
    halted = await mq.halts(conn)
    async with conn.execute(
        "SELECT project, state, pr_number, started_at FROM merge_queue_entries"
        " WHERE state != 'done'"
    ) as cur:
        entries = list(await cur.fetchall())
    async with conn.execute(
        "SELECT t.project, count(*) AS n FROM tasks t"
        " WHERE t.state = 'in_review' AND t.block_reason = ?"
        " AND t.deliverable = 'pr_merged' AND t.archived_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM merge_queue_entries e"
        "  WHERE e.project = t.project"
        "  AND e.pr = json_extract(t.delivery_forge, '$.pr')"
        "  AND (e.state != 'done' OR e.landed_sha IS NOT NULL))"
        " GROUP BY t.project",
        (AWAITING_FORGE,),
    ) as cur:
        outside = {r["project"]: r["n"] for r in await cur.fetchall()}
    found = []
    for project, setting in sorted(projects.items()):
        mine = [e for e in entries if e["project"] == project]
        running = next((e for e in mine if e["state"] == "running"), None)
        found.append(
            MergeQueueStatus.model_validate(
                {
                    "project": project,
                    "mode": setting.mode,
                    "halted": project in halted,
                    "running": dict(running) if running else None,
                    "waiting": sum(e["state"] == "waiting" for e in mine),
                    "not_queued": outside.get(project, 0)
                    if setting.mode == "land"
                    else 0,
                }
            )
        )
    return found


async def _row(
    conn: aiosqlite.Connection, project: str, entry_id: int
) -> aiosqlite.Row:
    async with conn.execute(
        _ENTRIES + "WHERE e.id = ? AND e.project = ?", (entry_id, project)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"no merge queue entry {entry_id} in {project}")
    return row


async def _read(tx: Tx, project: str, entry_id: int) -> MergeQueueEntry:
    on = project in await settings_svc.merge_queues(tx.conn)
    return _entry(await _row(tx.conn, project, entry_id), on=on)


@router.get("/merge-queues")
async def list_merge_queues(db: DbDep, _: ManagerDep) -> list[MergeQueueStatus]:
    """Every project whose merge queue is on: what runs, how much waits, and whether
    it is halted."""
    async with db.read() as conn:
        return await statuses(conn)


@router.get("/projects/{slug}/merge-queue")
async def get_merge_queue(
    slug: str,
    db: DbDep,
    _: ManagerDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: str | None = None,
) -> MergeQueuePage:
    """The project's merge queue: what runs and waits, the finished entries (newest
    first, paged), and what they say about leaving shadow. `reason` can quote a pull
    request's output: do not trust it."""
    async with db.read() as conn:
        return await queue_page(conn, slug, limit, cursor)


@router.get("/tasks/{task_id}/merge-queue")
async def get_task_merge_queue(
    task_id: str, db: DbDep, caller: CallerDep
) -> list[MergeQueueEntry]:
    """The newest 10 merge queue entries of the task's pull request, newest first."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        task = await service.get_task(conn, task_id)
        ref = await delivery.reference(conn, task)
        if ref is None:
            return []
        on = task.project in await settings_svc.merge_queues(conn)
        async with conn.execute(
            _ENTRIES + "WHERE e.project = ? AND e.pr = ? ORDER BY e.id DESC LIMIT 10",
            (task.project, ref.url),
        ) as cur:
            return [_entry(r, on=on) for r in await cur.fetchall()]


@router.post("/projects/{slug}/merge-queue/entries/{entry_id}/cancel")
async def cancel_entry(
    slug: str, entry_id: int, db: DbDep, caller: AdminDep
) -> MergeQueueEntry:
    """Take a waiting or running entry out of the queue. Its head enters again only by
    a retry; a new head of the pull request enters as usual."""
    async with db.write() as tx:
        await mq.cancel(tx, await _row(tx.conn, slug, entry_id), caller.actor)
        return await _read(tx, slug, entry_id)


@router.post("/projects/{slug}/merge-queue/entries/{entry_id}/retry")
async def retry_entry(
    slug: str, entry_id: int, db: DbDep, caller: AdminDep
) -> MergeQueueEntry:
    """Verify the head of a finished entry again, with the current base and checks.
    Returns the new entry; the old one keeps its verdict, cause and logs."""
    async with db.write() as tx:
        added = await mq.retry(tx, await _row(tx.conn, slug, entry_id), caller.actor)
        return await _read(tx, slug, added)


@router.post("/projects/{slug}/merge-queue/resume", status_code=204)
async def resume_merge_queue(slug: str, db: DbDep, caller: AdminDep) -> None:
    """Let a halted queue merge again. Look at why it halted first."""
    async with db.write() as tx:
        await knowledge.get_project(tx.conn, slug)
        await land.resume(tx, slug, caller.actor)


@router.put("/projects/{slug}/merge-queue/entries/{entry_id}/cause")
async def put_entry_cause(
    slug: str, entry_id: int, body: CauseWrite, db: DbDep, caller: AdminDep
) -> MergeQueueEntry:
    """Record why an entry was rejected, or take the recorded cause back with null."""
    async with db.write() as tx:
        row = await _row(tx.conn, slug, entry_id)
        await mq.set_cause(tx, row, body.cause, body.note, caller.actor)
        return await _read(tx, slug, entry_id)
