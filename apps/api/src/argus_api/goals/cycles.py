"""Bounded automatic continuation for goals: pending assessments, durable cycle
reservations, claim/usage/finish, repeated-failure escalation and startup
recovery (docs/specs/goals.spec.md 3.4, 5)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import aiosqlite
from argus_core.conversations import TurnUsage
from argus_core.decisions import Audience, DecisionKind
from argus_core.goals import (
    AgentGoalClaim,
    AgentGoalCycleFinish,
    CriterionStatus,
    GoalAnsweredDecisionRef,
    GoalCycleState,
    GoalMode,
    GoalState,
)
from argus_core.tasks import TERMINAL, TaskState

from argus_api.accounts.pricing import load as load_prices
from argus_api.db import Tx, ts
from argus_api.decisions import store as decisions
from argus_api.disk_guard import DiskGuard
from argus_api.errors import ConflictError, ForbiddenError, NotFoundError
from argus_api.events import record
from argus_api.goals import criteria_review
from argus_api.goals.fencing import GOAL_CYCLE_TIMEOUT
from argus_api.orchestrator import SYSTEM_MARKER, agent_system_pool
from argus_api.settings import service as settings_service

MAX_TURNS_KEY = "orchestrator.max_concurrent_turns"
REPEATED_FAILURE_THRESHOLD = 2
PRE_SPEND_BACKOFF_S = (30, 120, 300)
MAX_PRE_SPEND_RETRIES = len(PRE_SPEND_BACKOFF_S)
_TERMINAL_STATE_VALUES = tuple(s.value for s in TERMINAL)


async def queue_assessment(
    tx: Tx,
    goal_id: str,
    reason: str,
    *,
    actor: str = "system",
    not_before: datetime | None = None,
    retry_count: int = 0,
) -> bool:
    """Persist a pending assessment for an active Automatic goal and emit an
    event so the in-process event bus wakes claimers and `wait_for_events`.
    Combines pending reasons into one row. Fresh events clear any retry backoff,
    and a retry (`not_before`) never delays an event that is already due."""
    async with tx.conn.execute(
        "SELECT state, mode, revision FROM goals WHERE id = ?", (goal_id,)
    ) as cur:
        row = await cur.fetchone()
    if (
        row is None
        or row["state"] != GoalState.ACTIVE
        or row["mode"] != GoalMode.AUTOMATIC
    ):
        return False
    now = ts(tx.now)
    nb_str = ts(not_before) if not_before is not None else None
    async with tx.conn.execute(
        "SELECT reasons_json, not_before FROM goal_pending_assessments"
        " WHERE goal_id = ?",
        (goal_id,),
    ) as cur:
        existing = await cur.fetchone()
    if existing is not None:
        reasons: list[str] = json.loads(existing["reasons_json"])
        if reason not in reasons:
            reasons.append(reason)
        if existing["not_before"] is None:
            nb_str = None
        await tx.conn.execute(
            "UPDATE goal_pending_assessments"
            " SET reasons_json = ?, updated_at = ?, not_before = ?, retry_count = ?"
            " WHERE goal_id = ?",
            (json.dumps(reasons), now, nb_str, retry_count, goal_id),
        )
    else:
        reasons = [reason]
        await tx.conn.execute(
            "INSERT INTO goal_pending_assessments"
            " (goal_id, reasons_json, queued_at, updated_at, not_before, retry_count)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (goal_id, json.dumps(reasons), now, now, nb_str, retry_count),
        )
    await record(
        tx,
        actor,
        "goal",
        goal_id,
        "goal.assessment_queued",
        {
            "reason": reason,
            "reasons": reasons,
            "revision": row["revision"],
            "not_before": nb_str,
        },
    )
    return True


async def clear_pending(tx: Tx, goal_id: str) -> None:
    await tx.conn.execute(
        "DELETE FROM goal_pending_assessments WHERE goal_id = ?", (goal_id,)
    )


async def clear_pending_if_handled(tx: Tx, goal_id: str, actor: str) -> None:
    """Clear a pending assessment when an orchestrator advances an active
    Automatic goal outside a live cycle. It stays when anyone else acted, or when
    no linked work or open decision is left to wake the goal again."""
    if not actor.startswith("agent:"):
        return
    if not any(await _has_work_or_blocker_to_wait_for(tx.conn, goal_id)):
        return
    live = ts(tx.now - GOAL_CYCLE_TIMEOUT)
    async with tx.conn.execute(
        "SELECT 1 FROM goal_cycles WHERE goal_id = ?"
        " AND state IN ('reserved', 'running') AND reserved_at > ? LIMIT 1",
        (goal_id, live),
    ) as cur:
        if await cur.fetchone() is not None:
            return
    await clear_pending(tx, goal_id)


async def live_goal_cycle_count(conn: aiosqlite.Connection, now: datetime) -> int:
    """Live goal cycles of the built-in orchestrator, which share
    `orchestrator.max_concurrent_turns` with its chat turns."""
    live = ts(now - GOAL_CYCLE_TIMEOUT)
    async with conn.execute(
        "SELECT count(*) FROM goal_cycles c"
        " JOIN agents a ON a.id = c.agent_id"
        " JOIN instances i ON i.id = a.instance_id"
        " JOIN pools p ON p.name = i.pool AND p.system = ?"
        " WHERE c.state IN ('reserved', 'running') AND c.reserved_at > ?",
        (SYSTEM_MARKER, live),
    ) as cur:
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def _turns_in_flight(
    conn: aiosqlite.Connection, now: datetime, agent_id: str
) -> int:
    """What counts against `agent_id`'s concurrency cap: chat turns and goal
    cycles for the built-in orchestrator, its own cycles for an external one."""
    if await agent_system_pool(conn, agent_id) == SYSTEM_MARKER:
        return await _live_chat_turn_count(conn, now) + await live_goal_cycle_count(
            conn, now
        )
    async with conn.execute(
        "SELECT count(*) FROM goal_cycles WHERE agent_id = ?"
        " AND state IN ('reserved', 'running') AND reserved_at > ?",
        (agent_id, ts(now - GOAL_CYCLE_TIMEOUT)),
    ) as cur:
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def _live_chat_turn_count(conn: aiosqlite.Connection, now: datetime) -> int:
    from argus_api.conversations.service import TURN_TIMEOUT

    live = ts(now - TURN_TIMEOUT)
    async with conn.execute(
        "SELECT count(DISTINCT d.conversation_id) FROM messages d"
        " JOIN conversations dc ON dc.id = d.conversation_id"
        " WHERE d.state = 'delivered' AND d.delivered_at > ? AND dc.kind = 'chat'",
        (live,),
    ) as cur:
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def _max_concurrent_turns(conn: aiosqlite.Connection, path: Path) -> int:
    return int(
        (
            await settings_service.get_setting(
                conn, path, settings_service.GLOBAL, MAX_TURNS_KEY
            )
        ).value
    )


async def _next_claimable_goal(
    conn: aiosqlite.Connection, now: datetime, path: Path, agent_id: str
) -> aiosqlite.Row | None:
    """Oldest pending assessment on an active Automatic goal that has no live
    cycle and no open human goal decision, respecting the agent's concurrency cap."""
    limit = await _max_concurrent_turns(conn, path)
    if await _turns_in_flight(conn, now, agent_id) >= limit:
        return None
    live = ts(now - GOAL_CYCLE_TIMEOUT)
    now_str = ts(now)
    async with conn.execute(
        "SELECT p.goal_id, p.reasons_json, g.version, g.revision,"
        " g.cycles_used, g.cycle_budget, g.title"
        " FROM goal_pending_assessments p"
        " JOIN goals g ON g.id = p.goal_id"
        " WHERE g.state = 'active' AND g.mode = 'automatic'"
        " AND (p.not_before IS NULL OR p.not_before <= ?)"
        " AND NOT EXISTS (SELECT 1 FROM goal_cycles c WHERE c.goal_id = g.id"
        "   AND c.state IN ('reserved', 'running') AND c.reserved_at > ?)"
        " AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.subject_type = 'goal'"
        "   AND d.subject_id = g.id AND d.state = 'open')"
        " ORDER BY p.queued_at, p.goal_id LIMIT 1",
        (now_str, live),
    ) as cur:
        return await cur.fetchone()


async def has_claimable_goal(
    conn: aiosqlite.Connection, now: datetime, path: Path, agent_id: str
) -> bool:
    """Read-only pre-check so idle polls do not take the writer lock. A stale
    cycle counts: the claim is what expires it."""
    from argus_api.conversations.service import daily_cap_reached

    async with conn.execute(
        "SELECT 1 FROM goal_cycles"
        " WHERE state IN ('reserved', 'running') AND reserved_at <= ? LIMIT 1",
        (ts(now - GOAL_CYCLE_TIMEOUT),),
    ) as cur:
        if await cur.fetchone() is not None:
            return True
    if await daily_cap_reached(conn, now, path):
        return False
    return await _next_claimable_goal(conn, now, path, agent_id) is not None


async def expire_stale_cycles(tx: Tx) -> None:
    """Release and requeue cycles that never spent model tokens and abort timed-out
    running cycles (goals spec 3.4 #4)."""
    cutoff = ts(tx.now - GOAL_CYCLE_TIMEOUT)
    async with tx.conn.execute(
        "SELECT id, goal_id, goal_version, had_model_spend FROM goal_cycles"
        " WHERE state IN ('reserved', 'running') AND reserved_at <= ?",
        (cutoff,),
    ) as cur:
        stale = list(await cur.fetchall())
    for row in stale:
        await _settle_interrupted_cycle(
            tx,
            cycle_id=row["id"],
            goal_id=row["goal_id"],
            goal_version=row["goal_version"],
            had_model_spend=bool(row["had_model_spend"]),
            reason="Goal cycle timed out after model spend",
        )


async def recover_interrupted_cycles(tx: Tx) -> None:
    """Run on process startup (goals spec 3.4 #4, 5): release reserved cycles
    that had no model spend, and abort+pause cycles interrupted after spend."""
    async with tx.conn.execute(
        "SELECT id, goal_id, goal_version, had_model_spend FROM goal_cycles"
        " WHERE state IN ('reserved', 'running')"
    ) as cur:
        rows = list(await cur.fetchall())
    for row in rows:
        await _settle_interrupted_cycle(
            tx,
            cycle_id=row["id"],
            goal_id=row["goal_id"],
            goal_version=row["goal_version"],
            had_model_spend=bool(row["had_model_spend"]),
            reason="Interrupted by Argus restart after model spend",
            retry_backoff=False,
        )


async def _settle_interrupted_cycle(
    tx: Tx,
    *,
    cycle_id: str,
    goal_id: str,
    goal_version: int,
    had_model_spend: bool,
    reason: str,
    retry_backoff: bool = True,
) -> None:
    now = ts(tx.now)
    if not had_model_spend:
        await tx.conn.execute(
            "UPDATE goal_cycles SET state = ?, outcome = 'aborted', finished_at = ?"
            " WHERE id = ?",
            (GoalCycleState.RELEASED, now, cycle_id),
        )
        await tx.conn.execute(
            "UPDATE goals SET cycles_used = max(0, cycles_used - 1), updated_at = ?"
            " WHERE id = ?",
            (now, goal_id),
        )
        await record(
            tx,
            "system",
            "goal",
            goal_id,
            "goal.cycle_released",
            {"cycle_id": cycle_id, "reason": "interrupted_before_model_step"},
        )
        if retry_backoff:
            await _retry_released_cycle(
                tx,
                cycle_id=cycle_id,
                goal_id=goal_id,
                goal_version=goal_version,
                summary="goal cycle timed out",
            )
        else:
            await queue_assessment(tx, goal_id, "recovered_after_restart")
        return
    await tx.conn.execute(
        "UPDATE goal_cycles SET state = ?, outcome = 'aborted', summary = ?, finished_at = ?"
        " WHERE id = ?",
        (GoalCycleState.ABORTED, reason, now, cycle_id),
    )
    await _pause_goal_internal(
        tx, goal_id, reason=reason, actor="system", expected_version=goal_version
    )


async def _retry_released_cycle(
    tx: Tx, *, cycle_id: str, goal_id: str, goal_version: int, summary: str
) -> None:
    """Requeue a released cycle's goal with backoff, or pause it past the cap."""
    consecutive = await _consecutive_released_cycles(tx.conn, goal_id, goal_version)
    if consecutive > MAX_PRE_SPEND_RETRIES:
        reason = (
            f"Paused after {consecutive} failed cycle starts"
            f" ({summary or 'orchestrator unavailable'})"
        )
        await _pause_goal_internal(
            tx,
            goal_id,
            reason=reason[:500],
            actor="system",
            expected_version=goal_version,
        )
        return
    # 0 when another write moved the cycle's goal on: retry at the first step.
    step = min(max(consecutive, 1), len(PRE_SPEND_BACKOFF_S)) - 1
    await queue_assessment(
        tx,
        goal_id,
        f"retry_after_abort:{cycle_id[:8]}",
        actor="system",
        not_before=tx.now + timedelta(seconds=PRE_SPEND_BACKOFF_S[step]),
        retry_count=consecutive,
    )


async def _pause_goal_internal(
    tx: Tx,
    goal_id: str,
    *,
    reason: str,
    actor: str,
    expected_version: int | None = None,
) -> None:
    async with tx.conn.execute(
        "SELECT state, version, revision FROM goals WHERE id = ?", (goal_id,)
    ) as cur:
        g = await cur.fetchone()
    if g is None or g["state"] != GoalState.ACTIVE:
        return
    if expected_version is not None and g["version"] != expected_version:
        return
    now = ts(tx.now)
    await tx.conn.execute(
        "UPDATE goals SET state = 'paused', pause_reason = ?, latest_change = ?,"
        " version = version + 1, updated_at = ? WHERE id = ?",
        (reason, f"Paused: {reason}", now, goal_id),
    )
    await clear_pending(tx, goal_id)
    await decisions.cancel_open(tx, "goal", goal_id)
    await record(
        tx,
        actor,
        "goal",
        goal_id,
        "goal.paused",
        {"reason": reason, "revision": g["revision"]},
    )


async def claim_next_goal(
    tx: Tx,
    *,
    agent_id: str,
    path: Path,
    disk_guard: DiskGuard | None = None,
) -> AgentGoalClaim | None:
    """Reserve one cycle for the oldest claimable pending goal assessment."""
    from argus_api.conversations.service import daily_cap_reached
    from argus_api.goals import service as goals_service

    if disk_guard is not None:
        disk_guard.require_admission()
    await expire_stale_cycles(tx)
    if await daily_cap_reached(tx.conn, tx.now, path):
        # Never burn a cycle when the daily budget is already exhausted.
        return None
    while True:
        candidate = await _next_claimable_goal(tx.conn, tx.now, path, agent_id)
        if candidate is None:
            return None
        goal_id = candidate["goal_id"]
        if candidate["cycles_used"] >= candidate["cycle_budget"]:
            reason = (
                f"Cycle budget exhausted ({candidate['cycles_used']}"
                f" of {candidate['cycle_budget']} cycles used)"
            )
            await _pause_goal_internal(tx, goal_id, reason=reason, actor="system")
            continue
        cycle_id = str(uuid4())
        cycle_number = int(candidate["cycles_used"]) + 1
        now = ts(tx.now)
        await tx.conn.execute(
            "INSERT INTO goal_cycles (id, goal_id, goal_version, goal_revision,"
            " cycle_number, agent_id, state, had_model_spend, reserved_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (
                cycle_id,
                goal_id,
                candidate["version"],
                candidate["revision"],
                cycle_number,
                agent_id,
                GoalCycleState.RESERVED,
                now,
            ),
        )
        await tx.conn.execute(
            "UPDATE goals SET cycles_used = ?, updated_at = ? WHERE id = ?",
            (cycle_number, now, goal_id),
        )
        await clear_pending(tx, goal_id)
        reasons: list[str] = json.loads(candidate["reasons_json"])
        await record(
            tx,
            f"orchestrator:{agent_id}",
            "goal",
            goal_id,
            "goal.cycle_started",
            {
                "cycle_id": cycle_id,
                "cycle_number": cycle_number,
                "cycle_budget": candidate["cycle_budget"],
                "reasons": reasons,
                "revision": candidate["revision"],
            },
        )
        detail = await goals_service.get_goal_detail(tx.conn, goal_id)
        answered = await _recent_answered_decisions(tx.conn, goal_id)
        return AgentGoalClaim(
            cycle_id=cycle_id,
            goal=detail,
            goal_version=candidate["version"],
            pending_reasons=reasons,
            answered_decisions=answered,
            cycle_number=cycle_number,
            cycle_budget=candidate["cycle_budget"],
        )


async def _recent_answered_decisions(
    conn: aiosqlite.Connection, goal_id: str, *, limit: int = 5
) -> list[GoalAnsweredDecisionRef]:
    async with conn.execute(
        "SELECT id, question, answer_choice, answer_text, decided_by, decided_at"
        " FROM decisions"
        " WHERE subject_type = 'goal' AND subject_id = ? AND state = 'answered'"
        " ORDER BY decided_at DESC, id DESC LIMIT ?",
        (goal_id, limit),
    ) as cur:
        rows = list(await cur.fetchall())
    return [
        GoalAnsweredDecisionRef(
            id=r["id"],
            question=r["question"],
            choice=r["answer_choice"],
            text=str(r["answer_text"] or ""),
            answered_by=r["decided_by"],
            answered_at=datetime.fromisoformat(r["decided_at"])
            if r["decided_at"]
            else None,
        )
        for r in rows
    ]


async def _consecutive_released_cycles(
    conn: aiosqlite.Connection, goal_id: str, goal_version: int
) -> int:
    async with conn.execute(
        "SELECT state FROM goal_cycles"
        " WHERE goal_id = ? AND goal_version = ?"
        " ORDER BY reserved_at DESC, id DESC LIMIT ?",
        (goal_id, goal_version, MAX_PRE_SPEND_RETRIES + 2),
    ) as cur:
        rows = list(await cur.fetchall())
    count = 0
    for r in rows:
        if r["state"] == GoalCycleState.RELEASED:
            count += 1
        else:
            break
    return count


async def _has_work_or_blocker_to_wait_for(
    conn: aiosqlite.Connection, goal_id: str
) -> tuple[bool, bool]:
    """Return `(has_non_terminal_tasks, has_open_goal_decision)`."""
    marks = ",".join("?" * len(_TERMINAL_STATE_VALUES))
    async with conn.execute(
        f"SELECT 1 FROM goal_task_links l JOIN tasks t ON t.id = l.task_id"  # noqa: S608
        f" WHERE l.goal_id = ? AND t.state NOT IN ({marks}) LIMIT 1",
        (goal_id, *_TERMINAL_STATE_VALUES),
    ) as cur:
        has_work = await cur.fetchone() is not None
    has_decision = bool(await decisions.open_ids(conn, "goal", goal_id))
    return has_work, has_decision


async def _answered_linked_task_decision(
    conn: aiosqlite.Connection, goal_id: str, actor: str, since: str
) -> bool:
    """Whether `actor` answered a decision of one of the goal's tasks since then:
    progress, whatever tool or transport it used (goals spec 3.4 #4)."""
    async with conn.execute(
        "SELECT 1 FROM decisions d JOIN goal_task_links l ON l.task_id = d.subject_id"
        " WHERE d.subject_type = 'task' AND l.goal_id = ? AND d.state = 'answered'"
        " AND d.decided_by = ? AND d.decided_at >= ? LIMIT 1",
        (goal_id, actor, since),
    ) as cur:
        return await cur.fetchone() is not None


async def record_goal_step_usage(
    tx: Tx,
    goal_id: str,
    cycle_id: str,
    usage: TurnUsage,
    pricing_file: Path | None,
    policy_path: Path,
) -> bool:
    """Record one model call's spend for a goal cycle and report whether the
    orchestrator's daily budget cap is reached."""
    from argus_api.conversations.service import daily_cap_reached

    async with tx.conn.execute(
        "SELECT id, goal_id, state FROM goal_cycles WHERE id = ? AND goal_id = ?",
        (cycle_id, goal_id),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"goal cycle not found: {cycle_id}")

    cost_usd = None
    measurement = "unknown"
    if usage.model and (
        usage.input_tokens is not None
        or usage.output_tokens is not None
        or usage.cached_input_tokens is not None
    ):
        priced = load_prices(pricing_file).cost(
            usage.model,
            usage.input_tokens,
            usage.output_tokens,
            usage.cached_input_tokens,
        )
        if priced is not None:
            cost_usd = priced
            measurement = "measured"
        else:
            measurement = "unpriced"

    await tx.conn.execute(
        "INSERT INTO goal_usage (goal_id, cycle_id, input_tokens, output_tokens,"
        " cost_usd, model, at, measurement) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            goal_id,
            cycle_id,
            usage.input_tokens,
            usage.output_tokens,
            cost_usd,
            usage.model,
            ts(tx.now),
            measurement,
        ),
    )
    await tx.conn.execute(
        "UPDATE goal_cycles SET state = ?, had_model_spend = 1 WHERE id = ?"
        " AND state IN ('reserved', 'running')",
        (GoalCycleState.RUNNING, cycle_id),
    )
    return await daily_cap_reached(tx.conn, tx.now, policy_path)


async def finish_goal_cycle(
    tx: Tx,
    goal_id: str,
    cycle_id: str,
    body: AgentGoalCycleFinish,
    agent_id: str,
) -> None:
    """Complete, release, or abort a reserved goal cycle and apply budget,
    no-progress, interruption and repeated-failure limits (goals spec 3.4 #4)."""
    async with tx.conn.execute(
        "SELECT * FROM goal_cycles WHERE id = ? AND goal_id = ?",
        (cycle_id, goal_id),
    ) as cur:
        cycle = await cur.fetchone()
    if cycle is None:
        raise NotFoundError(f"goal cycle not found: {cycle_id}")
    if cycle["agent_id"] != agent_id:
        raise ForbiddenError(
            f"goal cycle {cycle_id} was reserved by another agent",
            code="not_cycle_owner",
        )
    if cycle["state"] not in (GoalCycleState.RESERVED, GoalCycleState.RUNNING):
        raise ConflictError(
            f"goal cycle {cycle_id} is already {cycle['state']}",
            code="cycle_already_finished",
        )
    now = ts(tx.now)
    actor = f"orchestrator:{agent_id}"
    had_spend = bool(cycle["had_model_spend"]) or body.had_model_spend

    if body.outcome == "aborted" and not had_spend:
        await tx.conn.execute(
            "UPDATE goal_cycles SET state = ?, outcome = 'aborted', summary = ?,"
            " finished_at = ? WHERE id = ?",
            (GoalCycleState.RELEASED, body.summary or None, now, cycle_id),
        )
        await tx.conn.execute(
            "UPDATE goals SET cycles_used = max(0, cycles_used - 1), updated_at = ?"
            " WHERE id = ?",
            (now, goal_id),
        )
        await record(
            tx,
            actor,
            "goal",
            goal_id,
            "goal.cycle_released",
            {
                "cycle_id": cycle_id,
                "reason": body.pause_reason
                or body.summary
                or "aborted_before_model_step",
                "revision": cycle["goal_revision"],
            },
        )
        if body.pause_reason:
            await _pause_goal_internal(
                tx,
                goal_id,
                reason=body.pause_reason,
                actor=actor,
                expected_version=cycle["goal_version"],
            )
            return
        await _retry_released_cycle(
            tx,
            cycle_id=cycle_id,
            goal_id=goal_id,
            goal_version=int(cycle["goal_version"]),
            summary=body.summary,
        )
        return

    async with tx.conn.execute(
        "SELECT state, version, revision, cycles_used, cycle_budget FROM goals WHERE id = ?",
        (goal_id,),
    ) as cur:
        goal = await cur.fetchone()
    same_version = goal is not None and goal["version"] == cycle["goal_version"]

    effective_outcome = body.outcome
    should_pause_no_progress = False
    if (
        same_version
        and goal["state"] == GoalState.ACTIVE
        and body.no_progress
        and body.outcome not in ("paused", "aborted")
    ):
        has_work, has_decision = await _has_work_or_blocker_to_wait_for(
            tx.conn, goal_id
        )
        if has_decision:
            effective_outcome = "blocked"
        elif has_work:
            effective_outcome = "waiting"
        else:
            should_pause_no_progress = not await _answered_linked_task_decision(
                tx.conn, goal_id, f"agent:{agent_id}", cycle["reserved_at"]
            )

    final_state = (
        GoalCycleState.ABORTED
        if effective_outcome == "aborted"
        else GoalCycleState.COMPLETED
    )
    await tx.conn.execute(
        "UPDATE goal_cycles SET state = ?, had_model_spend = ?, outcome = ?,"
        " summary = ?, failure_criterion_id = ?, failure_class = ?, finished_at = ?"
        " WHERE id = ?",
        (
            final_state,
            int(had_spend),
            effective_outcome,
            body.summary or None,
            body.failure_criterion_id,
            body.failure_class,
            now,
            cycle_id,
        ),
    )

    if same_version and goal["state"] == GoalState.ACTIVE:
        if body.summary:
            await tx.conn.execute(
                "UPDATE goals SET next_action = ?, latest_change = ?, updated_at = ?"
                " WHERE id = ?",
                (
                    body.summary[:300],
                    f"Cycle {cycle['cycle_number']}: {body.summary[:240]}",
                    now,
                    goal_id,
                ),
            )
        # Check repeated unchanged failure before deciding whether to pause.
        if body.failure_criterion_id and body.failure_class:
            await _maybe_escalate_repeated_failure(
                tx,
                goal_id=goal_id,
                goal_revision=cycle["goal_revision"],
                criterion_id=body.failure_criterion_id,
                failure_class=body.failure_class,
                actor=actor,
            )

        if effective_outcome == "aborted":
            await _pause_goal_internal(
                tx,
                goal_id,
                reason=body.pause_reason
                or body.summary
                or "Goal turn interrupted after model spend",
                actor=actor,
                expected_version=cycle["goal_version"],
            )
        elif effective_outcome == "paused" or should_pause_no_progress:
            await _pause_goal_internal(
                tx,
                goal_id,
                reason=body.pause_reason
                or "Turn found no new evidence, actionable gap, or event to wait for",
                actor=actor,
                expected_version=cycle["goal_version"],
            )

    await record(
        tx,
        actor,
        "goal",
        goal_id,
        "goal.cycle_finished",
        {
            "cycle_id": cycle_id,
            "cycle_number": cycle["cycle_number"],
            "outcome": effective_outcome,
            "summary": body.summary[:300] if body.summary else None,
            "dispatched_task_id": cycle["dispatched_task_id"],
            "revision": cycle["goal_revision"],
        },
    )


async def _maybe_escalate_repeated_failure(
    tx: Tx,
    *,
    goal_id: str,
    goal_revision: int,
    criterion_id: str,
    failure_class: str,
    actor: str,
) -> str | None:
    """Open a human goal decision when 2 consecutive cycles failed on the same
    criterion with the same failure class and no new evidence or scope revision
    occurred in between (goals spec 3.4 #4)."""
    async with tx.conn.execute(
        "SELECT id, goal_revision, failure_criterion_id, failure_class, finished_at"
        " FROM goal_cycles"
        " WHERE goal_id = ? AND state IN ('completed', 'aborted')"
        "   AND failure_criterion_id IS NOT NULL AND failure_class IS NOT NULL"
        " ORDER BY finished_at DESC, id DESC LIMIT ?",
        (goal_id, REPEATED_FAILURE_THRESHOLD),
    ) as cur:
        recent = list(await cur.fetchall())
    if len(recent) < REPEATED_FAILURE_THRESHOLD:
        return None
    if not all(
        r["goal_revision"] == goal_revision
        and r["failure_criterion_id"] == criterion_id
        and r["failure_class"] == failure_class
        for r in recent
    ):
        return None
    older_at = recent[-1]["finished_at"]
    if older_at:
        async with tx.conn.execute(
            "SELECT 1 FROM goal_evidence WHERE goal_id = ? AND created_at > ? LIMIT 1",
            (goal_id, older_at),
        ) as cur:
            if await cur.fetchone() is not None:
                return None
    if await decisions.open_ids(tx.conn, "goal", goal_id):
        return None
    question = (
        f"Repeated failure ({REPEATED_FAILURE_THRESHOLD} consecutive cycles) on"
        f" criterion `{criterion_id}` with failure class `{failure_class}` and no"
        " new evidence or scope change. How should this goal proceed?"
    )
    decision_id = await decisions.open_decision(
        tx,
        subject_type="goal",
        subject_id=goal_id,
        kind=DecisionKind.QUESTION,
        question=question,
        options=None,
        audience=Audience.HUMAN,
        requested_by=actor,
        payload={
            "criterion_ids": [criterion_id],
            "failure_class": failure_class,
            "repeated_failure": True,
        },
    )
    await record(
        tx,
        actor,
        "goal",
        goal_id,
        "goal.escalated",
        {
            "decision_id": decision_id,
            "criterion_id": criterion_id,
            "failure_class": failure_class,
            "reason": "repeated_failure",
            "revision": goal_revision,
        },
    )
    return decision_id


async def on_linked_task_transition(
    tx: Tx,
    task_id: str,
    new_state: TaskState,
    data: dict | None = None,
) -> None:
    """Hook called from `tasks/transitions.py::_apply` on notable task changes.
    Moves targeted open criteria to `needs_review` on deviation/force-accept
    completions, checks repeated task failure on a criterion, and queues a
    pending assessment for active Automatic goals."""
    if new_state not in (
        TaskState.SUCCEEDED,
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.BLOCKED,
    ):
        return
    if new_state is not TaskState.BLOCKED and await criteria_review.on_task_ended(
        tx, task_id, new_state
    ):
        return
    async with tx.conn.execute(
        "SELECT l.goal_id, g.state, g.mode, g.revision"
        " FROM goal_task_links l JOIN goals g ON g.id = l.goal_id"
        " WHERE l.task_id = ?",
        (task_id,),
    ) as cur:
        links = list(await cur.fetchall())
    if not links:
        return

    disposition = (data or {}).get("disposition")
    error_class = (data or {}).get("failure_class") or (data or {}).get("reason")

    for link in links:
        goal_id = link["goal_id"]
        if link["state"] in (GoalState.COMPLETED, GoalState.CANCELLED):
            continue
        # If task closed via accepted_with_deviation or force_accepted, move
        # targeted open criteria to needs_review for admin inspection (3.3).
        if new_state is TaskState.SUCCEEDED and disposition in (
            "accepted_with_deviation",
            "force_accepted",
        ):
            async with tx.conn.execute(
                "SELECT criterion_id FROM goal_task_criteria"
                " WHERE goal_id = ? AND task_id = ?",
                (goal_id, task_id),
            ) as cur:
                cids = [r["criterion_id"] for r in await cur.fetchall()]
            for cid in cids:
                await tx.conn.execute(
                    "UPDATE goal_criteria SET status = ?"
                    " WHERE goal_id = ? AND id = ? AND status = ?",
                    (
                        CriterionStatus.NEEDS_REVIEW,
                        goal_id,
                        cid,
                        CriterionStatus.OPEN,
                    ),
                )
        # Update latest_change on the goal.
        await tx.conn.execute(
            "UPDATE goals SET latest_change = ?, updated_at = ? WHERE id = ?",
            (f"Task {task_id[:8]} → {new_state.value}", ts(tx.now), goal_id),
        )
        # Repeated task failure on the same criterion with same failure class.
        if new_state is TaskState.FAILED and error_class:
            await _check_repeated_task_failure(
                tx,
                goal_id=goal_id,
                goal_revision=link["revision"],
                task_id=task_id,
                failure_class=str(error_class),
            )
        if link["state"] == GoalState.ACTIVE and link["mode"] == GoalMode.AUTOMATIC:
            should_queue = True
            if new_state is TaskState.BLOCKED:
                # Avoid racing the inbox/Updates loop on orchestrator-audience
                # task decisions; the goal wakes once the task transitions.
                async with tx.conn.execute(
                    "SELECT 1 FROM decisions WHERE subject_type = 'task'"
                    " AND subject_id = ? AND state = 'open'"
                    " AND audience IN ('orchestrator', 'any') LIMIT 1",
                    (task_id,),
                ) as cur:
                    if await cur.fetchone() is not None:
                        should_queue = False
            if should_queue:
                await queue_assessment(
                    tx, goal_id, f"task:{task_id}:{new_state.value}", actor="system"
                )


async def _check_repeated_task_failure(
    tx: Tx,
    *,
    goal_id: str,
    goal_revision: int,
    task_id: str,
    failure_class: str,
) -> None:
    """Detect 2 consecutive failed linked tasks targeting the same criterion
    with the same failure class and no intervening evidence."""
    async with tx.conn.execute(
        "SELECT criterion_id FROM goal_task_criteria WHERE goal_id = ? AND task_id = ?",
        (goal_id, task_id),
    ) as cur:
        cids = [r["criterion_id"] for r in await cur.fetchall()]
    if not cids or await decisions.open_ids(tx.conn, "goal", goal_id):
        return
    for cid in cids:
        async with tx.conn.execute(
            "SELECT t.id, t.updated_at, e.data"
            " FROM goal_task_criteria gtc"
            " JOIN tasks t ON t.id = gtc.task_id"
            " LEFT JOIN events e ON e.subject_type = 'task' AND e.subject_id = t.id"
            "   AND e.kind IN ('task.fail', 'task.expire')"
            " WHERE gtc.goal_id = ? AND gtc.criterion_id = ? AND t.state = 'failed'"
            " ORDER BY t.updated_at DESC, e.id DESC LIMIT 4",
            (goal_id, cid),
        ) as cur:
            rows = list(await cur.fetchall())
        seen_tasks: dict[str, tuple[str, str | None]] = {}
        for r in rows:
            if r["id"] in seen_tasks:
                continue
            ev = json.loads(r["data"]) if r["data"] else {}
            fc = ev.get("failure_class") or ev.get("reason")
            seen_tasks[r["id"]] = (r["updated_at"], str(fc) if fc else None)
            if len(seen_tasks) >= REPEATED_FAILURE_THRESHOLD:
                break
        if len(seen_tasks) < REPEATED_FAILURE_THRESHOLD:
            continue
        vals = list(seen_tasks.values())
        if all(fc == failure_class for _, fc in vals):
            older_at = vals[-1][0]
            async with tx.conn.execute(
                "SELECT 1 FROM goal_evidence WHERE goal_id = ? AND created_at > ? LIMIT 1",
                (goal_id, older_at),
            ) as cur:
                if await cur.fetchone() is not None:
                    continue
            question = (
                f"Repeated failure ({REPEATED_FAILURE_THRESHOLD} consecutive failed"
                f" tasks) on criterion `{cid}` with failure class `{failure_class}`."
                " How should this goal proceed?"
            )
            decision_id = await decisions.open_decision(
                tx,
                subject_type="goal",
                subject_id=goal_id,
                kind=DecisionKind.QUESTION,
                question=question,
                options=None,
                audience=Audience.HUMAN,
                requested_by="system",
                payload={
                    "criterion_ids": [cid],
                    "failure_class": failure_class,
                    "repeated_failure": True,
                },
            )
            await record(
                tx,
                "system",
                "goal",
                goal_id,
                "goal.escalated",
                {
                    "decision_id": decision_id,
                    "criterion_id": cid,
                    "failure_class": failure_class,
                    "reason": "repeated_failure",
                    "revision": goal_revision,
                },
            )
            return


async def daily_goal_spend_usd(
    conn: aiosqlite.Connection, now: datetime
) -> tuple[float, bool]:
    """(sum of priced goal_usage since 00:00 UTC, whether any row was unpriced/unknown)."""
    start = ts(now.replace(hour=0, minute=0, second=0, microsecond=0))
    async with conn.execute(
        "SELECT coalesce(sum(cost_usd), 0.0),"
        " max(CASE WHEN measurement != 'measured' THEN 1 ELSE 0 END)"
        " FROM goal_usage WHERE at >= ?",
        (start,),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    return float(row[0]), bool(row[1])
