"""Server-side goal-turn fencing and single-dispatch enforcement
(docs/specs/goals.spec.md 3.4, 5).

Every work-creating or work-releasing route inspects `X-Argus-Goal-Cycle`:
- `create_task_draft`, `publish_task_drafts`, `run_routine`, `force_accept_task`
  are refused with `403 goal_turn_restricted`.
- `create_task` is capped at 1 per cycle, deduplicated by `(goal_id, cycle_id)`
  across retries, and fenced against paused/revised goals.
- `retry_task` and `unblock_task` count toward that same 1-per-cycle cap and are
  restricted to tasks already linked to the goal.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import aiosqlite
from argus_core.goals import GoalLinkProvenance, GoalMode, GoalState

from argus_api.auth import Identity
from argus_api.db import Tx, ts
from argus_api.errors import ConflictError, ForbiddenError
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
        " g.version AS current_version"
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
    return LiveGoalCycle(
        cycle_id=row["id"],
        goal_id=row["goal_id"],
        goal_project=row["goal_project"],
        goal_version=row["goal_version"],
        goal_revision=row["goal_revision"],
        agent_id=row["agent_id"],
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
) -> tuple[LiveGoalCycle | None, str | None]:
    """Check `create_task` during a goal turn.

    Returns `(live_cycle, dedup_task_id)`. If `dedup_task_id` is not None, the
    caller is retrying the exact same `(goal_id, cycle_id)` creation and should
    receive the already-created task."""
    cycle = await resolve_live_cycle(conn, now, caller, goal_cycle)
    if cycle is None:
        return None, None
    if project is not None and project != cycle.goal_project:
        raise ForbiddenError(
            f"goal turn may only create tasks in project '{cycle.goal_project}'",
            code="goal_turn_restricted",
        )
    if cycle.dispatched_task_id is not None:
        if cycle.dispatch_kind == "create_task" and cycle.dispatch_digest == digest:
            return cycle, cycle.dispatched_task_id
        raise ConflictError(
            "this goal cycle has already dispatched a task (cap is 1 per cycle)",
            code="goal_dispatch_limit",
        )
    return cycle, None


async def record_create_dispatch(
    tx: Tx,
    cycle: LiveGoalCycle,
    task_id: str,
    digest: str,
    actor: str,
) -> None:
    """Record the cycle's dispatched task and auto-link it as `launched_by_goal`."""
    cur = await tx.conn.execute(
        "UPDATE goal_cycles SET dispatched_task_id = ?, dispatch_kind = 'create_task',"
        " dispatch_digest = ? WHERE id = ? AND dispatched_task_id IS NULL",
        (task_id, digest, cycle.cycle_id),
    )
    if cur.rowcount != 1:
        raise ConflictError(
            "this goal cycle has already dispatched a task (cap is 1 per cycle)",
            code="goal_dispatch_limit",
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
            ts(tx.now),
        ),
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
    """Enforce single-dispatch cap and goal-link restriction for `retry_task`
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
    if cycle.dispatched_task_id is not None:
        raise ConflictError(
            "this goal cycle has already dispatched or released a task (cap is 1 per cycle)",
            code="goal_dispatch_limit",
        )
    cur = await tx.conn.execute(
        "UPDATE goal_cycles SET dispatched_task_id = ?, dispatch_kind = ?"
        " WHERE id = ? AND dispatched_task_id IS NULL",
        (task_id, kind, cycle.cycle_id),
    )
    if cur.rowcount != 1:
        raise ConflictError(
            "this goal cycle has already dispatched or released a task (cap is 1 per cycle)",
            code="goal_dispatch_limit",
        )
    return cycle
