"""Server-owned review handoff when a worker run ends without COMPLETE
(task delivery process spec 3.8).

A clean model exit, final prose or a `pr_opened` milestone is not completion. When the
worker surface reports that the run ended, the forge is read outside any write; the
task's own structured PR and reported head must equal that read. Then the server
moves the task to `in_review` (`Action.HANDOFF`, no worker result is written) and
spawns the ordinary independent reviewer. The authorized merge after approval stays
the existing path (`merge_resume`, pre-merge independent review spec 3.6).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

from argus_core.delivery import PrState
from argus_core.delivery_handoff import (
    HandoffRefusal,
    PrIdentity,
    plan_handoff,
    reported_pr_identity,
    validated_pr_identity,
)
from argus_core.tasks import Action, Review, TaskState

from argus_api.db import Database, Tx
from argus_api.events import record
from argus_api.settings import service as settings_svc
from argus_api.tasks import deliverable, delivery, review_policy
from argus_api.tasks import delivery_process as proc
from argus_api.tasks import independent_review as indep

log = logging.getLogger(__name__)

ACTOR = "system:delivery-handoff"
RUN_ENDED_EVENT = "task.run_ended"
REFUSED_EVENT = "task.handoff_refused"


async def forge_read(
    db: Database, checker: delivery.PrChecker, task_id: str
) -> deliverable.ForgeRead | None:
    """The forge's word on the task's own PR, read before and outside the write.
    A failure is an unread, never a pass."""
    from argus_api.tasks import service as tasks_svc

    async with db.read() as conn:
        task = await tasks_svc.get_task(conn, task_id)
        if task.state is not TaskState.CLAIMED:
            return None
        try:
            seen = await delivery.delivery_of(conn, checker, task)
            if seen is None:
                return None
            return await review_policy.with_files(
                conn, checker, task, deliverable.ForgeRead(seen)
            )
        except Exception:
            log.warning("handoff forge read failed for %s", task_id, exc_info=True)
            return None


async def run_ended(
    tx: Tx,
    agent_id: str,
    task_id: str,
    attempt: int,
    forge: deliverable.ForgeRead | None,
    *,
    model_policy_path: Path,
) -> HandoffRefusal | None:
    """The worker surface reports the run of `attempt` ended without COMPLETE.

    Returns None when the task entered review, else the one refusal reason; a refused
    task stays claimed and its run ends the way it does today."""
    from argus_api.tasks import service as tasks_svc

    row = await tasks_svc._owned(tx, task_id, attempt, agent_id)
    await record(
        tx, f"agent:{agent_id}", "task", task_id, RUN_ENDED_EVENT, {"attempt": attempt}
    )
    seen = forge.delivery if forge is not None else None
    process = await proc.refresh(tx, task_id, seen)
    setting = await settings_svc.get_review(tx.conn, model_policy_path, row["project"])
    task = await tasks_svc.get_task(tx.conn, task_id)
    plan: PrIdentity | HandoffRefusal
    if setting.mode == "off" or row["kind"] == indep.CODE_REVIEW_KIND:
        plan = HandoffRefusal.REVIEW_OFF
    elif isinstance(
        reported := reported_pr_identity(task.continuation), HandoffRefusal
    ):
        # No structured PR and head of its own: nothing the forge read could confirm.
        plan = reported
    elif (
        seen is None
        or seen.head is None
        or tx.now - seen.checked_at > timedelta(seconds=indep.FORGE_FRESH_S)
    ):
        plan = HandoffRefusal.FORGE_UNREAD
    else:
        plan = plan_handoff(
            process=process,
            identity=validated_pr_identity(
                task.continuation,
                forge_pr=seen.pr,
                forge_head=seen.head.sha,
            ),
            pr_open=seen.pr_state is PrState.OPEN,
        )
    if isinstance(plan, HandoffRefusal):
        await record(
            tx,
            ACTOR,
            "task",
            task_id,
            REFUSED_EVENT,
            {"attempt": attempt, "reason": plan},
        )
        return plan
    await tasks_svc._apply(
        tx,
        row,
        Action.HANDOFF,
        ACTOR,
        data={"pr": plan.pr, "head_sha": plan.head_sha, "run_ended_by": agent_id},
        review=Review.ORCHESTRATOR,
        open_review_decision=False,
    )
    policy, _ = await settings_svc.effective_model_policy(
        tx.conn, model_policy_path, row["project"]
    )
    await indep.spawn_reviewer(
        tx,
        await tasks_svc.task_row(tx.conn, task_id),
        pr=plan.pr,
        head_sha=plan.head_sha,
        setting=setting,
        policy=policy,
        actor=ACTOR,
        forge=forge,
    )
    return None
