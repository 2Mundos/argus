"""Review child completion and reviewer-fix handling."""

from __future__ import annotations

import json
from typing import Any

import aiosqlite
from argus_core.decisions import (
    REVIEW_OPTIONS,
    REVIEWER_FAILED_GATE,
    ROUNDS_EXHAUSTED_GATE,
    Audience,
    DecisionKind,
)
from argus_core.settings import IndependentReviewSetting
from argus_core.tasks import (
    TaskResult,
    TaskState,
)

from argus_api import model_policy
from argus_api.db import Tx
from argus_api.decisions import store as decisions
from argus_api.events import record
from argus_api.tasks import deliverable
from argus_api.tasks.independent_review._shared import (
    _FULL_SHA,
    AWAITING_PR_OPEN,
    CODE_REVIEW_KIND,
    FIX_PUSHED_EVENT,
    FIX_VERDICT,
    NO_INDEPENDENT_REVIEWER,
    PASSED_EVENT,
    REVIEW_FAILED,
    _block,
    _child_already_processed,
    _child_facts,
    _delivery_refs,
    _same_pr,
    _same_sha,
    _send_findings,
    open_manual_review,
    review_rounds,
)
from argus_api.tasks.independent_review.routing import (
    _accounts,
    authors,
    child_models_clean,
    executor_not_run,
)
from argus_api.tasks.independent_review.settlement import _after_approval, holds_pr
from argus_api.tasks.independent_review.verification import spawn_verifier


async def _fix_refused(
    tx: Tx, parent: aiosqlite.Row, child: aiosqlite.Row, reason: str, actor: str
) -> None:
    """A fix Argus cannot attribute or verify never counts as reviewed: the reviewer's
    verdict is void and a manual review decides (no automatic respawn, no loop)."""
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        "review.independent_void",
        {"reason": reason, "child_id": child["id"]},
    )
    await open_manual_review(tx, parent, REVIEWER_FAILED_GATE, actor)


async def _on_fix_pushed(
    tx: Tx,
    parent: aiosqlite.Row,
    child: aiosqlite.Row,
    child_input: dict[str, Any],
    data: dict[str, Any],
    *,
    forge: deliverable.ForgeRead | None,
    setting: IndependentReviewSetting,
    policy: model_policy.Policy,
    actor: str,
) -> None:
    """The reviewer pushed a correction: record who fixed what, invalidate any older
    approval, and schedule a fresh review of the exact new head by another model.
    The fixer never approves its own change."""
    expected_pr = child_input.get("pr")
    old_head = child_input.get("head_sha")
    new_head = data.get("fixed_head_sha")
    new_head = new_head.strip().lower() if isinstance(new_head, str) else None
    if (
        not new_head
        or not _FULL_SHA.fullmatch(new_head)
        or not old_head
        or not _same_sha(data.get("head_sha"), old_head)
        or _same_sha(new_head, old_head)
    ):
        await _fix_refused(tx, parent, child, "fix_head_invalid", actor)
        return
    seen = forge.delivery if forge is not None else None
    forge_pr = seen.pr if seen is not None else None
    forge_sha = (
        seen.head.sha.lower()
        if seen is not None and seen.head is not None and seen.head.sha
        else None
    )
    if not forge_pr or not forge_sha:
        await _fix_refused(tx, parent, child, "fix_unverified", actor)
        return
    if expected_pr and not _same_pr(expected_pr, forge_pr):
        await _fix_refused(tx, parent, child, "fix_pr_mismatch", actor)
        return
    if forge_sha != new_head:
        await _fix_refused(tx, parent, child, "fix_head_mismatch", actor)
        return
    child_models, child_providers = await authors(tx.conn, child["id"])
    if len(child_models) != 1:
        # Which model wrote the fix must be exact: none or several is ambiguous.
        await _fix_refused(tx, parent, child, "fix_provenance_unclear", actor)
        return
    findings = data.get("findings")
    tests = data.get("tests")
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        FIX_PUSHED_EVENT,
        {
            "child_id": child["id"],
            "pr": forge_pr,
            "old_head_sha": old_head,
            "new_head_sha": new_head,
            "fix_models": sorted(child_models),
            "fix_providers": sorted(child_providers),
            "findings": findings if isinstance(findings, list) else [],
            "tests": tests if isinstance(tests, list) else [],
        },
    )
    rounds = await review_rounds(tx.conn, parent["id"])
    if rounds >= setting.max_rounds:
        await decisions.open_decision(
            tx,
            subject_type="task",
            subject_id=parent["id"],
            kind=DecisionKind.REVIEW,
            question=(
                f"Independent review exhausted {setting.max_rounds} rounds for"
                f" {parent['title']!r}; the last fix ({new_head}) is unreviewed."
                " Accept or reject?"
            ),
            options=list(REVIEW_OPTIONS),
            audience=Audience.HUMAN,
            requested_by=actor,
        )
        await record(
            tx,
            actor,
            "task",
            parent["id"],
            "review.independent_escalated",
            {"child_id": child["id"], "rounds": rounds},
        )
        return
    from argus_api.tasks import independent_review

    await independent_review.spawn_reviewer(
        tx,
        parent,
        pr=forge_pr,
        head_sha=new_head,
        setting=setting,
        policy=policy,
        actor=actor,
        forge=forge,
        replace_child_id=child["id"],
    )


async def on_review_child_complete(
    tx: Tx,
    child: aiosqlite.Row,
    result: TaskResult,
    *,
    setting: IndependentReviewSetting,
    policy: model_policy.Policy,
    actor: str,
    forge: deliverable.ForgeRead | None = None,
) -> None:
    """Apply the child's verdict to the parent (proof-checked, idempotent per child).
    `forge` is the read of the parent's PR made before the write (`completion_forge_read`)."""
    from argus_api.tasks import independent_review
    from argus_api.tasks import service as tasks_svc

    parent_id = child["parent_id"]
    if not parent_id:
        return
    parent = await tasks_svc._row(tx.conn, parent_id)
    if parent["state"] != TaskState.IN_REVIEW:
        return
    # Ignore stale (superseded) children when a newer code_review child exists.
    async with tx.conn.execute(
        "SELECT id FROM tasks WHERE parent_id = ? AND kind = ?"
        " ORDER BY rowid DESC LIMIT 1",
        (parent_id, CODE_REVIEW_KIND),
    ) as cur:
        latest = await cur.fetchone()
    if latest is not None and latest["id"] != child["id"]:
        return
    if await _child_already_processed(tx.conn, parent_id, child["id"]):
        return
    data = result.data or {}
    verdict = data.get("verdict")
    findings = data.get("findings") or []
    head_sha = data.get("head_sha")
    child_input = json.loads(child["input"] or "{}")
    author_models, author_providers = await authors(tx.conn, parent_id)
    if not await child_models_clean(
        tx.conn,
        child["id"],
        mode=setting.mode,
        author_models=author_models,
        author_providers=author_providers,
        parent_id=parent_id,
    ):
        await record(
            tx,
            actor,
            "task",
            parent_id,
            "review.independent_void",
            {"reason": "same_model", "child_id": child["id"]},
        )
        # Prefer a different model next time.
        child_models, _ = await authors(tx.conn, child["id"])
        # The void reviewer's accounts may serve an author model under another
        # name; do not pick them again.
        await independent_review.spawn_reviewer(
            tx,
            parent,
            pr=child_input.get("pr"),
            head_sha=child_input.get("head_sha"),
            setting=setting,
            policy=policy,
            actor=actor,
            forge=forge,
            exclude_models=author_models | child_models,
            exclude_accounts=await _accounts(tx.conn, child["id"]),
            replace_child_id=child["id"],
        )
        return

    if await executor_not_run(tx.conn, child):
        # The paired executor never ran: the harness reviewed by itself, so the
        # verdict is void. Select again without this alternative.
        child_facts = await _child_facts(tx.conn, child)
        await record(
            tx,
            actor,
            "task",
            parent_id,
            "review.independent_void",
            {
                "reason": "executor_not_run",
                "child_id": child["id"],
                "alternative": child_facts["alternative"],
            },
        )
        await independent_review.spawn_reviewer(
            tx,
            parent,
            pr=child_input.get("pr"),
            head_sha=child_input.get("head_sha"),
            setting=setting,
            policy=policy,
            actor=actor,
            forge=forge,
            exclude_alternatives={child_facts["alternative"]}
            if child_facts["alternative"]
            else None,
            exclude_accounts=await _accounts(tx.conn, child["id"]),
            replace_child_id=child["id"],
        )
        return

    if verdict == FIX_VERDICT:
        await _on_fix_pushed(
            tx,
            parent,
            child,
            child_input,
            data,
            forge=forge,
            setting=setting,
            policy=policy,
            actor=actor,
        )
        return

    if verdict == "approve":
        # PR identity and head_sha must exactly match both what this reviewer was
        # assigned and what the parent / forge currently delivers.
        parent_result = (
            TaskResult.model_validate_json(parent["result"])
            if parent["result"]
            else TaskResult(summary=".")
        )
        parent_pr, parent_sha = _delivery_refs(parent, parent_result)
        expected_pr = child_input.get("pr")
        expected_sha = child_input.get("head_sha")
        seen = forge.delivery if forge is not None else None
        forge_pr = seen.pr if seen is not None else None
        forge_sha = (
            seen.head.sha.lower()
            if seen is not None and seen.head is not None and seen.head.sha
            else None
        )
        current_pr = forge_pr or parent_pr or expected_pr
        current_sha = (
            forge_sha
            if (forge_sha and (not current_pr or _same_pr(forge_pr, current_pr)))
            else parent_sha
        )
        if expected_pr and parent_pr and not _same_pr(expected_pr, parent_pr):
            await record(
                tx,
                actor,
                "task",
                parent_id,
                "review.independent_void",
                {
                    "reason": "pr_mismatch",
                    "child_id": child["id"],
                    "reviewed_pr": expected_pr,
                    "current_pr": parent_pr,
                },
            )
            await independent_review.spawn_reviewer(
                tx,
                parent,
                pr=current_pr,
                head_sha=current_sha,
                setting=setting,
                policy=policy,
                actor=actor,
                forge=forge,
                replace_child_id=child["id"],
            )
            return
        if expected_pr and forge_pr and not _same_pr(expected_pr, forge_pr):
            await record(
                tx,
                actor,
                "task",
                parent_id,
                "review.independent_void",
                {
                    "reason": "pr_mismatch",
                    "child_id": child["id"],
                    "reviewed_pr": expected_pr,
                    "current_pr": forge_pr,
                },
            )
            await independent_review.spawn_reviewer(
                tx,
                parent,
                pr=forge_pr,
                head_sha=forge_sha,
                setting=setting,
                policy=policy,
                actor=actor,
                forge=forge,
                replace_child_id=child["id"],
            )
            return
        if expected_sha and (not head_sha or not _same_sha(head_sha, expected_sha)):
            await record(
                tx,
                actor,
                "task",
                parent_id,
                "review.independent_void",
                {
                    "reason": "head_mismatch",
                    "child_id": child["id"],
                    "reviewed": head_sha,
                    "expected": expected_sha,
                    "current": current_sha or expected_sha,
                },
            )
            await independent_review.spawn_reviewer(
                tx,
                parent,
                pr=current_pr,
                head_sha=current_sha or expected_sha,
                setting=setting,
                policy=policy,
                actor=actor,
                forge=forge,
                replace_child_id=child["id"],
            )
            return
        if current_sha and (not head_sha or not _same_sha(head_sha, current_sha)):
            # Stale review of an older head: spawn again.
            await record(
                tx,
                actor,
                "task",
                parent_id,
                "review.independent_void",
                {
                    "reason": "head_mismatch",
                    "child_id": child["id"],
                    "reviewed": head_sha,
                    "current": current_sha,
                },
            )
            await independent_review.spawn_reviewer(
                tx,
                parent,
                pr=current_pr,
                head_sha=current_sha,
                setting=setting,
                policy=policy,
                actor=actor,
                forge=forge,
                replace_child_id=child["id"],
            )
            return
        if parent["block_reason"] in (NO_INDEPENDENT_REVIEWER, REVIEW_FAILED):
            await tx.conn.execute(
                "UPDATE tasks SET block_reason = NULL WHERE id = ?", (parent_id,)
            )
        reviewed = (head_sha or expected_sha or "").lower() or None
        reviewed_pr = expected_pr or parent_pr or forge_pr
        await record(
            tx,
            actor,
            "task",
            parent_id,
            PASSED_EVENT,
            {
                "child_id": child["id"],
                "verdict": "approve",
                "head_sha": reviewed,
                **({"pr": reviewed_pr} if reviewed_pr else {}),
            },
        )
        if reviewed and reviewed_pr is None and await holds_pr(tx.conn, parent):
            # The PR waits for this approval; Argus opens it after the write.
            await _block(tx, parent, AWAITING_PR_OPEN, actor, head_sha=reviewed)
            return
        await _after_approval(tx, parent, forge, reviewed, reviewed_pr, actor)
        return

    if verdict != "request_changes":
        # No usable verdict: a manual review settles the parent.
        await record(
            tx,
            actor,
            "task",
            parent_id,
            "review.independent_void",
            {"reason": "no_verdict", "child_id": child["id"]},
        )
        await open_manual_review(tx, parent, REVIEWER_FAILED_GATE, actor)
        return

    if verdict == "request_changes":
        # Count prior request_changes rounds plus this one.
        rounds = await review_rounds(tx.conn, parent_id)
        listed = findings if isinstance(findings, list) else [findings]
        verifier_id = None
        if setting.verify_findings != "off" and (
            setting.verify_findings == "observe" or rounds < setting.max_rounds
        ):
            verifier_id = await spawn_verifier(
                tx,
                parent,
                child,
                [f for f in listed if isinstance(f, dict)],
                child_input,
                setting=setting,
                policy=policy,
                actor=actor,
            )
        if rounds >= setting.max_rounds:
            await decisions.open_decision(
                tx,
                subject_type="task",
                subject_id=parent_id,
                kind=DecisionKind.REVIEW,
                question=(
                    f"Independent review exhausted {setting.max_rounds} rounds for"
                    f" {parent['title']!r}. Accept or reject?"
                ),
                options=list(REVIEW_OPTIONS),
                audience=Audience.HUMAN,
                requested_by=actor,
                payload={
                    "gate": ROUNDS_EXHAUSTED_GATE,
                    "child_id": child["id"],
                    "rounds": rounds,
                },
            )
            await record(
                tx,
                actor,
                "task",
                parent_id,
                "review.independent_escalated",
                {"child_id": child["id"], "rounds": rounds},
            )
            return
        if verifier_id is not None and setting.verify_findings == "enforce":
            return  # the verdict waits for the verifier (spec 3.4)
        await _send_findings(tx, parent, child, listed, rounds, actor)
        return
