"""An approved parent waiting on the forge settles when the forge shows it delivered
(settings spec 3.5).

A loop (never a GET) looks at `in_review` tasks blocked `awaiting_forge`: `review=none`,
acceptance off, independently approved, but the forge did not yet show the PR green or
merged on the approved head. It reads the forge outside any write, and the write
re-checks the task and the read before accepting. It never opens a manual review for a
parent that did not ask for one. The same pass retries opening a PR held by
`review.before_pr` (`awaiting_pr_open`, `pr_open_failed`; settings spec 3.14).
"""

import asyncio
import logging
import time

import aiosqlite
from argus_core.decisions import (
    REVIEW_FAILED_GATE,
    REVIEW_OPTIONS,
    Audience,
    DecisionKind,
)
from argus_core.delivery import PrState
from argus_core.tasks import Review

from argus_api.db import Database
from argus_api.decisions import store as decisions
from argus_api.ops import LoopStats
from argus_api.settings import service as settings_svc
from argus_api.tasks import (
    delivery,
    delivery_dispatch,
    delivery_process,
    pr_open,
    review_policy,
    steward,
)
from argus_api.tasks import independent_review as indep
from argus_api.tasks import service as tasks
from argus_api.tasks.deliverable import ForgeRead

log = logging.getLogger(__name__)

ACTOR = "system:review-settle"
MAX_PER_PASS = 10  # forge reads per pass
BACKOFF_S = (60.0, 900.0)  # first retry delay, cap (doubles per unchanged pass)


async def candidates(conn: aiosqlite.Connection) -> list[str]:
    async with conn.execute(
        "SELECT id FROM tasks WHERE state = 'in_review' AND archived_at IS NULL"
        " AND (block_reason IN (?, ?, ?) OR (block_reason IN (?, ?)"
        " AND deliverable = 'pr_merged' AND review = 'none' AND project IN ("
        " SELECT scope FROM settings WHERE key = ? AND json_extract(value, '$.mode') = 'land'"
        " AND json_array_length(value, '$.approvers') > 0))) ORDER BY updated_at, id LIMIT 200",
        (
            indep.AWAITING_FORGE,
            *pr_open.RETRY,
            indep.NO_INDEPENDENT_REVIEWER,
            indep.REVIEW_FAILED,
            settings_svc.MERGE_QUEUE_KEY,
        ),
    ) as cur:
        return [r[0] for r in await cur.fetchall()]


async def _reviewer_unavailable(conn: aiosqlite.Connection, row: aiosqlite.Row) -> bool:
    """Only the automatic missing-reviewer prompt can become moot on forge approval."""
    if row["block_reason"] not in (indep.NO_INDEPENDENT_REVIEWER, indep.REVIEW_FAILED):
        return False
    ids = await decisions.open_ids(conn, "task", row["id"])
    if len(ids) != 1 or await indep.has_active_reviewer(conn, row["id"]):
        return False
    decision = await decisions.get(conn, ids[0])
    return (
        decision.kind == DecisionKind.REVIEW
        and (decision.payload or {}).get("gate") == REVIEW_FAILED_GATE
    )


async def settle_task(db: Database, checker: delivery.PrChecker, task_id: str) -> bool:
    """Settle one waiting parent from a fresh forge read; True when it succeeded."""
    from argus_api.merge_queue_land import (
        approved_on_forge,
        can_take_approval,
        landing_of,
    )
    from argus_api.tasks.merge_resume import attempt_decision

    async with db.read() as conn:
        row = await tasks.task_row(conn, task_id)
        unavailable = await _reviewer_unavailable(conn, row)
        if row["block_reason"] != indep.AWAITING_FORGE and not unavailable:
            return False
        reviewed_pr, reviewed = await indep.reviewed_approval_of(conn, task_id)
        # Landing was turned on after a worker attempt ended unmerged: the queue may
        # take the merge over. Everything else waits for that decision's answer.
        takeover = (
            reviewed_pr is not None
            and await attempt_decision(conn, task_id, reviewed_pr, reviewed) is not None
            and await landing_of(conn, row, reviewed_pr, reviewed) is not None
        )
        forge = None
        # An active approving child may still take a repair, so a reviewer alone does
        # not stop the read.
        if (
            await indep.settles_alone(conn, row)
            or await indep.merge_continuation_due(conn, row)
        ) and (
            unavailable
            or takeover
            or not await decisions.open_ids(
                conn, "task", task_id, (DecisionKind.REVIEW,)
            )
        ):
            task = await tasks.get_task(conn, task_id)
            forge = await review_policy.with_files(
                conn,
                checker,
                task,
                ForgeRead(await delivery.delivery_of(conn, checker, task)),
            )
    async with db.write() as tx:
        row = await tasks.task_row(tx.conn, task_id)
        if row["state"] != "in_review" or row["archived_at"]:
            return False
        seen = forge.delivery if forge else None
        if unavailable:
            if not await _reviewer_unavailable(
                tx.conn, row
            ) or not await can_take_approval(tx, row, seen):
                return False
            assert seen and seen.head and seen.head.sha
            tier = await review_policy.decide(
                tx, row, pr=seen.pr, head=seen.head.sha, forge=forge, actor=ACTOR
            )
            if tier and tier.mode == "enforce" and tier.tier == "human":
                return False
            await decisions.cancel_open(tx, "task", task_id, (DecisionKind.REVIEW,))
            await tx.conn.execute(
                "UPDATE tasks SET block_reason = ? WHERE id = ?",
                (indep.AWAITING_FORGE, task_id),
            )
            row = await tasks.task_row(tx.conn, task_id)
        if row["block_reason"] != indep.AWAITING_FORGE:
            return False  # settled, cancelled or answered meanwhile
        if await decisions.open_ids(tx.conn, "task", task_id, (DecisionKind.REVIEW,)):
            if takeover and await indep.reviewed_approval_of(tx.conn, task_id) == (
                reviewed_pr,
                reviewed,
            ):
                await delivery_dispatch.dispatch_merge(
                    tx, row, forge, reviewed_pr, reviewed, ACTOR
                )
            return False
        original = (reviewed_pr, reviewed)
        if not reviewed and await approved_on_forge(tx.conn, row, seen):
            assert seen and seen.head and seen.head.sha
            if seen.pr_state == PrState.OPEN and not unavailable:
                await review_policy.decide(
                    tx, row, pr=seen.pr, head=seen.head.sha, forge=forge, actor=ACTOR
                )
            reviewed_pr, reviewed = seen.pr, seen.head.sha
        settles_alone = await indep.settles_alone(tx.conn, row)
        # Acceptance is on and the PR is not merged: the merge continuation runs before
        # acceptance (merged, or no read, falls to the regular review decision below).
        continues = (
            not settles_alone
            and await indep.merge_continuation_due(tx.conn, row)
            and forge is not None
            and indep.forge_verdict(
                row, forge, reviewed, tx.now, reviewed_pr=reviewed_pr
            )
            is not None
        )
        eligible = settles_alone or continues
        repair = (
            await steward.repair_child(
                tx.conn, row, forge, reviewed_pr, reviewed, tx.now
            )
            if eligible
            and await indep.reviewed_approval_of(tx.conn, task_id) == original
            else None
        )
        if await indep.has_active_reviewer(
            tx.conn, task_id, except_id=repair["id"] if repair else None
        ):
            return False
        if repair is not None:
            # The approving reviewer is unfinished: hand it the repair, never settle.
            await steward.step(
                tx,
                await tasks.task_row(tx.conn, task_id),
                forge,
                reviewed_pr,
                reviewed,
                ACTOR,
            )
            return False
        if not eligible:
            # Manual review or acceptance was switched on while waiting: the regular
            # review decision applies instead.
            await tx.conn.execute(
                "UPDATE tasks SET block_reason = NULL WHERE id = ?", (task_id,)
            )
            await decisions.open_decision(
                tx,
                subject_type="task",
                subject_id=task_id,
                kind=DecisionKind.REVIEW,
                question=(
                    f"Review the result of {row['title']!r} (attempt {row['attempt']})."
                ),
                options=list(REVIEW_OPTIONS),
                audience=Audience.HUMAN
                if Review(row["review"]) is Review.HUMAN
                else Audience.ORCHESTRATOR,
                requested_by=ACTOR,
            )
            return False
        if (
            await indep.reviewed_approval_of(tx.conn, task_id) != original
            or forge is None
        ):
            return False  # a newer approval arrived; the next pass reads again
        # The forge read just taken is a forge event: store it, and the merge gate
        # reads the stored projection.
        await delivery_process.refresh(tx, task_id, forge.delivery)
        outcome = await delivery_dispatch.settle_after_approval(
            tx, row, forge, reviewed_pr, reviewed, ACTOR
        )
        return outcome is delivery_dispatch.Settlement.SETTLED


async def sweep(
    db: Database, checker: delivery.PrChecker, next_at: dict[str, float]
) -> list[str]:
    """One bounded pass; returns the task ids that succeeded. A task still waiting
    backs off (in memory: a restart reads again, bounded by MAX_PER_PASS)."""
    async with db.read() as conn:
        waiting = await candidates(conn)
    now = time.monotonic()
    for gone in set(next_at) - set(waiting):
        del next_at[gone]
    settled = []
    for task_id in [t for t in waiting if next_at.get(t, 0.0) <= now][:MAX_PER_PASS]:
        if await pr_open.open_reviewed(
            db, checker, task_id, ACTOR
        ) or await settle_task(db, checker, task_id):
            settled.append(task_id)
        else:
            first, cap = BACKOFF_S
            prev = next_at.get(task_id, 0.0) - now
            next_at[task_id] = now + min(max(prev * 2, first), cap)
    return settled


async def run(
    db: Database,
    checker: delivery.PrChecker,
    interval_s: float,
    stats: LoopStats | None = None,
) -> None:
    next_at: dict[str, float] = {}
    while True:
        await asyncio.sleep(interval_s)
        started = time.monotonic()
        try:
            for task_id in await sweep(db, checker, next_at):
                log.info("review-settle: accepted task %s", task_id)
            if stats:
                stats.record(time.monotonic() - started)
        except Exception:
            log.exception("review-settle pass failed; trying again next interval")
            if stats:
                stats.record(time.monotonic() - started, ok=False)
