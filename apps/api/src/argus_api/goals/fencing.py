"""Server-side goal-turn fencing and bounded multi-dispatch enforcement
(docs/specs/goals.spec.md 3.4, 5).

Every work-creating or work-releasing route inspects `X-Argus-Goal-Cycle`:
- `create_task_draft`, `publish_task_drafts`, `run_routine`, `force_accept_task`
  are refused with `403 goal_turn_restricted`.
- `create_task` is capped at `MAX_DISPATCHES_PER_CYCLE` (5) per cycle,
  deduplicated by `(goal_id, cycle_id, digest)` across retries, fenced against
  paused/revised goals, and links optional `goal_criterion_ids` atomically.
- Any write made under a cycle marks it as spent, so it is never refunded.
- `retry_task` and `unblock_task` count toward that same per-cycle cap and are
  restricted to tasks already linked to the goal.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import aiosqlite
from argus_core.goals import (
    MAX_DISPATCHES_PER_CYCLE,
    GoalLinkProvenance,
    GoalMode,
    GoalState,
)

from argus_api.auth import Identity
from argus_api.db import Tx, ts
from argus_api.errors import ConflictError, ForbiddenError, ValidationFailedError
from argus_api.events import record

GOAL_CYCLE_TIMEOUT = timedelta(minutes=15)


@dataclass(frozen=True)
class LiveGoalCycle:
    cycle_id: str
    goal_id: str
    goal_project: str
    goal_version: int
    goal_revision: int
    agent_id: str
    dispatch_count: int
    dispatched_task_id: str | None
    dispatch_kind: str | None
    dispatch_digest: str | None


def refuse_restricted(goal_cycle: str | None, *, action: str) -> None:
    """Refuse work-creating/releasing actions that are disallowed in a goal turn."""
    if not goal_cycle:
        return
    raise ForbiddenError(
        f"{action} is not allowed during an automatic goal turn",
        code="goal_turn_restricted",
    )


async def _validate_criteria_exist(
    conn: aiosqlite.Connection, goal_id: str, criterion_ids: list[str]
) -> list[str]:
    cids = list(dict.fromkeys(criterion_ids))
    if not cids:
        return []
    marks = ",".join("?" * len(cids))
    async with conn.execute(
        f"SELECT id FROM goal_criteria WHERE goal_id = ? AND id IN ({marks})",  # noqa: S608
        [goal_id, *cids],
    ) as cur:
        found = {r["id"] for r in await cur.fetchall()}
    missing = sorted(set(cids) - found)
    if missing:
        raise ValidationFailedError(
            f"unknown criterion ids on goal {goal_id}: {', '.join(missing)}",
            code="unknown_criterion",
        )
    return cids


async def resolve_live_cycle(
    conn: aiosqlite.Connection,
    now: datetime,
    caller: Identity,
    goal_cycle: str | None,
    *,
    expected_goal_id: str | None = None,
) -> LiveGoalCycle | None:
    """Validate `X-Argus-Goal-Cycle` and re-check goal state and version.

    Returns None when no header is present. Raises 403/409 when a header is
    present but invalid, owned by another agent, or stale (paused/revised)."""
    if not goal_cycle:
        return None
    async with conn.execute(
        "SELECT c.id, c.goal_id, c.goal_version, c.goal_revision, c.agent_id,"
        " c.state AS cycle_state, c.dispatched_task_id, c.dispatch_kind,"
        " c.dispatch_digest, c.reserved_at,"
        " g.project AS goal_project, g.state AS goal_state, g.mode AS goal_mode,"
        " g.version AS current_version,"
        " (SELECT count(*) FROM goal_cycle_dispatches d WHERE d.cycle_id = c.id)"
        "   AS dispatch_count"
        " FROM goal_cycles c JOIN goals g ON g.id = c.goal_id"
        " WHERE c.id = ?",
        (goal_cycle,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise ConflictError(
            f"goal cycle not found: {goal_cycle}",
            code="stale_goal_cycle",
        )
    if caller.agent_id is not None and row["agent_id"] != caller.agent_id:
        raise ForbiddenError(
            "goal cycle belongs to another agent",
            code="goal_turn_restricted",
        )
    if expected_goal_id is not None and row["goal_id"] != expected_goal_id:
        raise ForbiddenError(
            "goal cycle is scoped to another goal",
            code="goal_turn_restricted",
        )
    if row["cycle_state"] not in ("reserved", "running"):
        raise ConflictError(
            f"goal cycle {goal_cycle} is {row['cycle_state']}",
            code="stale_goal_cycle",
        )
    if row["reserved_at"] <= ts(now - GOAL_CYCLE_TIMEOUT):
        raise ConflictError(
            f"goal cycle {goal_cycle} expired",
            code="stale_goal_cycle",
        )
    if row["goal_state"] != GoalState.ACTIVE or row["goal_mode"] != GoalMode.AUTOMATIC:
        raise ConflictError(
            f"goal {row['goal_id']} is no longer active automatic ({row['goal_state']})",
            code="stale_goal_cycle",
        )
    if row["current_version"] != row["goal_version"]:
        raise ConflictError(
            f"goal {row['goal_id']} changed since this cycle started"
            f" (version {row['current_version']} != {row['goal_version']})",
            code="stale_goal_cycle",
        )
    # Include legacy rows that populated dispatched_task_id before 0113.
    dispatch_count = int(row["dispatch_count"] or 0)
    if dispatch_count == 0 and row["dispatched_task_id"] is not None:
        dispatch_count = 1
    return LiveGoalCycle(
        cycle_id=row["id"],
        goal_id=row["goal_id"],
        goal_project=row["goal_project"],
        goal_version=row["goal_version"],
        goal_revision=row["goal_revision"],
        agent_id=row["agent_id"],
        dispatch_count=dispatch_count,
        dispatched_task_id=row["dispatched_task_id"],
        dispatch_kind=row["dispatch_kind"],
        dispatch_digest=row["dispatch_digest"],
    )


async def check_create_dispatch(
    conn: aiosqlite.Connection,
    now: datetime,
    caller: Identity,
    goal_cycle: str | None,
    *,
    project: str | None,
    digest: str,
    goal_id: str | None = None,
    criterion_ids: list[str] | None = None,
) -> tuple[LiveGoalCycle | None, str | None, list[str]]:
    """Check `create_task` during a goal turn.

    Returns `(live_cycle, dedup_task_id, validated_criterion_ids)`. If
    `dedup_task_id` is not None, the caller is retrying an already-created
    `(goal_id, cycle_id, digest)` task and should receive that task."""
    cycle = await resolve_live_cycle(
        conn, now, caller, goal_cycle, expected_goal_id=goal_id
    )
    if cycle is None:
        return None, None, []
    if project is not None and project != cycle.goal_project:
        raise ForbiddenError(
            f"goal turn may only create tasks in project '{cycle.goal_project}'",
            code="goal_turn_restricted",
        )
    # Check deduplication before enforcing the cap so retries succeed even at cap.
    async with conn.execute(
        "SELECT task_id FROM goal_cycle_dispatches"
        " WHERE cycle_id = ? AND dispatch_kind = 'create_task' AND dispatch_digest = ?",
        (cycle.cycle_id, digest),
    ) as cur:
        dup = await cur.fetchone()
    if dup is not None:
        return cycle, dup["task_id"], []
    if (
        cycle.dispatched_task_id is not None
        and cycle.dispatch_kind == "create_task"
        and cycle.dispatch_digest == digest
    ):
        return cycle, cycle.dispatched_task_id, []
    if cycle.dispatch_count >= MAX_DISPATCHES_PER_CYCLE:
        raise ConflictError(
            f"this goal cycle has reached its dispatch cap ({MAX_DISPATCHES_PER_CYCLE} per cycle)",
            code="goal_dispatch_limit",
        )
    cids = await _validate_criteria_exist(conn, cycle.goal_id, criterion_ids or [])
    return cycle, None, cids


async def record_create_dispatch(
    tx: Tx,
    cycle: LiveGoalCycle,
    task_id: str,
    digest: str,
    actor: str,
    *,
    criterion_ids: list[str] | None = None,
) -> None:
    """Record a cycle's dispatched task and auto-link it as `launched_by_goal`
    along with any targeted `criterion_ids`."""
    async with tx.conn.execute(
        "SELECT count(*) FROM goal_cycle_dispatches WHERE cycle_id = ?",
        (cycle.cycle_id,),
    ) as cur:
        row = await cur.fetchone()
    count = int(row[0]) if row else 0
    if count >= MAX_DISPATCHES_PER_CYCLE:
        raise ConflictError(
            f"this goal cycle has reached its dispatch cap ({MAX_DISPATCHES_PER_CYCLE} per cycle)",
            code="goal_dispatch_limit",
        )
    now = ts(tx.now)
    await tx.conn.execute(
        "INSERT INTO goal_cycle_dispatches"
        " (cycle_id, goal_id, task_id, dispatch_kind, dispatch_digest, created_at)"
        " VALUES (?, ?, ?, 'create_task', ?, ?)",
        (cycle.cycle_id, cycle.goal_id, task_id, digest, now),
    )
    await tx.conn.execute(
        "UPDATE goal_cycles"
        " SET had_model_spend = 1,"
        "     dispatched_task_id = coalesce(dispatched_task_id, ?),"
        "     dispatch_kind = coalesce(dispatch_kind, 'create_task'),"
        "     dispatch_digest = coalesce(dispatch_digest, ?)"
        " WHERE id = ?",
        (task_id, digest, cycle.cycle_id),
    )
    await tx.conn.execute(
        "INSERT OR IGNORE INTO goal_task_links"
        " (goal_id, task_id, provenance, linked_by, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            cycle.goal_id,
            task_id,
            GoalLinkProvenance.LAUNCHED_BY_GOAL,
            actor,
            now,
        ),
    )
    cids = list(dict.fromkeys(criterion_ids or []))
    for cid in cids:
        await tx.conn.execute(
            "INSERT OR IGNORE INTO goal_task_criteria (goal_id, task_id, criterion_id)"
            " VALUES (?, ?, ?)",
            (cycle.goal_id, task_id, cid),
        )
    await record(
        tx,
        actor,
        "goal",
        cycle.goal_id,
        "goal.task_linked",
        {
            "task_id": task_id,
            "provenance": GoalLinkProvenance.LAUNCHED_BY_GOAL,
            "criterion_ids": cids,
            "cycle_id": cycle.cycle_id,
            "revision": cycle.goal_revision,
        },
    )


async def check_and_record_release_dispatch(
    tx: Tx,
    caller: Identity,
    goal_cycle: str | None,
    *,
    task_id: str,
    kind: str,
) -> LiveGoalCycle | None:
    """Enforce per-cycle dispatch cap and goal-link restriction for `retry_task`
    and `unblock_task` during a goal turn."""
    cycle = await resolve_live_cycle(tx.conn, tx.now, caller, goal_cycle)
    if cycle is None:
        return None
    async with tx.conn.execute(
        "SELECT 1 FROM goal_task_links WHERE goal_id = ? AND task_id = ?",
        (cycle.goal_id, task_id),
    ) as cur:
        if await cur.fetchone() is None:
            raise ForbiddenError(
                f"{kind} during a goal turn is restricted to tasks already linked to the goal",
                code="goal_turn_restricted",
            )
    async with tx.conn.execute(
        "SELECT count(*) FROM goal_cycle_dispatches WHERE cycle_id = ?",
        (cycle.cycle_id,),
    ) as cur:
        row = await cur.fetchone()
    count = int(row[0]) if row else 0
    if count >= MAX_DISPATCHES_PER_CYCLE:
        raise ConflictError(
            f"this goal cycle has reached its dispatch cap ({MAX_DISPATCHES_PER_CYCLE} per cycle)",
            code="goal_dispatch_limit",
        )
    now = ts(tx.now)
    await tx.conn.execute(
        "INSERT INTO goal_cycle_dispatches"
        " (cycle_id, goal_id, task_id, dispatch_kind, dispatch_digest, created_at)"
        " VALUES (?, ?, ?, ?, NULL, ?)",
        (cycle.cycle_id, cycle.goal_id, task_id, kind, now),
    )
    await tx.conn.execute(
        "UPDATE goal_cycles"
        " SET had_model_spend = 1,"
        "     dispatched_task_id = coalesce(dispatched_task_id, ?),"
        "     dispatch_kind = coalesce(dispatch_kind, ?)"
        " WHERE id = ?",
        (task_id, kind, cycle.cycle_id),
    )
    return cycle
