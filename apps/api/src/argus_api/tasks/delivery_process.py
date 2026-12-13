"""The persisted delivery process (docs/specs/task-delivery-process.spec.md).

`refresh` gathers the policy layers and the evidence Argus holds, builds the
projection in argus_core.delivery_process and stores it on the task. The forge read
(`delivery.delivery_of`) happens before the write transaction; a failed read is
passed as `None` and fails closed.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import aiosqlite
from argus_core.continuation import ArtifactKind, ContinuationArtifact
from argus_core.delivery import Delivery, FactOrigin, PrState
from argus_core.delivery_process import (
    BranchEvidence,
    CheckEvidence,
    DeliveryProcess,
    ForgeReviewEvidence,
    PolicyField,
    PrEvidence,
    ProcessEvidence,
    ReviewEvidence,
    build_process,
    merge_layers,
)
from argus_core.settings import (
    IndependentReviewSetting,
    ReviewPolicySetting,
    SettingValue,
)
from argus_core.tasks import Deliverable, Task

from argus_api.db import Database, Tx
from argus_api.events import record
from argus_api.settings import service as settings_svc
from argus_api.tasks import deliverable, delivery, readiness
from argus_api.tasks import independent_review as indep
from argus_api.tasks.reads import get_task

log = logging.getLogger(__name__)

REVISED_EVENT = "task.delivery_process_revised"
_ACTOR = "system:delivery_process"
_SHA = 40
_LADDERED = frozenset(
    {
        Deliverable.BRANCH,
        Deliverable.PR_OPEN,
        Deliverable.PR_GREEN,
        Deliverable.PR_MERGED,
    }
)
# Fixed by the process itself, not by a setting (task delivery spec 3.2).
_CI_LAYERS: dict[str, Any] = {"default": True}


async def _deliverable_layers(conn: aiosqlite.Connection, task: Task) -> dict[str, Any]:
    """The deliverable is fixed at creation; `task.created` names the default that
    filled it, else the creator sent it (task defaults spec 3.3)."""
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = 'task.created' ORDER BY id LIMIT 1",
        (task.id,),
    ) as cur:
        row = await cur.fetchone()
    defaults = (json.loads(row[0]) if row else {}).get("defaults") or {}
    source = defaults.get("deliverable")
    value = task.deliverable.value
    if source in ("project", "global"):
        return {source: value, "default": value}
    if source is not None:  # kind or built-in
        return {"default": value}
    return {"task": value, "default": value}


async def policy_layers(
    conn: aiosqlite.Connection, task: Task
) -> dict[PolicyField, dict[str, Any]]:
    """Every set layer of every policy field. Settings come from the one resolver
    (`settings_svc.setting_layers`); task layers are the owner's task input."""

    async def layers(key: str) -> dict[str, Any]:
        return await settings_svc.setting_layers(conn, task.project, key)

    independent = {
        k: IndependentReviewSetting.model_validate(v).model_dump(mode="json")
        for k, v in (await layers(settings_svc.REVIEW_KEY)).items()
    }
    if task.kind == indep.CODE_REVIEW_KIND:  # a reviewer is never reviewed again
        independent["task"] = {**independent["default"], "mode": "off"}
    auto_merge = {
        k: bool(v) for k, v in (await layers(settings_svc.AUTO_MERGE_KEY)).items()
    }
    source, value = next(
        (s, auto_merge[s]) for s in ("project", "global", "default") if s in auto_merge
    )
    decision = readiness.decide_merge(
        task,
        SettingValue(key=settings_svc.AUTO_MERGE_KEY, value=value, source=source),
    )
    return {
        PolicyField.DELIVERABLE: await _deliverable_layers(conn, task),
        PolicyField.INDEPENDENT_REVIEW: independent,
        PolicyField.REVIEW_POLICY: {
            k: ReviewPolicySetting.model_validate(v).model_dump(mode="json")
            for k, v in (await layers(settings_svc.POLICY_KEY)).items()
        },
        PolicyField.FORGE_REVIEW: {
            k: bool(v)
            for k, v in (await layers(settings_svc.FORGE_AGENTIC_KEY)).items()
        },
        PolicyField.CI: _CI_LAYERS,
        PolicyField.ACCEPTANCE: {
            k: bool(v) for k, v in (await layers(settings_svc.ACCEPTANCE_KEY)).items()
        },
        PolicyField.AUTO_MERGE: auto_merge,
        PolicyField.MERGE: merge_layers(
            deliverable=task.deliverable,
            deny_merge=decision.deny_merge,
            allow_merge=decision.allow_merge,
            auto_merge=auto_merge,
        ),
        PolicyField.BEFORE_PR: {
            k: bool(v)
            for k, v in (await layers(settings_svc.REVIEW_BEFORE_PR_KEY)).items()
        },
    }


def _full(sha: str | None) -> str | None:
    return sha.lower() if sha and len(sha) == _SHA else None


def _newest(task: Task, kind: ArtifactKind) -> ContinuationArtifact | None:
    artifacts = task.continuation.artifacts if task.continuation else []
    found = [a for a in artifacts if a.kind is kind]
    return max(found, key=lambda a: a.observed_at) if found else None


async def evidence(
    conn: aiosqlite.Connection, task: Task, forge: Delivery | None
) -> ProcessEvidence:
    """What Argus holds now. A task-reported PR that the forge did not confirm stays
    `unknown`; checks and forge reviews exist only from a forge read."""
    branch = _newest(task, ArtifactKind.BRANCH)
    reported_pr = _newest(task, ArtifactKind.PR)
    pr: PrEvidence | None = None
    checks: CheckEvidence | None = None
    forge_review: ForgeReviewEvidence | None = None
    head = delivery.task_reported_head(task)
    if forge is not None:
        forge_head = (
            _full(forge.head.sha)
            if forge.head and forge.head.source is FactOrigin.FORGE
            else None
        )
        head = forge_head or head
        pr = PrEvidence(
            ref=forge.pr,
            url=forge.pr,
            state=forge.pr_state,
            head_sha=forge_head,
            source="forge",
            observed_at=forge.checked_at,
        )
        if forge.checks and forge.checks_combined is not None:
            off_head = next((c.sha for c in forge.checks if c.sha != forge_head), None)
            checks = CheckEvidence(
                head_sha=off_head or forge_head,
                combined=forge.checks_combined,
                observed_at=forge.checked_at,
            )
        if forge.review is not None:
            forge_review = ForgeReviewEvidence(
                head_sha=forge.review.sha, approvals=forge.review.forge_reviews_for_head
            )
    elif reported_pr is not None:
        pr = PrEvidence(
            ref=reported_pr.ref,
            url=reported_pr.url,
            state=PrState.UNKNOWN,
            head_sha=_full(reported_pr.head_sha),
            source="task",
            observed_at=reported_pr.observed_at,
        )
    return ProcessEvidence(
        head_sha=_full(head),
        branch=BranchEvidence(
            ref=branch.ref,
            state=branch.state,
            head_sha=branch.head_sha,
            observed_at=branch.observed_at,
        )
        if branch is not None
        else None,
        pr=pr,
        checks=checks,
        independent_review=await _review(conn, task),
        forge_review=forge_review,
        artifact=await deliverable.publishable_artifact(conn, task.id, task.attempt)
        if task.deliverable is Deliverable.RESPONSE
        else None,
    )


async def _review(conn: aiosqlite.Connection, task: Task) -> ReviewEvidence:
    if await indep.is_waived(conn, task.id):
        return ReviewEvidence(verdict="waived")
    _, approved_head = await indep.reviewed_approval_of(conn, task.id)
    summary = await delivery._independent_review(conn, task)
    child = summary.child_task_id if summary else None
    if approved_head is not None:
        return ReviewEvidence(verdict="approve", head_sha=approved_head, child_id=child)
    if summary is None:
        return ReviewEvidence(verdict="none")
    if summary.verdict == "request_changes":
        return ReviewEvidence(
            verdict="request_changes", head_sha=summary.head_sha, child_id=child
        )
    if summary.verdict == "pending" or await indep.has_active_reviewer(conn, task.id):
        return ReviewEvidence(verdict="pending", child_id=child)
    if summary.verdict == "approve":  # superseded by a newer void or request
        return ReviewEvidence(verdict="none", child_id=child)
    return ReviewEvidence(verdict="unknown", child_id=child)


async def read_forge(
    conn: aiosqlite.Connection,
    checker: delivery.PrChecker,
    task: Task,
    *,
    fresh: bool = False,
) -> Delivery | None:
    """The forge read, outside any write transaction. A failure is an unread."""
    try:
        return await delivery.delivery_of(conn, checker, task, fresh=fresh)
    except Exception:
        log.warning("delivery read failed for task %s", task.id, exc_info=True)
        return None


async def stored_delivery(conn: aiosqlite.Connection, task_id: str) -> Delivery | None:
    """The forge read behind the stored projection, as the last refresh saw it. None
    when the task was never refreshed from a forge read (or the document no longer
    validates): consumers then know nothing about the PR, never `merged`."""
    async with conn.execute(
        "SELECT delivery_forge FROM tasks WHERE id = ?", (task_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None or not row[0]:
        return None
    try:
        return Delivery.model_validate_json(row[0])
    except ValueError:
        return None


async def refresh_stored(tx: Tx, task_id: str) -> DeliveryProcess | None:
    """Rebuild the projection at a task transition. No forge read happens inside a
    write, so the forge facts are the last stored read; their `observed_at` shows how
    old they are. A task with no delivery ladder and no projection has nothing to
    refresh."""
    task = await get_task(tx.conn, task_id)
    if task.delivery_process is None and task.deliverable not in _LADDERED:
        return None
    return await refresh(tx, task_id, await stored_delivery(tx.conn, task_id))


async def refresh_task(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    *,
    clear_unread: bool = False,
    fresh: bool = False,
) -> DeliveryProcess:
    """A forge event: read the forge, then refresh in its own write. With
    `clear_unread` a read that shows no PR of the task (or failed) drops the stored
    forge facts instead of keeping the last, so a gate never rests on a PR the forge
    no longer confirms."""
    async with db.read() as conn:
        task = await get_task(conn, task_id)
        forge = await read_forge(conn, checker, task, fresh=fresh)
    async with db.write() as tx:
        process = await refresh(tx, task_id, forge)
        if clear_unread and forge is None:
            await tx.conn.execute(
                "UPDATE tasks SET delivery_forge = NULL WHERE id = ?", (task_id,)
            )
        return process


async def current(
    db: Database, checker: delivery.PrChecker, task_id: str
) -> DeliveryProcess:
    """The stored projection; a task never refreshed is read and refreshed once."""
    async with db.read() as conn:
        stored = (await get_task(conn, task_id)).delivery_process
    return stored if stored is not None else await refresh_task(db, checker, task_id)


async def refresh(tx: Tx, task_id: str, forge: Delivery | None) -> DeliveryProcess:
    """Rebuild, store, and audit a changed effective policy revision. A forge read is
    kept beside the projection for the consumers; an unread (`None`) keeps the last."""
    task = await get_task(tx.conn, task_id)
    process = build_process(
        task_id=task.id,
        state=task.state,
        layers=await policy_layers(tx.conn, task),
        evidence=await evidence(tx.conn, task, forge),
        refreshed_at=tx.now,
    )
    before = task.delivery_process
    if before is None or before.policy.revision != process.policy.revision:
        changed = {
            name: {"source": field.source, "revision": field.revision}
            for name, field in process.policy
            if name != "revision"
            and (before is None or getattr(before.policy, name) != field)
        }
        await record(
            tx,
            _ACTOR,
            "task",
            task.id,
            REVISED_EVENT,
            {
                "from": before.policy.revision if before else None,
                "to": process.policy.revision,
                "fields": changed,
            },
        )
    # Not `updated_at`: a projection refresh is not an edit of the task.
    await tx.conn.execute(
        "UPDATE tasks SET delivery_process = ?,"
        " delivery_forge = COALESCE(?, delivery_forge) WHERE id = ?",
        (
            process.model_dump_json(),
            forge.model_dump_json() if forge is not None else None,
            task.id,
        ),
    )
    return process
