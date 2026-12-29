"""Pause a claimed attempt in place (session-continuity.spec.md 3.2).

`pause_reason` (`ask` or `quota`) holds the claim without ending the attempt.
Orthogonal to `paused_disk_at`. Cleared on resume or on every attempt-ending
transition.
"""

from datetime import datetime, timedelta
from typing import Literal

import aiosqlite
from argus_core.tasks import Task
from pydantic import BaseModel

from argus_api.db import Tx, ts
from argus_api.errors import ConflictError
from argus_api.events import record
from argus_api.tasks import steers
from argus_api.tasks.leases import PausedLease, _owned
from argus_api.tasks.reads import get_task

PauseReason = Literal["ask", "quota"]


class PauseResult(BaseModel):
    """What /ask, /fail and /exhausted return when the claim stays held."""

    paused: bool = True
    pause_reason: PauseReason
    task: Task


async def set_pause(
    tx: Tx,
    agent_id: str,
    task_id: str,
    attempt: int,
    reason: PauseReason,
    *,
    account_id: str | None = None,
    decision_id: str | None = None,
) -> Task:
    """Flag the current claim as paused in place. Leaves state, assignee and
    attempt unchanged. Idempotent for the same reason and account/decision;
    409 `already_paused` when a different pause is already set."""
    row = await _owned(tx, task_id, attempt, agent_id)
    if reason == "quota" and not account_id:
        raise ConflictError(
            "quota pause needs pause_account_id", code="account_required"
        )
    if row["pause_reason"] is not None:
        same = row["pause_reason"] == reason and (
            (reason == "quota" and row["pause_account_id"] == account_id)
            or (
                reason == "ask"
                and (
                    decision_id is None
                    or row["pause_decision_id"] is None
                    or row["pause_decision_id"] == decision_id
                )
            )
        )
        if same:
            return await get_task(tx.conn, task_id)
        raise ConflictError(
            f"task {task_id} is already paused ({row['pause_reason']})",
            code="already_paused",
        )
    await tx.conn.execute(
        "UPDATE tasks SET pause_reason = ?, paused_at = ?, pause_account_id = ?,"
        " pause_decision_id = ?, updated_at = ? WHERE id = ?",
        (
            reason,
            ts(tx.now),
            account_id if reason == "quota" else None,
            decision_id if reason == "ask" else None,
            ts(tx.now),
            task_id,
        ),
    )
    data: dict[str, object] = {"attempt": attempt, "pause_reason": reason}
    if decision_id is not None:
        data["decision_id"] = decision_id
    if account_id is not None:
        data["account_id"] = account_id
    await record(tx, f"agent:{agent_id}", "task", task_id, "task.paused", data)
    return await get_task(tx.conn, task_id)


async def clear_pause(
    tx: Tx,
    task_id: str,
    *,
    cleared_by: str,
    steer_message: str | None = None,
    actor: str = "system",
) -> Task | None:
    """Clear `pause_reason` on a still-claimed task: shift `timeout_at` by the
    hold duration, restart the quiet clock, and optionally enqueue an internal
    resume steer. Returns the task, or None when it was not paused or no longer
    claimed."""
    async with tx.conn.execute(
        "SELECT * FROM tasks WHERE id = ? AND state = 'claimed'"
        " AND pause_reason IS NOT NULL",
        (task_id,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    return await _clear_row(
        tx, row, cleared_by=cleared_by, steer_message=steer_message, actor=actor
    )


async def clear_quota_pauses(
    tx: Tx, account_id: str, *, cleared_by: str = "account_available"
) -> list[str]:
    """Wake every claim paused on this exhausted account."""
    async with tx.conn.execute(
        "SELECT * FROM tasks WHERE state = 'claimed' AND pause_reason = 'quota'"
        " AND pause_account_id = ? ORDER BY id",
        (account_id,),
    ) as cur:
        rows = await cur.fetchall()
    woken: list[str] = []
    for row in rows:
        await _clear_row(
            tx,
            row,
            cleared_by=cleared_by,
            steer_message=(
                f"Provider quota for account `{await _account_name(tx.conn, account_id)}`"
                " has cleared. Continue from where you stopped."
            ),
            actor="system",
        )
        woken.append(row["id"])
    return woken


async def renew_paused(tx: Tx) -> list[PausedLease]:
    """Extend still-valid leases for claims with `pause_reason` (safety net,
    matching `renew_paused_disk`). Already-expired leases are never revived."""
    async with tx.conn.execute(
        "SELECT id, attempt, lease_ttl_s FROM tasks WHERE state = 'claimed'"
        " AND pause_reason IS NOT NULL AND lease_expires_at > ? ORDER BY id",
        (ts(tx.now),),
    ) as cur:
        rows = await cur.fetchall()
    renewed: list[PausedLease] = []
    for row in rows:
        deadline = tx.now + timedelta(seconds=row["lease_ttl_s"])
        await tx.conn.execute(
            "UPDATE tasks SET lease_expires_at = ? WHERE id = ?",
            (ts(deadline), row["id"]),
        )
        renewed.append(PausedLease(row["id"], row["attempt"], deadline))
    return renewed


def shift_timeout(
    timeout_at: str | None, paused_at: str | None, now: datetime
) -> str | None:
    """Advance `timeout_at` by the pause hold so a long hold never expires on the
    next reaper pass after resume."""
    if timeout_at is None or paused_at is None:
        return timeout_at
    held = now - datetime.fromisoformat(paused_at)
    return ts(datetime.fromisoformat(timeout_at) + held)


async def _clear_row(
    tx: Tx,
    row: aiosqlite.Row,
    *,
    cleared_by: str,
    steer_message: str | None,
    actor: str,
) -> Task:
    reason = row["pause_reason"]
    timeout_at = shift_timeout(row["timeout_at"], row["paused_at"], tx.now)
    await tx.conn.execute(
        "UPDATE tasks SET pause_reason = NULL, paused_at = NULL,"
        " pause_account_id = NULL, pause_decision_id = NULL,"
        " quiet_at = NULL, activity_at = ?,"
        " timeout_at = ?, updated_at = ? WHERE id = ?",
        (ts(tx.now), timeout_at, ts(tx.now), row["id"]),
    )
    await record(
        tx,
        actor,
        "task",
        row["id"],
        "task.resumed",
        {"attempt": row["attempt"], "pause_reason": reason, "cleared_by": cleared_by},
    )
    if steer_message is not None:
        await steers.create_internal(
            tx,
            row["id"],
            steer_message,
            resumes=reason,
            actor=actor,
            attempt=row["attempt"],
        )
    return await get_task(tx.conn, row["id"])


async def _account_name(conn: aiosqlite.Connection, account_id: str) -> str:
    async with conn.execute(
        "SELECT name FROM accounts WHERE id = ?", (account_id,)
    ) as cur:
        row = await cur.fetchone()
    return row["name"] if row else account_id
