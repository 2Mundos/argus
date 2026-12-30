"""Forge readiness, merge gate checks, and post-approval settlement."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiosqlite
from argus_core.decisions import (
    POLICY_HUMAN_GATE,
    REVIEW_OPTIONS,
    Audience,
    DecisionKind,
)
from argus_core.tasks import (
    FORGE_DELIVERABLES,
    Action,
    Deliverable,
    Review,
    TaskResult,
    TaskState,
)

from argus_api.db import Database, Tx, ts
from argus_api.decisions import store as decisions
from argus_api.errors import ConflictError
from argus_api.events import record
from argus_api.tasks import continuation as cont
from argus_api.tasks import deliverable, review_policy
from argus_api.tasks.independent_review._shared import (
    _APPROVAL_LIFECYCLE_EVENTS,
    _FULL_SHA,
    AWAITING_FORGE,
    CODE_REVIEW_KIND,
    FIX_VERDICT,
    FORGE_FRESH_S,
    NO_INDEPENDENT_REVIEWER,
    NO_REVIEW_HEAD,
    PASSED_EVENT,
    REVIEW_FAILED,
    WAITING_EVENT,
    _load_settings,
    _same_pr,
    _same_sha,
    get_model_policy_path,
    has_active_reviewer,
)
from argus_api.tasks.independent_review.routing import (
    _stored,
    authors,
    child_models_clean,
)

if TYPE_CHECKING:
    from argus_api.tasks import delivery


async def holds_pr(conn: aiosqlite.Connection, row: aiosqlite.Row) -> bool:
    """True when `review.before_pr` holds this task's PR until independent review
    approves: a PR deliverable, the setting on, and no PR bound yet."""
    from argus_api.settings import service as settings_svc

    return (
        Deliverable(row["deliverable"]) in deliverable.PR_DELIVERABLES
        and not deliverable.has_pr(cont.load(row))
        and await settings_svc.review_before_pr_enabled(conn, row["project"])
    )


async def settles_alone(conn: aiosqlite.Connection, parent: aiosqlite.Row) -> bool:
    """True when an approved independent review is all the review this parent needs:
    `review=none`, acceptance off, and a deliverable (`pr_green`, `pr_merged`) that the
    forge, not the reviewer, must confirm (settings spec 3.5, deliverable spec 3.5)."""
    from argus_api.settings import service as settings_svc

    return (
        parent["state"] == TaskState.IN_REVIEW
        and Review(parent["review"]) is Review.NONE
        and Deliverable(parent["deliverable"]) in FORGE_DELIVERABLES
        and not await settings_svc.acceptance_enabled(conn, parent["project"])
    )


async def merge_continuation_due(
    conn: aiosqlite.Connection, parent: aiosqlite.Row
) -> bool:
    """True for an in-review `pr_merged` parent whose result is still held by
    `review.acceptance`, with no manual review asked, and whose own grants let the
    worker merge. Approval of the exact head hands such a parent to the merge
    continuation (`merge_resume`) before acceptance: acceptance of a `pr_merged`
    deliverable needs the merge, and the merge needs the approval, so waiting for
    acceptance first could never close (task delivery process spec 3.9)."""
    from argus_api.settings import service as settings_svc
    from argus_api.tasks import readiness
    from argus_api.tasks import service as tasks_svc

    if (
        parent["state"] != TaskState.IN_REVIEW
        or Review(parent["review"]) is not Review.NONE
        or Deliverable(parent["deliverable"]) is not Deliverable.PR_MERGED
        or not await settings_svc.acceptance_enabled(conn, parent["project"])
    ):
        return False
    task = await tasks_svc.get_task(conn, parent["id"])
    return readiness.decide_merge(
        task,
        await settings_svc.auto_merge_setting(conn, task.project),
        independent_review_required=True,
        independent_review_approved=True,
    ).may_merge


async def awaits_settlement(conn: aiosqlite.Connection, parent: aiosqlite.Row) -> bool:
    """`settles_alone` and nothing else holds the parent: no open review decision (an
    explicit request) and no active reviewer."""
    return (
        await settles_alone(conn, parent)
        and not await decisions.open_ids(
            conn, "task", parent["id"], (DecisionKind.REVIEW,)
        )
        and not await has_active_reviewer(conn, parent["id"])
    )


def forge_verdict(
    parent: aiosqlite.Row,
    forge: deliverable.ForgeRead | None,
    reviewed_head: str | None,
    now: datetime,
    *,
    reviewed_pr: str | None = None,
) -> tuple[str, str] | None:
    """None when the forge, read for this settlement, shows the deliverable met on
    the exact PR and head the reviewer approved; else (code, why). The code is
    `pr_moved` for a replacement PR, `head_moved` for a head that changed after the
    review, `forge_not_ready` otherwise. Never reads the reviewer's word as proof of
    forge state."""
    try:
        deliverable.check_accept(parent, forge)
    except ConflictError as exc:
        return "forge_not_ready", exc.details[0] if exc.details else exc.message
    seen = forge.delivery if forge is not None else None
    if seen is None or seen.head is None or not seen.head.sha:
        return "forge_not_ready", "the forge reported no head for the pull request"
    if now - seen.checked_at > timedelta(seconds=FORGE_FRESH_S):
        return "forge_not_ready", "the forge read is stale"
    if seen.stale:
        return "forge_not_ready", "the checks do not belong to the pull request head"
    if not reviewed_head:
        return "forge_not_ready", "the reviewed head is unknown"
    if reviewed_pr and not _same_pr(reviewed_pr, seen.pr):
        return "pr_moved", f"the pull request changed to {seen.pr}"
    if not _same_sha(seen.head.sha, reviewed_head):
        return "head_moved", f"the pull request head moved to {seen.head.sha[:12]}"
    return None


async def _latest_approval_event(
    conn: aiosqlite.Connection, parent_id: str
) -> tuple[str | None, dict[str, Any]]:
    marks = ",".join("?" * len(_APPROVAL_LIFECYCLE_EVENTS))
    async with conn.execute(
        f"SELECT kind, data FROM events WHERE subject_type = 'task'"  # noqa: S608
        f" AND subject_id = ? AND kind IN ({marks}) ORDER BY id DESC LIMIT 1",
        (parent_id, *_APPROVAL_LIFECYCLE_EVENTS),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None, {}
    data = json.loads(row[1]) if row[1] else {}
    return row[0], data if isinstance(data, dict) else {}


async def reviewed_approval_of(
    conn: aiosqlite.Connection, parent_id: str
) -> tuple[str | None, str | None]:
    """(pr, head_sha) of the active independent approval, else (None, None).

    A newer void, change request, retry/request, waiver, or child failure supersedes
    earlier approvals. A `review.policy_skipped` of a head counts as its approval."""
    kind, data = await _latest_approval_event(conn, parent_id)
    if kind not in (PASSED_EVENT, review_policy.SKIPPED_EVENT):
        return None, None
    pr = data.get("pr")
    head = data.get("head_sha")
    return (
        pr if isinstance(pr, str) and pr else None,
        head.lower() if isinstance(head, str) and head else None,
    )


async def reviewed_head_of(conn: aiosqlite.Connection, parent_id: str) -> str | None:
    """The head of the newest active approved independent review of the parent."""
    return (await reviewed_approval_of(conn, parent_id))[1]


async def is_waived(conn: aiosqlite.Connection, parent_id: str) -> bool:
    """True when an operator explicitly waived independent review for this task."""
    kind, _ = await _latest_approval_event(conn, parent_id)
    return kind == "review.independent_waived"


async def merge_gate_status(
    conn: aiosqlite.Connection,
    parent: aiosqlite.Row,
    *,
    pr: str | None,
    head_sha: str | None,
    policy_path: Path | None = None,
) -> tuple[bool, str | None]:
    """(allowed, block_reason) for merging `parent`'s PR at `head_sha`.

    Allows merge when `review.independent` is off, the task is a `code_review`, or an
    operator explicitly waived review. Otherwise requires an active independent
    approval matching the exact PR and exact full 40-character head SHA with proof
    that the approving child used no author model/provider."""
    from argus_api.settings import service as settings_svc

    if parent["kind"] == CODE_REVIEW_KIND:
        return True, None
    setting = await settings_svc.get_review(
        conn, policy_path or get_model_policy_path(), parent["project"]
    )
    if setting.mode == "off":
        return True, None
    kind, data = await _latest_approval_event(conn, parent["id"])
    if kind == "review.independent_waived":
        return True, None
    if parent["block_reason"] in (
        NO_INDEPENDENT_REVIEWER,
        REVIEW_FAILED,
        NO_REVIEW_HEAD,
    ):
        return False, str(parent["block_reason"])
    if await has_active_reviewer(conn, parent["id"]):
        return False, "independent_review_pending"
    if not pr or not head_sha or not _FULL_SHA.fullmatch(head_sha.strip().lower()):
        return False, NO_REVIEW_HEAD
    if kind not in (PASSED_EVENT, review_policy.SKIPPED_EVENT):
        return False, "independent_review_required"
    approved_pr = data.get("pr") if isinstance(data.get("pr"), str) else None
    approved_sha = (
        data.get("head_sha") if isinstance(data.get("head_sha"), str) else None
    )
    if not approved_pr or not _same_pr(approved_pr, pr):
        return False, "independent_review_pr_mismatch"
    if not _same_sha(approved_sha, head_sha):
        return False, "independent_review_head_mismatch"
    if kind == review_policy.SKIPPED_EVENT:
        return True, None  # the policy waived the reviewer for exactly this head
    child_id = data.get("child_id") if isinstance(data.get("child_id"), str) else None
    if not child_id:
        return False, "independent_review_same_model"
    author_models, author_providers = await authors(conn, parent["id"])
    if not await child_models_clean(
        conn,
        child_id,
        mode=setting.mode,
        author_models=author_models,
        author_providers=author_providers,
        parent_id=parent["id"],
    ):
        return False, "independent_review_same_model"
    return True, None


async def check_accept_reviewed(
    conn: aiosqlite.Connection,
    parent: aiosqlite.Row,
    forge: deliverable.ForgeRead | None,
    *,
    policy_path: Path | None = None,
) -> None:
    """Refuse accepting a code-delivering task when `review.independent` is on and
    the live PR/head on the forge does not match an independent approval."""
    from argus_api.settings import service as settings_svc

    if parent["kind"] == CODE_REVIEW_KIND:
        return
    setting = await settings_svc.get_review(
        conn, policy_path or get_model_policy_path(), parent["project"]
    )
    if setting.mode == "off" or await is_waived(conn, parent["id"]):
        return
    seen = forge.delivery if forge is not None else None
    if seen is None:
        if Deliverable(parent["deliverable"]) not in FORGE_DELIVERABLES:
            return
        raise ConflictError(
            "independent review cannot be verified without a forge read",
            code="independent_review_required",
        )
    allowed, reason = await merge_gate_status(
        conn,
        parent,
        pr=seen.pr,
        head_sha=seen.head.sha if seen.head else None,
        policy_path=policy_path,
    )
    if not allowed:
        from argus_core.delivery import PrState

        from argus_api.merge_queue_land import approved_on_forge

        if seen.pr_state is PrState.MERGED and await approved_on_forge(
            conn, parent, seen
        ):
            return
        raise ConflictError(
            f"independent review does not cover {seen.pr}"
            f" at {seen.head.sha if seen.head else 'unknown'}: {reason}",
            code=reason or "independent_review_required",
            details=[
                f"pr: {seen.pr}",
                f"head_sha: {seen.head.sha if seen.head else None}",
                f"reason: {reason}",
            ],
        )


async def settle_or_wait(
    tx: Tx,
    parent: aiosqlite.Row,
    forge: deliverable.ForgeRead | None,
    reviewed_head: str | None,
    actor: str,
    *,
    reviewed_pr: str | None = None,
) -> bool:
    """Accept an approved parent the forge shows delivered, else leave it `in_review`
    with the visible `awaiting_forge` block (re-checked by `review_settle`). A moved
    head or replacement PR is reviewed again. True when the parent succeeded."""
    from argus_api.tasks import service as tasks_svc

    verdict = forge_verdict(
        parent, forge, reviewed_head, tx.now, reviewed_pr=reviewed_pr
    )
    if verdict is None:
        await tx.conn.execute(
            "UPDATE tasks SET block_reason = NULL WHERE id = ?", (parent["id"],)
        )
        await tasks_svc._apply(
            tx, parent, Action.ACCEPT, actor, data={"notes": "independent review"}
        )
        return True
    code, why = verdict
    if code in ("head_moved", "pr_moved"):
        seen = forge.delivery if forge is not None else None
        setting, policy = await _load_settings(tx.conn, parent["project"])
        await record(
            tx,
            actor,
            "task",
            parent["id"],
            "review.independent_void",
            {
                "reason": code,
                "reviewed": reviewed_head,
                "reviewed_pr": reviewed_pr,
                "current": why,
                "current_pr": seen.pr if seen else None,
            },
        )
        await tx.conn.execute(
            "UPDATE tasks SET block_reason = NULL WHERE id = ?", (parent["id"],)
        )
        from argus_api.tasks import independent_review

        await independent_review.spawn_reviewer(
            tx,
            await tasks_svc._row(tx.conn, parent["id"]),
            pr=seen.pr if seen else None,
            head_sha=seen.head.sha if seen and seen.head else None,
            setting=setting,
            policy=policy,
            actor=actor,
            forge=forge,
        )
        return False
    async with tx.conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? ORDER BY id DESC LIMIT 1",
        (parent["id"], WAITING_EVENT),
    ) as cur:
        last = await cur.fetchone()
    seen_before = json.loads(last[0]) if last and last[0] else {}
    if parent["block_reason"] != AWAITING_FORGE or seen_before.get("why") != why:
        await tx.conn.execute(
            "UPDATE tasks SET block_reason = ?, updated_at = ? WHERE id = ?",
            (AWAITING_FORGE, ts(tx.now), parent["id"]),
        )
        await record(
            tx,
            actor,
            "task",
            parent["id"],
            WAITING_EVENT,
            {"why": why, "head_sha": reviewed_head},
        )
    return False


async def completion_forge_read(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    result: TaskResult,
    search: deliverable.PrSearch | None,
    policy_path: Path | None = None,
) -> deliverable.ForgeRead | None:
    """The forge's word on the PR a completion names, read before and outside the
    write (like find_pr). The PR facts are the stored delivery projection's, the ones
    the task view reports (`completion_refresh` stores a first read before this); only
    the changed paths at the stored head are read from the forge. For
    an approving `code_review` child, reads the parent's PR when the parent settles
    on that approval alone (`settles_alone`); for a fixing one, always. None otherwise."""
    from argus_api.settings import service as settings_svc
    from argus_api.tasks import service as tasks_svc

    if search is not None and search.match is not None and search.match.head_sha:
        return None
    async with db.read() as conn:
        row = await tasks_svc.task_row(conn, task_id)
        if row["kind"] == CODE_REVIEW_KIND:
            verdict = (result.data or {}).get("verdict")
            if not row["parent_id"] or verdict not in ("approve", FIX_VERDICT):
                return None
            parent = await tasks_svc.task_row(conn, row["parent_id"])
            # A fix is verified against the live PR whatever the parent's mode.
            if verdict == "approve" and not await settles_alone(conn, parent):
                return None
            task = await tasks_svc.get_task(conn, parent["id"])
            return await review_policy.with_files(
                conn,
                checker,
                task,
                deliverable.ForgeRead(await _stored(conn, parent["id"])),
            )
        setting = await settings_svc.get_review(
            conn, policy_path or get_model_policy_path(), row["project"]
        )
        if setting.mode == "off":
            return None
        task = (await tasks_svc.get_task(conn, task_id)).model_copy(
            update={"result": result}
        )
        return await review_policy.with_files(
            conn,
            checker,
            task,
            deliverable.ForgeRead(await _stored(conn, task_id)),
        )


async def _after_approval(
    tx: Tx,
    parent: aiosqlite.Row,
    forge: deliverable.ForgeRead | None,
    reviewed: str | None,
    reviewed_pr: str | None,
    actor: str,
) -> None:
    """What follows an approval of `reviewed` (a reviewer's, or a policy skip): a
    `human` head under enforced policy goes to a person; otherwise the parent settles
    on the forge's word, or the regular review decision opens."""
    from argus_api.tasks import service as tasks_svc

    parent_id = parent["id"]
    if parent["block_reason"] in (NO_INDEPENDENT_REVIEWER, REVIEW_FAILED):
        await tx.conn.execute(
            "UPDATE tasks SET block_reason = NULL WHERE id = ?", (parent_id,)
        )
    review = Review(parent["review"])
    have = cont.load(parent)
    open_items = (
        [i.id for i in have.checklist if i.status.value != "done"]
        if have.checklist
        else []
    )
    if human := await review_policy.human_gate(tx.conn, parent, reviewed_pr, reviewed):
        # The person merges on the forge and accepts, or rejects; Argus starts no
        # merge continuation for this head (review policy spec 3.4).
        if not await decisions.open_ids(
            tx.conn, "task", parent_id, (DecisionKind.REVIEW,)
        ):
            await decisions.open_decision(
                tx,
                subject_type="task",
                subject_id=parent_id,
                kind=DecisionKind.REVIEW,
                question=(
                    f"The review policy asks a person to decide {parent['title']!r}"
                    f" ({', '.join(human.rules) or 'default'}). Merge it on the forge"
                    " and accept, or reject."
                ),
                options=list(REVIEW_OPTIONS),
                audience=Audience.HUMAN,
                requested_by=actor,
                payload={
                    "gate": POLICY_HUMAN_GATE,
                    "rules": human.rules,
                    "pr": reviewed_pr,
                    "head_sha": reviewed,
                },
            )
        return
    # A PR that must still turn green or merge is closed by the forge's word
    # (task deliverable spec 3.5), never by this approval: without a manual review
    # to ask for, the parent settles once the forge read confirms it.
    forge_gated = Deliverable(parent["deliverable"]) in FORGE_DELIVERABLES
    if await settles_alone(tx.conn, parent) and not await decisions.open_ids(
        tx.conn, "task", parent_id, (DecisionKind.REVIEW,)
    ):
        await settle_or_wait(
            tx, parent, forge, reviewed, actor, reviewed_pr=reviewed_pr
        )
    elif (
        not await decisions.open_ids(tx.conn, "task", parent_id, (DecisionKind.REVIEW,))
        and await merge_continuation_due(tx.conn, parent)
        and forge_verdict(parent, forge, reviewed, tx.now, reviewed_pr=reviewed_pr)
        is not None
    ):
        # Not merged yet: wait for the merge continuation instead of asking for an
        # acceptance that the unmerged deliverable would refuse.
        await settle_or_wait(
            tx, parent, forge, reviewed, actor, reviewed_pr=reviewed_pr
        )
    elif review is not Review.NONE or open_items or forge_gated:
        await decisions.open_decision(
            tx,
            subject_type="task",
            subject_id=parent_id,
            kind=DecisionKind.REVIEW,
            question=(
                f"Review the result of {parent['title']!r}"
                f" (attempt {parent['attempt']})."
            ),
            options=list(REVIEW_OPTIONS),
            audience=Audience.HUMAN
            if review is Review.HUMAN
            else Audience.ORCHESTRATOR,
            requested_by=actor,
        )
    else:
        await tasks_svc._apply(
            tx, parent, Action.ACCEPT, actor, data={"notes": "independent review"}
        )
