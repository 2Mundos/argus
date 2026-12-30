"""What will decide whether a task can finish, as facts on the task read
(worker lifecycle spec 3.7).

These are DECISIONS, not hints. `decide_merge` is authoritative; the NanoClaw
TypeScript copies `taskAuthorizesMerge` / `taskDeniesMerge` / `taskMayMerge`
(integrations/nanoclaw/argus-merge-auth.ts) are checked against it, as is
`forgeReviewPolicy` (argus-forge-review.ts) against `forge_review_policy`. Both sides
run the cases in packages/worker-tools/fixtures/merge-decision/cases.json, so a parity
break fails in both languages. The claim delivers the same two inputs (`auto_merge`,
`forge_agentic_review_required`), resolved by the same settings functions.
"""

from collections.abc import Collection
from typing import Literal

from argus_core.delivery import CheckState, Delivery, PrState
from argus_core.settings import SettingValue
from argus_core.tasks import Deliverable, PromptTrust, Task
from pydantic import BaseModel

from argus_api.tasks.delivery import combine_checks

ForgeReview = Literal["required", "off"]


class MergeDecision(BaseModel):
    """Whether this task's own merge is authorized, and what decided it."""

    authorized: bool
    # Authorized and `repository:write`: a read-only task never merges (taskMayMerge).
    may_merge: bool
    deliverable: Deliverable
    # Effective `delivery.auto_merge` and the layer that set it.
    auto_merge: bool
    auto_merge_source: Literal["project", "global", "default"]
    # `input.delivery.allow_merge`; false when prompt_trust is "worker" (never authority).
    allow_merge: bool
    # Owner-authored `input.delivery.deny_merge: true`: vetoes every grant (never worker input).
    deny_merge: bool
    # Which input granted the merge, when one did.
    granted_by: Literal["auto_merge", "allow_merge"] | None


def decide_merge(
    task: Task,
    auto_merge: SettingValue,
    *,
    independent_review_required: bool = False,
    independent_review_approved: bool = False,
) -> MergeDecision:
    enabled = bool(auto_merge.value)
    by_setting = enabled and task.deliverable is Deliverable.PR_MERGED
    delivery = task.input.get("delivery") if isinstance(task.input, dict) else None
    allow = (
        task.prompt_trust is not PromptTrust.WORKER
        and isinstance(delivery, dict)
        and delivery.get("allow_merge") is True
    )
    deny = (
        task.prompt_trust is not PromptTrust.WORKER
        and isinstance(delivery, dict)
        and delivery.get("deny_merge") is True
    )
    by_setting = by_setting and not deny
    allow = allow and not deny
    authorized = by_setting or allow
    review_ok = not independent_review_required or independent_review_approved
    return MergeDecision(
        authorized=authorized,
        may_merge=authorized
        and review_ok
        and "repository:write" in task.required_capabilities,
        deliverable=task.deliverable,
        auto_merge=enabled,
        auto_merge_source="project"
        if auto_merge.source == "project"
        else ("global" if auto_merge.source == "global" else "default"),
        allow_merge=allow,
        deny_merge=deny,
        granted_by="auto_merge" if by_setting else ("allow_merge" if allow else None),
    )


def forge_review_policy(required: bool) -> ForgeReview:
    return "required" if required else "off"


class PrGate(BaseModel):
    """What the PR readiness gate (`argus-task pr-ready`) would report, from the
    delivery snapshot. Landing requires the agentic report when configured."""

    pr: str
    pr_state: PrState
    head_sha: str | None
    ready: bool
    reasons: list[str]
    review_policy: ForgeReview
    approvals_for_head: int | None


_CI_REASONS = {
    CheckState.PENDING: "ci_running",
    CheckState.FAILURE: "ci_failed",
    CheckState.UNKNOWN: "ci_unknown",
}


def pr_gate(
    delivery: Delivery,
    review: ForgeReview,
    replaced: Collection[str] | None = None,
) -> PrGate:
    """`replaced`: the checks the merge queue stands in for, when it lands this PR. They
    are not looked at, and without other checks there is nothing to wait for."""
    reasons: list[str] = []
    checks, combined = delivery.checks, delivery.checks_combined
    if replaced is not None:
        checks = [c for c in checks if c.name not in replaced]
        # A list that was not read in full may miss a check that failed.
        unread = {"statuses", "check_runs", "truncated_checks"} & set(delivery.partial)
        combined = (
            combine_checks(checks)
            if checks and not unread
            else CheckState.UNKNOWN
            if unread
            else CheckState.SUCCESS
        )
    approvals = delivery.review.forge_reviews_for_head if delivery.review else None
    if delivery.pr_state is PrState.OPEN:
        if not checks and replaced is None:
            reasons.append("ci_missing")
        elif combined in _CI_REASONS:
            reasons.append(_CI_REASONS[combined])
        elif any(c.required and c.state is CheckState.SKIPPED for c in checks):
            # A required gate that did not run is not a pass.
            reasons.append("ci_required_skipped")
        if replaced is not None:
            if delivery.required_gates and set(
                delivery.required_gates.contexts
            ).difference(replaced, (c.name for c in checks)):
                reasons.append("ci_missing")
            if {
                "reviews",
                "review_comments",
                "truncated_reviews",
                "required_gates",
            } & set(delivery.partial):
                reasons.append("review_unread")
            evidence = delivery.review
            if evidence and evidence.approved_by is not None:
                approvals = len(evidence.approved_by)
            if evidence and evidence.changes_requested:
                reasons.append("changes_requested")
            count = (
                evidence.agentic_finding_count
                if evidence and delivery.head and evidence.sha == delivery.head.sha
                else None
            )
            if count:
                reasons.append("review_findings")
            elif review == "required" and count is None:
                reasons.append("review_required")
        elif review == "required" and not approvals:
            reasons.append("review_required")
        if delivery.merge and delivery.merge.mergeable is False:
            reasons.append("not_mergeable")
    return PrGate(
        pr=delivery.pr,
        pr_state=delivery.pr_state,
        head_sha=delivery.head.sha if delivery.head else None,
        ready=delivery.pr_state is PrState.OPEN and not reasons,
        reasons=reasons,
        review_policy=review,
        approvals_for_head=approvals,
    )
