"""Server-owned delivery handoff when a worker run ends without COMPLETE
(task delivery process spec 3.8).

Pure: no I/O. The API reads the forge, then applies the plan in one write."""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from argus_core.continuation import ArtifactKind, EffectiveContinuation
from argus_core.delivery_process import (
    ActionKind,
    DeliveryProcess,
    StepKind,
    StepStatus,
)

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


class HandoffRefusal(StrEnum):
    """Why a run end did not enter the review handoff: one precise reason."""

    REVIEW_OFF = "review_off"  # no independent review gates this task
    FORGE_UNREAD = "forge_unread"  # no fresh forge read of the task's own PR
    NO_PR_IDENTITY = "no_pr_identity"  # no PR artifact, or no full reported head
    WRONG_PR = "wrong_pr"  # the forge read another PR than the task's artifact
    HEAD_MOVED = "head_moved"  # the forge head is not the reported head
    PR_NOT_OPEN = "pr_not_open"
    REVIEW_NOT_PENDING = "review_not_pending"
    CHECKS_FAILED = "checks_failed"  # the worker fixes CI first
    NOT_HANDOFF_STEP = "not_handoff_step"  # the projection names other work


class PrIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pr: str  # the PR URL
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


def _same_pr(a: str | None, b: str | None) -> bool:
    return bool(a and b and a.rstrip("/").lower() == b.rstrip("/").lower())


def reported_pr_identity(
    continuation: EffectiveContinuation | None,
) -> PrIdentity | HandoffRefusal:
    """The task's own structured PR and head, before any forge read.

    The newest PR artifact names the PR; the head is that artifact's head or else the
    newest reported commit, from structured milestones, never from prose."""
    arts = continuation.artifacts if continuation else []
    prs = [a for a in arts if a.kind is ArtifactKind.PR and a.url]
    commits = [a for a in arts if a.kind is ArtifactKind.COMMIT and a.head_sha]
    if not prs:
        return HandoffRefusal.NO_PR_IDENTITY
    art = max(prs, key=lambda a: a.observed_at)
    head = art.head_sha or (
        max(commits, key=lambda a: a.observed_at).head_sha if commits else None
    )
    if not head or not _FULL_SHA.fullmatch(head.lower()):
        return HandoffRefusal.NO_PR_IDENTITY
    return PrIdentity(pr=art.url or "", head_sha=head.lower())


def validated_pr_identity(
    continuation: EffectiveContinuation | None,
    *,
    forge_pr: str,
    forge_head: str | None,
) -> PrIdentity | HandoffRefusal:
    """The task's own structured PR and head, confirmed by an independent forge read:
    both must equal the forge."""
    reported = reported_pr_identity(continuation)
    if isinstance(reported, HandoffRefusal):
        return reported
    if not _same_pr(reported.pr, forge_pr):
        return HandoffRefusal.WRONG_PR
    if (forge_head or "").lower() != reported.head_sha:
        return HandoffRefusal.HEAD_MOVED
    return PrIdentity(pr=forge_pr, head_sha=reported.head_sha)


# Next actions after which review may start: the worker would only report, or wait.
_HANDOFF_ACTIONS = frozenset(
    (
        ActionKind.SEND_COMPLETE,
        ActionKind.WAIT_CI,
        ActionKind.WAIT_REVIEW,
        ActionKind.READ_EVIDENCE,
    )
)


def plan_handoff(
    *,
    process: DeliveryProcess,
    identity: PrIdentity | HandoffRefusal,
    pr_open: bool,
) -> PrIdentity | HandoffRefusal:
    """Whether a worker run that ended without COMPLETE enters the pre-merge review.

    Reads the forge-confirmed identity and the delivery projection only, never worker
    prose. Returns the identity to review, or a refusal naming exactly one reason."""
    if isinstance(identity, HandoffRefusal):
        return identity
    if not pr_open:
        return HandoffRefusal.PR_NOT_OPEN
    step = next((s for s in process.steps if s.kind is StepKind.CODE_REVIEW), None)
    if step is None or not step.required or step.status is StepStatus.DONE:
        return HandoffRefusal.REVIEW_NOT_PENDING
    if process.next_action.action is ActionKind.FIX_CI:
        return HandoffRefusal.CHECKS_FAILED
    if process.next_action.action not in _HANDOFF_ACTIONS:
        return HandoffRefusal.NOT_HANDOFF_STEP
    return identity
