"""Operator steers for the attempt a worker holds (task steering spec)."""

import json
from datetime import datetime
from typing import Literal
from uuid import uuid4

import aiosqlite
from pydantic import BaseModel, Field, field_validator

from argus_api.db import Tx, ts
from argus_api.errors import ConflictError, NotFoundError, RateLimitedError
from argus_api.events import record

MAX_MESSAGE = 4000
MAX_PENDING = 10
MIN_INTERVAL_S = 1
PREVIEW_CHARS = 200

# `unknown`: a heartbeat carried it, no ack came back, and the attempt ended. The
# channel may have injected it; it is terminal and never sent again (3.3).
SteerState = Literal["pending", "delivered", "cancelled", "expired", "unknown"]


class SteerCreate(BaseModel):
    message: str

    @field_validator("message")
    @classmethod
    def _trimmed(cls, value: str) -> str:
        value = value.strip()
        if not 1 <= len(value) <= MAX_MESSAGE:
            raise ValueError(f"message must be 1 to {MAX_MESSAGE} characters")
        return value


class Steer(BaseModel):
    id: str
    attempt: int
    message: str
    actor: str
    state: SteerState
    created_at: datetime
    dispatched_at: datetime | None = None
    delivered_at: datetime | None = None
    closed_at: datetime | None = None


class SteerNotice(BaseModel):
    """What a heartbeat hands the assignee: the text, not the lifecycle."""

    id: str
    task_id: str
    attempt: int
    message: str
    actor: str
    created_at: datetime
    # The pause this steer ends (session continuity 3.2); null when it ends none.
    resumes: str | None = None


class SteerPage(BaseModel):
    attempt: int
    items: list[Steer] = Field(default_factory=list)


def accepts(runtime_json: str | None) -> bool:
    """True when the agent's last heartbeat reported the `steer` feature."""
    if not runtime_json:
        return False
    try:
        data = json.loads(runtime_json)
    except json.JSONDecodeError:
        return False
    features = data.get("features") if isinstance(data, dict) else None
    return isinstance(features, list) and "steer" in features


async def create(tx: Tx, task_id: str, message: str, actor: str) -> Steer:
    """Bind a steer to the claimed attempt. One write, no network."""
    row = await _task(tx.conn, task_id)
    if row["state"] != "claimed" or not row["assignee_agent_id"]:
        raise ConflictError(f"task is {row['state']}, not claimed", code="not_claimed")
    async with tx.conn.execute(
        "SELECT runtime FROM agents WHERE id = ?", (row["assignee_agent_id"],)
    ) as cur:
        agent = await cur.fetchone()
    if agent is None or not accepts(agent["runtime"]):
        raise ConflictError(
            "the assignee does not accept steers", code="steer_unsupported"
        )
    attempt = row["attempt"]
    async with tx.conn.execute(
        "SELECT count(*) FROM task_steers"
        " WHERE task_id = ? AND attempt = ? AND state = 'pending'",
        (task_id, attempt),
    ) as cur:
        counted = await cur.fetchone()
    assert counted is not None
    pending = counted[0]
    if pending >= MAX_PENDING:
        raise ConflictError(
            f"attempt {attempt} already has {MAX_PENDING} pending steers",
            code="too_many_pending",
        )
    async with tx.conn.execute(
        "SELECT created_at FROM task_steers WHERE task_id = ?"
        " ORDER BY created_at DESC LIMIT 1",
        (task_id,),
    ) as cur:
        last = await cur.fetchone()
    if last is not None:
        wait = (
            MIN_INTERVAL_S
            - (tx.now - datetime.fromisoformat(last["created_at"])).total_seconds()
        )
        if wait > 0:
            raise RateLimitedError(
                f"at most one steer per {MIN_INTERVAL_S:g} s; retry in {wait:.1f} s"
            )
    return await _insert(tx, row, message, actor, attempt)


async def create_internal(
    tx: Tx,
    task_id: str,
    message: str,
    *,
    resumes: str,
    actor: str = "system",
    attempt: int | None = None,
) -> Steer:
    """Server-authored resume steer (session continuity 3.2): bypasses ManagerDep,
    the 10-pending cap and the 1/s rate limit so a busy steer queue cannot block
    waking a paused attempt. The claim must still be claimed and steer-capable."""
    row = await _task(tx.conn, task_id)
    if row["state"] != "claimed" or not row["assignee_agent_id"]:
        raise ConflictError(f"task is {row['state']}, not claimed", code="not_claimed")
    if attempt is not None and attempt != row["attempt"]:
        raise ConflictError(
            f"task {task_id} is at attempt {row['attempt']}, not {attempt}",
            code="stale_attempt",
        )
    async with tx.conn.execute(
        "SELECT runtime FROM agents WHERE id = ?", (row["assignee_agent_id"],)
    ) as cur:
        agent = await cur.fetchone()
    if agent is None or not accepts(agent["runtime"]):
        raise ConflictError(
            "the assignee does not accept steers", code="steer_unsupported"
        )
    trimmed = message.strip()
    if not 1 <= len(trimmed) <= MAX_MESSAGE:
        raise ConflictError(
            f"message must be 1 to {MAX_MESSAGE} characters", code="bad_message"
        )
    return await _insert(tx, row, trimmed, actor, row["attempt"], resumes=resumes)


async def _insert(
    tx: Tx,
    row: aiosqlite.Row,
    message: str,
    actor: str,
    attempt: int,
    *,
    resumes: str | None = None,
) -> Steer:
    steer_id = str(uuid4())
    created = ts(tx.now)
    await tx.conn.execute(
        "INSERT INTO task_steers"
        " (id, task_id, attempt, agent_id, message, actor, state, created_at,"
        " resumes)"
        " VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (
            steer_id,
            row["id"],
            attempt,
            row["assignee_agent_id"],
            message,
            actor,
            created,
            resumes,
        ),
    )
    await record(
        tx,
        actor,
        "task",
        row["id"],
        "task.steered",
        {
            "steer_id": steer_id,
            "attempt": attempt,
            "chars": len(message),
            "preview": message[:PREVIEW_CHARS],
            **({"internal": True} if resumes else {}),
        },
    )
    return Steer(
        id=steer_id,
        attempt=attempt,
        message=message,
        actor=actor,
        state="pending",
        created_at=tx.now,
    )


async def cancel(tx: Tx, task_id: str, steer_id: str, actor: str) -> None:
    """Drop a pending steer. Delivered text cannot be taken back."""
    await _task(tx.conn, task_id)
    row = await _steer_row(tx.conn, task_id, steer_id)
    if row["state"] != "pending":
        raise ConflictError(f"steer is {row['state']}, not pending", code="not_pending")
    await tx.conn.execute(
        "UPDATE task_steers SET state = 'cancelled', closed_at = ? WHERE id = ?",
        (ts(tx.now), steer_id),
    )
    await record(
        tx,
        actor,
        "task",
        task_id,
        "task.steer_cancelled",
        {"steer_id": steer_id, "attempt": row["attempt"]},
    )


async def list_steers(
    conn: aiosqlite.Connection, task_id: str, attempt: int | None
) -> SteerPage:
    row = await _task(conn, task_id)
    chosen = row["attempt"] if attempt is None else attempt
    async with conn.execute(
        "SELECT * FROM task_steers WHERE task_id = ? AND attempt = ?"
        " ORDER BY created_at, id",
        (task_id, chosen),
    ) as cur:
        rows = await cur.fetchall()
    return SteerPage(attempt=chosen, items=[_steer(r) for r in rows])


async def acknowledge(tx: Tx, agent_id: str, steer_ids: list[str]) -> None:
    """Mark injected steers delivered. Unknown or already-closed ids are ignored,
    and so is a steer for a lease this agent does not still hold."""
    seen: set[str] = set()
    for steer_id in steer_ids:
        if steer_id in seen:
            continue
        seen.add(steer_id)
        async with tx.conn.execute(
            "SELECT s.* FROM task_steers s JOIN tasks t ON t.id = s.task_id"
            " WHERE s.id = ? AND s.state = 'pending' AND s.agent_id = ?"
            " AND t.state = 'claimed' AND t.assignee_agent_id = ?"
            " AND t.attempt = s.attempt AND t.lease_expires_at > ?",
            (steer_id, agent_id, agent_id, ts(tx.now)),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            continue
        await tx.conn.execute(
            "UPDATE task_steers SET state = 'delivered', delivered_at = ? WHERE id = ?",
            (ts(tx.now), steer_id),
        )
        await record(
            tx,
            f"agent:{agent_id}",
            "task",
            row["task_id"],
            "task.steer_delivered",
            {"steer_id": steer_id, "attempt": row["attempt"]},
        )


async def pending_for(tx: Tx, leases: list[tuple[str, int]]) -> list[SteerNotice]:
    """Pending steers for leases renewed in this heartbeat, oldest first. The first
    heartbeat that carries a steer records `dispatched_at`, in its own transaction,
    so an answer lost on the way still leaves the dispatch on record (3.4)."""
    notices: list[SteerNotice] = []
    for task_id, attempt in leases:
        async with tx.conn.execute(
            "SELECT * FROM task_steers WHERE task_id = ? AND attempt = ?"
            " AND state = 'pending' ORDER BY created_at, id",
            (task_id, attempt),
        ) as cur:
            rows = await cur.fetchall()
        await tx.conn.execute(
            "UPDATE task_steers SET dispatched_at = ? WHERE task_id = ?"
            " AND attempt = ? AND state = 'pending' AND dispatched_at IS NULL",
            (ts(tx.now), task_id, attempt),
        )
        notices.extend(_notice(r) for r in rows)
    return notices


async def close_attempt(tx: Tx, task_id: str, attempt: int) -> int:
    """The attempt left `claimed`: close its pending steers (3.3). One never carried
    expires; one carried but not acknowledged becomes `unknown`, and the attempt
    keeps that count for the next one. Returns the count."""
    unknown = await _close(tx, "task_id = ? AND attempt = ?", (task_id, attempt))
    if unknown:
        # `attempt` restarts at 1 after a retry: the newest row is this attempt.
        await tx.conn.execute(
            "UPDATE task_attempts SET steer_unknown = steer_unknown + ?"
            " WHERE id = (SELECT max(id) FROM task_attempts"
            " WHERE task_id = ? AND attempt = ?)",
            (unknown, task_id, attempt),
        )
    return unknown


async def close_task(tx: Tx, task_id: str) -> None:
    """Close every pending steer left on the task (a retry starts clean)."""
    await _close(tx, "task_id = ?", (task_id,))


async def _close(tx: Tx, where: str, args: tuple[object, ...]) -> int:
    closed = ts(tx.now)
    cur = await tx.conn.execute(
        "UPDATE task_steers SET state = 'unknown', closed_at = ?"  # noqa: S608 - `where` is code-controlled
        f" WHERE {where} AND state = 'pending' AND dispatched_at IS NOT NULL",
        (closed, *args),
    )
    unknown = cur.rowcount
    await tx.conn.execute(
        "UPDATE task_steers SET state = 'expired', closed_at = ?"  # noqa: S608 - `where` is code-controlled
        f" WHERE {where} AND state = 'pending'",
        (closed, *args),
    )
    return unknown


async def previous_unknown(
    conn: aiosqlite.Connection, task_id: str, attempt: int
) -> int:
    """Steers left `unknown` by the attempt just before `attempt` of this task: the
    next attempt is warned they may have been applied (3.3). Older attempts and other
    tasks never count."""
    async with conn.execute(
        "SELECT steer_unknown FROM task_attempts WHERE task_id = ? AND id < ("
        " SELECT max(id) FROM task_attempts WHERE task_id = ? AND attempt = ?)"
        " ORDER BY id DESC LIMIT 1",
        (task_id, task_id, attempt),
    ) as cur:
        row = await cur.fetchone()
    return row[0] if row else 0


async def _task(conn: aiosqlite.Connection, task_id: str) -> aiosqlite.Row:
    async with conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"task not found: {task_id}")
    return row


async def _steer_row(
    conn: aiosqlite.Connection, task_id: str, steer_id: str
) -> aiosqlite.Row:
    async with conn.execute(
        "SELECT * FROM task_steers WHERE id = ? AND task_id = ?",
        (steer_id, task_id),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"steer not found: {steer_id}")
    return row


def _steer(row: aiosqlite.Row) -> Steer:
    return Steer(
        id=row["id"],
        attempt=row["attempt"],
        message=row["message"],
        actor=row["actor"],
        state=row["state"],
        created_at=datetime.fromisoformat(row["created_at"]),
        dispatched_at=_dt(row["dispatched_at"]),
        delivered_at=_dt(row["delivered_at"]),
        closed_at=_dt(row["closed_at"]),
    )


def _notice(row: aiosqlite.Row) -> SteerNotice:
    return SteerNotice(
        id=row["id"],
        task_id=row["task_id"],
        attempt=row["attempt"],
        message=row["message"],
        actor=row["actor"],
        created_at=datetime.fromisoformat(row["created_at"]),
        resumes=row["resumes"],
    )


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None
