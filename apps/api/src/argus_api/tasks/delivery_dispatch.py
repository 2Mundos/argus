"""Idempotent delivery dispatch: durable outbox and reconciliation.

The worker run ending (claim end) enqueues delivery work from the projection; a
reconcile pass reads the forge and calls the existing review or merge paths. See
docs/specs/task-delivery-process.spec.md open items.
"""

from __future__ import annotations

import asyncio
import enum
import json
import logging
import re
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiosqlite
from argus_core.continuation import effective as effective_cont
from argus_core.decisions import MERGE_ASSISTANCE_RESOURCE
from argus_core.delivery_dispatch import (
    DispatchAction,
    HandoffPlan,
    artifact_pr_identity,
    as_run_end_action,
    dispatch_dedupe_key,
    plan_after_approval,
    plan_after_run_ended,
)
from argus_core.delivery_handoff import PrIdentity
from argus_core.delivery_process import DeliveryProcess
from argus_core.tasks import TaskState

from argus_api.db import Database, Tx, ts
from argus_api.events import record
from argus_api.ops import LoopStats
from argus_api.settings import service as settings_svc
from argus_api.tasks import continuation as cont
from argus_api.tasks.finalization import WORKER_ENDS

log = logging.getLogger(__name__)

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")

ACTOR = "system:delivery-handoff"
RUN_ENDED_EVENT = "task.worker_run_ended"
DISPATCHED_EVENT = "task.delivery_dispatch_done"
FAILED_EVENT = "task.delivery_dispatch_failed"
PATH = Path("data/model-policy.json")
MAX_TRIES = 3


async def _stored_process(row: aiosqlite.Row) -> DeliveryProcess | None:
    raw = row["delivery_process"]
    if not raw:
        return None
    try:
        return DeliveryProcess.model_validate_json(raw)
    except Exception:
        return None


async def _independent_on(conn: aiosqlite.Connection, row: aiosqlite.Row) -> bool:
    from argus_api.tasks import independent_review as indep

    if row["kind"] == indep.CODE_REVIEW_KIND:
        return False
    setting = await settings_svc.get_review(conn, PATH, row["project"])
    return setting.mode != "off"


async def record_run_ended(
    tx: Tx, row: aiosqlite.Row, end_action: str, *, process_revision: str | None
) -> None:
    """Record a structural worker run end (not inferred from worker prose)."""
    await record(
        tx,
        ACTOR,
        "task",
        row["id"],
        RUN_ENDED_EVENT,
        {
            "attempt": row["attempt"],
            "end_action": end_action,
            "process_revision": process_revision,
        },
    )


async def plan_and_enqueue(
    tx: Tx,
    row: aiosqlite.Row,
    end_action: str,
    process: DeliveryProcess,
) -> bool:
    """Enqueue durable delivery work from a refreshed projection."""
    run_end = as_run_end_action(end_action)
    if run_end is None:
        return False
    ir_on = await _independent_on(tx.conn, row)
    identity = _task_pr_identity(row)
    plan = plan_after_run_ended(
        process=process,
        end_action=run_end,
        identity=identity,
        independent_review_on=ir_on,
    )
    if plan is None:
        return False
    return await _enqueue(tx, row, row["attempt"], plan, process.policy.revision)


async def plan_and_enqueue_approval(
    tx: Tx,
    row: aiosqlite.Row,
    process: DeliveryProcess,
    *,
    approved_pr: str | None,
    approved_head: str | None,
) -> bool:
    """Enqueue merge dispatch after independent review approval at an exact head."""
    head = (approved_head or "").lower()
    if not _FULL_SHA.fullmatch(head):
        return False
    ir_on = await _independent_on(tx.conn, row)
    identity = PrIdentity(pr=approved_pr or "", head_sha=head)
    plan = plan_after_approval(
        process=process,
        identity=identity,
        independent_review_on=ir_on,
    )
    if plan is None:
        return False
    return await _enqueue(tx, row, row["attempt"], plan, process.policy.revision)


async def _enqueue(
    tx: Tx,
    row: aiosqlite.Row,
    attempt: int,
    plan: HandoffPlan,
    process_revision: str,
) -> bool:
    key = dispatch_dedupe_key(
        task_id=row["id"],
        attempt=attempt,
        process_revision=process_revision,
        action=plan.action,
        pr=plan.pr,
        head_sha=plan.head_sha,
    )
    async with tx.conn.execute(
        "SELECT state FROM task_delivery_dispatches WHERE dedupe_key = ?", (key,)
    ) as cur:
        existing = await cur.fetchone()
    if existing is not None:
        return False
    try:
        await tx.conn.execute(
            "INSERT INTO task_delivery_dispatches"
            " (dedupe_key, task_id, attempt, action, pr, head_sha,"
            " process_revision, state, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                key,
                row["id"],
                attempt,
                plan.action.value,
                plan.pr,
                plan.head_sha.lower(),
                process_revision,
                ts(tx.now),
            ),
        )
    except aiosqlite.IntegrityError:
        return False
    return True


async def pending_for(conn: aiosqlite.Connection, task_id: str) -> list[aiosqlite.Row]:
    async with conn.execute(
        "SELECT * FROM task_delivery_dispatches"
        " WHERE task_id = ? AND state = 'pending' ORDER BY created_at, dedupe_key",
        (task_id,),
    ) as cur:
        return list(await cur.fetchall())


async def reconcile(
    tx: Tx,
    row: aiosqlite.Row,
    forge: Any,
    *,
    actor: str = ACTOR,
) -> list[dict[str, Any]]:
    """Forge readback then execute pending dispatches; returns outcomes."""
    outcomes: list[dict[str, Any]] = []
    for item in await pending_for(tx.conn, row["id"]):
        out = await _execute_one(tx, row, item, forge, actor)
        outcomes.append(out)
    return outcomes


async def _execute_one(
    tx: Tx,
    row: aiosqlite.Row,
    item: aiosqlite.Row,
    forge: Any,
    actor: str,
) -> dict[str, Any]:
    key = item["dedupe_key"]
    head = item["head_sha"]
    pr = item["pr"]
    fresh = await _row_fresh(tx.conn, row["id"])
    if fresh is None:
        return {"dedupe_key": key, "skipped": "task_gone"}
    row = fresh
    if (
        item["action"] == DispatchAction.MERGE_DISPATCH.value
        and row["state"] != TaskState.IN_REVIEW.value
    ):
        # The task moved on (a worker run already ended or it was settled): a late
        # dispatch must not requeue it again or raise a second blocker.
        await _done(tx, key, {"superseded": "task_not_in_review"})
        return {"dedupe_key": key, "skipped": "task_not_in_review"}
    identity = _identity_from_forge(forge, row, pr, head)
    if identity is None:
        await _fail(tx, key, "forge_pr_identity_mismatch")
        await _assistance_if_needed(tx, row, pr, head, actor)
        return {"dedupe_key": key, "failed": "forge_pr_identity_mismatch"}
    if item["action"] == DispatchAction.REVIEW_HANDOFF.value:
        ok = await _review_handoff(tx, row, identity, forge, actor)
    elif item["action"] == DispatchAction.MERGE_DISPATCH.value:
        ok = await _merge_dispatch(tx, row, identity, forge, actor)
    else:
        await _fail(tx, key, "unknown_action")
        return {"dedupe_key": key, "failed": "unknown_action"}
    if ok:
        await _done(tx, key, {"pr": identity.pr, "head_sha": identity.head_sha})
        return {"dedupe_key": key, "done": item["action"]}
    return {"dedupe_key": key, "waiting": item["action"]}


def _task_pr_identity(row: aiosqlite.Row) -> Any:
    acceptance = json.loads(row["acceptance"] or "[]")
    return artifact_pr_identity(effective_cont(cont.load(row), acceptance))


def _identity_from_forge(
    forge: Any,
    row: aiosqlite.Row,
    pr: str,
    head: str,
) -> Any:
    """The dispatch's own PR and full head, confirmed against the forge read.

    A moved head or a different PR (a late or out-of-order event) yields None."""
    from argus_api.tasks import independent_review as indep

    if not _FULL_SHA.fullmatch(head.lower()):
        return None
    if forge is not None and forge.delivery is not None:
        seen = forge.delivery
        if seen.head is not None and not indep._same_sha(seen.head.sha, head):
            return None
        if seen.pr is not None and not indep._same_pr(seen.pr, pr):
            return None
    art = _task_pr_identity(row)
    if art is not None and not indep._same_pr(art.pr, pr):
        return None
    return PrIdentity(pr=pr, head_sha=head.lower())


async def _row_fresh(conn: aiosqlite.Connection, task_id: str) -> aiosqlite.Row | None:
    from argus_api.tasks import service as tasks_svc

    return await tasks_svc.task_row(conn, task_id)


async def _review_handoff(
    tx: Tx,
    row: aiosqlite.Row,
    identity: Any,
    forge: Any,
    actor: str,
) -> bool:
    from argus_api.tasks import independent_review as indep

    if row["state"] != TaskState.IN_REVIEW.value:
        return False
    if await indep.has_active_reviewer(tx.conn, row["id"]):
        return True
    setting = await settings_svc.get_review(tx.conn, PATH, row["project"])
    policy, _ = await settings_svc.effective_model_policy(tx.conn, PATH, row["project"])
    child = await indep.spawn_reviewer(
        tx,
        row,
        pr=identity.pr,
        head_sha=identity.head_sha,
        setting=setting,
        policy=policy,
        actor=actor,
        forge=forge,
    )
    return child is not None or row["block_reason"] is not None


async def _merge_dispatch(
    tx: Tx,
    row: aiosqlite.Row,
    identity: Any,
    forge: Any,
    actor: str,
) -> bool:
    from argus_api.tasks import independent_review as indep

    if row["state"] != TaskState.IN_REVIEW.value:
        return False
    approved_pr, approved_head = await indep.reviewed_approval_of(tx.conn, row["id"])
    if not approved_head or not indep._same_sha(approved_head, identity.head_sha):
        return False
    if approved_pr and not indep._same_pr(approved_pr, identity.pr):
        return False
    outcome = await settle_after_approval(
        tx, row, forge, approved_pr, approved_head, actor
    )
    return outcome.handled  # a waiting outcome is not acknowledged: it is read again


class Settlement(enum.Enum):
    """What `settle_after_approval` did for an approved parent."""

    SETTLED = "settled"  # accepted: the forge shows it delivered
    STEWARDED = "stewarded"  # a closed or broken PR got a repair or a decision
    REQUEUED = "requeued"  # the authorized worker merge was dispatched
    WAITING = "waiting"  # nothing to do yet; read again

    @property
    def handled(self) -> bool:
        return self is not Settlement.WAITING


async def settle_after_approval(
    tx: Tx,
    parent: aiosqlite.Row,
    forge: Any,
    reviewed_pr: str | None,
    reviewed_head: str | None,
    actor: str,
) -> Settlement:
    """The entry point for an approved parent, whoever observed the approval: the
    settle sweep, or an operator-issued approval reconciled by `reconcile_task`.
    Accept it when the forge shows it delivered (a forge-observed merge); else hand a
    broken PR to the steward, or a ready one to `dispatch_merge`. The result says which
    happened; only SETTLED means the parent succeeded."""
    from argus_api.tasks import independent_review as indep
    from argus_api.tasks import service as tasks_svc
    from argus_api.tasks import steward

    settled = await indep.settle_or_wait(
        tx, parent, forge, reviewed_head, actor, reviewed_pr=reviewed_pr
    )
    if settled:
        return Settlement.SETTLED
    # A closed or broken approved PR gets a repair or a decision (PR steward
    # spec 3.1); a ready one gets its merge dispatched once (pre-merge
    # independent review spec 3.6).
    row = await tasks_svc.task_row(tx.conn, parent["id"])
    if await steward.step(tx, row, forge, reviewed_pr, reviewed_head, actor):
        return Settlement.STEWARDED
    if await dispatch_merge(
        tx,
        await tasks_svc.task_row(tx.conn, parent["id"]),
        forge,
        reviewed_pr,
        reviewed_head,
        actor,
    ):
        return Settlement.REQUEUED
    return Settlement.WAITING


async def dispatch_merge(
    tx: Tx,
    parent: aiosqlite.Row,
    forge: Any,
    reviewed_pr: str | None,
    reviewed_head: str | None,
    actor: str,
) -> bool:
    """The one place that decides the merge after an approval: requeue an approved,
    green, open PR for the authorized worker merge. Runs in the caller's write
    transaction with a forge read taken just before it; true when the parent was
    requeued. Every gate is re-read here, so a stale wakeup or a second caller does
    nothing."""
    from argus_core.decisions import DecisionKind
    from argus_core.delivery import PrState
    from argus_core.tasks import Action, Deliverable

    from argus_api.decisions import store as decisions
    from argus_api.tasks import independent_review as indep
    from argus_api.tasks import merge_resume, readiness, review_policy
    from argus_api.tasks import service as tasks_svc

    task_id = parent["id"]
    if (
        parent["state"] != TaskState.IN_REVIEW.value
        or parent["block_reason"] != indep.AWAITING_FORGE
        or parent["kind"] == indep.CODE_REVIEW_KIND
        or Deliverable(parent["deliverable"]) is not Deliverable.PR_MERGED
        or await indep.has_active_reviewer(tx.conn, task_id)
        or await decisions.open_ids(tx.conn, "task", task_id, (DecisionKind.REVIEW,))
    ):
        return False
    seen = forge.delivery if forge is not None else None
    head = seen.head if seen is not None else None
    if seen is None or head is None:
        return False
    if (
        seen.pr_state is not PrState.OPEN
        or seen.stale
        or tx.now - seen.checked_at > timedelta(seconds=indep.FORGE_FRESH_S)
        or not reviewed_head
        or not indep._same_pr(seen.pr, reviewed_pr)
        or not indep._same_sha(head.sha, reviewed_head)
    ):
        return False  # moved, replaced, closed, merged or unread: settle decides
    if await review_policy.human_gate(tx.conn, parent, reviewed_pr, reviewed_head):
        return False  # a person merges this head (review policy spec 3.4)
    if await merge_resume.resumed_for_approval(
        tx.conn, task_id, reviewed_pr, reviewed_head
    ):
        return False  # one attempt per approval; a retry is an explicit decision
    forge_policy = readiness.forge_review_policy(
        await settings_svc.forge_agentic_review_required(tx.conn, parent["project"])
    )
    if not readiness.pr_gate(seen, forge_policy).ready:
        return False  # CI, review or mergeability not met on this head yet
    allowed, why = await indep.merge_gate_status(
        tx.conn, parent, pr=seen.pr, head_sha=head.sha
    )
    if not allowed:
        await merge_resume.block(
            tx, task_id, why or "independent_review_required", actor
        )
        return False
    task = await tasks_svc.get_task(tx.conn, task_id)
    decision = readiness.decide_merge(
        task,
        await settings_svc.auto_merge_setting(tx.conn, task.project),
        independent_review_required=True,
        independent_review_approved=True,
    )
    if not decision.may_merge:
        await merge_resume.block(
            tx,
            task_id,
            "merge_not_authorized"
            if not decision.authorized
            else "repository_write_missing",
            actor,
            head_sha=head.sha,
        )
        return False
    note = (
        f"## Merge continuation (attempt {parent['attempt'] + 1})\n\n"
        f"Independent review approved {seen.pr} at {head.sha}. Change no code."
        f" Run `argus-task merge --pr <number> --sha {head.sha}` and report the"
        " merged result; if the head moved or a gate fails, report that instead."
    )
    await tasks_svc._apply(
        tx,
        parent,
        Action.REJECT,
        actor,
        set_={"spec": f"{parent['spec']}\n\n{note}", "block_reason": None},
        data={"merge_continuation": True},
        open_review_decision=False,
    )
    await record(
        tx,
        actor,
        "task",
        task_id,
        merge_resume.RESUMED_EVENT,
        {"pr": seen.pr, "head_sha": reviewed_head.lower()},
    )
    return True


async def _done(tx: Tx, key: str, data: dict[str, Any]) -> None:
    await tx.conn.execute(
        "UPDATE task_delivery_dispatches SET state = 'done', closed_at = ?, failure = NULL"
        " WHERE dedupe_key = ? AND state = 'pending'",
        (ts(tx.now), key),
    )
    async with tx.conn.execute(
        "SELECT task_id FROM task_delivery_dispatches WHERE dedupe_key = ?", (key,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return
    await record(
        tx, ACTOR, "task", row["task_id"], DISPATCHED_EVENT, data | {"dedupe_key": key}
    )


async def _fail(tx: Tx, key: str, reason: str) -> None:
    await tx.conn.execute(
        "UPDATE task_delivery_dispatches SET state = 'failed', closed_at = ?, failure = ?"
        " WHERE dedupe_key = ? AND state = 'pending'",
        (ts(tx.now), reason[:200], key),
    )
    async with tx.conn.execute(
        "SELECT task_id FROM task_delivery_dispatches WHERE dedupe_key = ?", (key,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return
    await record(
        tx,
        ACTOR,
        "task",
        row["task_id"],
        FAILED_EVENT,
        {"dedupe_key": key, "reason": reason},
    )


async def _assistance_if_needed(
    tx: Tx,
    row: aiosqlite.Row,
    pr: str,
    head: str,
    actor: str,
    reason: str = "could not verify the PR against the forge",
) -> None:
    from argus_core.decisions import Audience, DecisionKind

    from argus_api.decisions import store as decisions

    open_ids = await decisions.open_ids(
        tx.conn,
        "task",
        row["id"],
        (DecisionKind.QUESTION,),
    )
    if open_ids:
        return
    await decisions.open_decision(
        tx,
        subject_type="task",
        subject_id=row["id"],
        kind=DecisionKind.QUESTION,
        question=(
            f"Delivery handoff for {row['title']!r} failed for {pr} at {head}:"
            f" {reason}. Merge or fix the PR, then reconcile delivery."
        ),
        options=None,
        audience=Audience.ORCHESTRATOR,
        requested_by=actor,
        payload={
            "attempt": row["attempt"],
            "category": "assistance",
            "resource": MERGE_ASSISTANCE_RESOURCE,
        },
    )


async def on_claim_ended(
    tx: Tx,
    row: aiosqlite.Row,
    end_action: str,
) -> None:
    """Record worker run end and enqueue durable handoff work from the projection."""
    if end_action not in WORKER_ENDS and end_action not in (
        "expire",
        "release",
        "requeue",
    ):
        return
    if _task_pr_identity(row) is None:
        return  # no PR bound: no delivery to hand off, nothing to record
    process = await _stored_process(row)
    if process is None and end_action == "complete":
        from argus_api.tasks import delivery_process as proc

        process = await proc.refresh(tx, row["id"], None)
    rev = process.policy.revision if process else None
    await record_run_ended(tx, row, end_action, process_revision=rev)
    if end_action == "complete" and process is not None:
        from argus_api.tasks import service as tasks_svc

        row = await tasks_svc.task_row(tx.conn, row["id"])
        await plan_and_enqueue(tx, row, end_action, process)


async def reconcile_task(
    db: Database, checker: Any, task_id: str
) -> list[dict[str, Any]]:
    """Read the forge, refresh the projection, reconcile pending dispatches."""
    from argus_api.tasks import delivery_process as proc
    from argus_api.tasks import service as tasks_svc
    from argus_api.tasks.deliverable import ForgeRead

    async with db.read() as conn:
        task = await tasks_svc.get_task(conn, task_id)
        forge_delivery = await proc.read_forge(conn, checker, task)
    forge = ForgeRead(forge_delivery) if forge_delivery is not None else None
    async with db.write() as tx:
        await proc.refresh(tx, task_id, forge_delivery)
        row = await tasks_svc.task_row(tx.conn, task_id)
        return await reconcile(tx, row, forge)


async def sweep(db: Database, checker: Any, limit: int = 10) -> int:
    """Reconcile pending dispatches for tasks that have them."""
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT DISTINCT task_id FROM task_delivery_dispatches"
            " WHERE state = 'pending' ORDER BY created_at LIMIT ?",
            (limit,),
        ) as cur,
    ):
        ids = [r[0] for r in await cur.fetchall()]
    done = 0
    for task_id in ids:
        try:
            await reconcile_task(db, checker, task_id)
            done += 1
        except Exception as err:
            log.warning(
                "delivery handoff reconcile failed for %s", task_id, exc_info=True
            )
            await record_failed_try(db, task_id, f"{type(err).__name__}: {err}")
    return done


async def record_failed_try(db: Database, task_id: str, reason: str) -> None:
    """Count a failed dispatch try; at MAX_TRIES close it and open one assistance
    blocker. The reconcile transaction rolled back, so this runs in its own write."""
    from argus_api.tasks import service as tasks_svc

    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE task_delivery_dispatches SET tries = tries + 1"
            " WHERE task_id = ? AND state = 'pending'",
            (task_id,),
        )
        async with tx.conn.execute(
            "SELECT * FROM task_delivery_dispatches"
            " WHERE task_id = ? AND state = 'pending' AND tries >= ?",
            (task_id, MAX_TRIES),
        ) as cur:
            exhausted = list(await cur.fetchall())
        for item in exhausted:
            await _fail(tx, item["dedupe_key"], f"dispatch_failed: {reason}")
        if exhausted:
            row = await tasks_svc.task_row(tx.conn, task_id)
            first = exhausted[0]
            await _assistance_if_needed(
                tx,
                row,
                first["pr"],
                first["head_sha"],
                ACTOR,
                f"{MAX_TRIES} dispatch tries failed ({reason[:120]})",
            )


async def run(
    db: Database, checker: Any, interval_s: float, stats: LoopStats | None = None
) -> None:
    """Background loop: reconcile pending dispatches (crash-safe, restart-safe)."""
    while True:
        await asyncio.sleep(interval_s)
        started = time.monotonic()
        try:
            await sweep(db, checker)
            if stats:
                stats.record(time.monotonic() - started)
        except Exception:
            log.exception("delivery handoff pass failed; trying again next interval")
            if stats:
                stats.record(time.monotonic() - started, ok=False)
