"""The native session a prior attempt leaves for the next claim (quota resume /
session continuity)."""

import json
from typing import Literal

import aiosqlite
from argus_core.accounts import NativeSessionReport
from argus_core.tasks import QuotaResume
from pydantic import BaseModel, Field

from argus_api.db import Tx
from argus_api.events import record
from argus_api.tasks import service

ResumeCause = Literal[
    "quota",
    "session_lost",
    "agent_ended",
    "released",
    "review_rejected",
    "auth_expired",
]

# Causes that may offer a native session on the next same-node Claude claim
# (session-continuity.spec.md 3.4). Never after worker_fail / overflow / OOM /
# stalled / timeout.
ELIGIBLE_CAUSES = frozenset(
    {
        "quota",
        "session_lost",
        "agent_ended",
        "released",
        "review_rejected",
        "auth_expired",
    }
)


class QuotaResumeTaken(BaseModel):
    attempt: int
    outcome: Literal["resumed", "fallback"]
    reason: str | None = Field(default=None, max_length=200)
    """Why the channel started a fresh session (`fallback` only)."""


async def record_session(
    tx: Tx,
    agent_id: str,
    task_id: str,
    attempt: int,
    report: NativeSessionReport,
    cause: ResumeCause | None = None,
) -> None:
    """Keep the attempt's native session. First write wins for the session
    identity (`session_id`/`engine`/`node`); a later ending may set `cause` on
    an existing row so a heartbeat report does not lock the wrong cause."""
    payload = {**report.model_dump(), "node": agent_id}
    if cause is not None:
        payload["cause"] = cause
    cur = await tx.conn.execute(
        "UPDATE task_attempts SET native_session = ? WHERE task_id = ? AND attempt = ?"
        " AND native_session IS NULL",
        (json.dumps(payload), task_id, attempt),
    )
    if cur.rowcount or cause is None:
        return
    async with tx.conn.execute(
        "SELECT native_session FROM task_attempts WHERE task_id = ? AND attempt = ?",
        (task_id, attempt),
    ) as cur:
        row = await cur.fetchone()
    if row is None or row["native_session"] is None:
        return
    existing = json.loads(row["native_session"])
    if existing.get("cause") == cause:
        return
    existing["cause"] = cause
    await tx.conn.execute(
        "UPDATE task_attempts SET native_session = ? WHERE task_id = ? AND attempt = ?",
        (json.dumps(existing), task_id, attempt),
    )


async def set_cause(
    tx: Tx, task_id: str, attempt: int, cause: ResumeCause
) -> None:
    """Stamp an ending cause onto an existing native_session row (heartbeat may
    have stored the identity first). No-op when none is stored."""
    async with tx.conn.execute(
        "SELECT native_session FROM task_attempts WHERE task_id = ? AND attempt = ?",
        (task_id, attempt),
    ) as cur:
        row = await cur.fetchone()
    if row is None or row["native_session"] is None:
        return
    existing = json.loads(row["native_session"])
    if existing.get("cause") == cause:
        return
    existing["cause"] = cause
    await tx.conn.execute(
        "UPDATE task_attempts SET native_session = ? WHERE task_id = ? AND attempt = ?",
        (json.dumps(existing), task_id, attempt),
    )


async def offered(
    conn: aiosqlite.Connection, task_id: str, attempt: int
) -> QuotaResume | None:
    """The session of the attempt just before `attempt`, if it left an eligible
    native session and no attempt has taken it yet."""
    async with conn.execute(
        "SELECT attempt, native_session FROM task_attempts WHERE task_id = ?"
        " AND native_session_used_by IS NULL AND id = ("
        " SELECT max(id) FROM task_attempts WHERE task_id = ? AND id < ("
        "  SELECT max(id) FROM task_attempts WHERE task_id = ? AND attempt = ?))",
        (task_id, task_id, task_id, attempt),
    ) as cur:
        row = await cur.fetchone()
    if row is None or row["native_session"] is None:
        return None
    data = json.loads(row["native_session"])
    # Heartbeat may store the session identity with no cause yet. A missing or
    # ineligible cause must not offer a resume (session continuity 3.4): never
    # after worker_fail, stall, timeout, lease expiry or OOM.
    cause = data.get("cause")
    if cause not in ELIGIBLE_CAUSES:
        return None
    data["cause"] = cause
    return QuotaResume(from_attempt=row["attempt"], **data)


async def take(tx: Tx, agent_id: str, task_id: str, body: QuotaResumeTaken) -> bool:
    """The channel's decision for the offered session. True only the first time: the
    caller sends its one operator message on True, so a retry never sends twice."""
    attempt = body.attempt
    await service.check_lease(tx, task_id, attempt, agent_id)
    cur = await tx.conn.execute(
        "UPDATE task_attempts SET native_session_used_by = ? WHERE task_id = ?"
        " AND native_session IS NOT NULL AND native_session_used_by IS NULL"
        " AND id = (SELECT max(id) FROM task_attempts WHERE task_id = ? AND id < ("
        "  SELECT max(id) FROM task_attempts WHERE task_id = ? AND attempt = ?))",
        (attempt, task_id, task_id, task_id, attempt),
    )
    if cur.rowcount == 0:
        return False
    await record(
        tx,
        f"agent:{agent_id}",
        "task",
        task_id,
        "task.quota_resume",
        {
            "attempt": attempt,
            "outcome": body.outcome,
            **({"reason": body.reason} if body.reason else {}),
        },
    )
    return True
