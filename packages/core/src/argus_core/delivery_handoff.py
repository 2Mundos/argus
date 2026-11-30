"""Server-owned delivery handoff keys and plans (task delivery process open items).

Pure: no I/O. The API records dispatches and reconciles them against the forge."""

from __future__ import annotations

import hashlib
import re
from enum import StrEnum
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from argus_core.continuation import ArtifactKind, EffectiveContinuation
from argus_core.delivery_process import (
    ActionKind,
    DeliveryProcess,
    StepKind,
    StepStatus,
)

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


class DispatchAction(StrEnum):
    REVIEW_HANDOFF = "review_handoff"
    MERGE_DISPATCH = "merge_dispatch"


class PrIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    url: str | None = None
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")


def validated_pr_identity(
    continuation: EffectiveContinuation | None,
    *,
    forge_head: str | None = None,
    forge_pr: str | None = None,
) -> PrIdentity | None:
    """Structured PR + full head from task artifacts, optionally confirmed by the forge.

    Without a forge read, the newest PR artifact with a full sha wins. With forge
    fields, the task head must equal the forge head or the identity is refused."""
    if continuation is None:
        return None
    prs = [a for a in continuation.artifacts if a.kind is ArtifactKind.PR]
    if not prs:
        return None
    art = max(prs, key=lambda a: a.observed_at)
    sha = (art.head_sha or "").lower()
    if not _FULL_SHA.fullmatch(sha):
        return None
    if forge_head is not None:
        live = forge_head.lower()
        if not _FULL_SHA.fullmatch(live) or live != sha:
            return None
    if forge_pr is not None and art.ref and not _same_pr(art.ref, forge_pr):
        return None
    return PrIdentity(ref=art.ref, url=art.url, head_sha=sha)


def _same_pr(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    left = a.strip().rstrip("/").lower()
    right = b.strip().rstrip("/").lower()
    if left == right:
        return True
    # A bare number (`450`, `#450`) names the PR a URL ends with.
    for num, url in ((left.lstrip("#"), right), (right.lstrip("#"), left)):
        if num.isdigit() and "/" in url and url.rsplit("/", 1)[-1] == num:
            return True
    return False


def dispatch_dedupe_key(
    *,
    task_id: str,
    attempt: int,
    process_revision: str,
    action: DispatchAction | str,
    pr: str,
    head_sha: str,
) -> str:
    """Stable id for one handoff or merge dispatch at an exact head."""
    material = "|".join(
        (
            task_id,
            str(attempt),
            process_revision,
            str(action),
            pr.rstrip("/").lower(),
            head_sha.lower(),
        )
    )
    return hashlib.sha256(material.encode()).hexdigest()


RunEndAction = Literal[
    "complete",
    "fail",
    "block",
    "expire",
    "release",
    "requeue",
    "cancel",
]

RUN_END_ACTIONS: frozenset[str] = frozenset(
    (
        "complete",
        "fail",
        "block",
        "expire",
        "release",
        "requeue",
        "cancel",
    )
)


def as_run_end_action(end_action: str) -> RunEndAction | None:
    """Narrow a worker or claim end string to a known run-end action."""
    if end_action not in RUN_END_ACTIONS:
        return None
    return cast(RunEndAction, end_action)


class HandoffPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: DispatchAction
    reason: str
    pr: str
    head_sha: str


def plan_after_run_ended(
    *,
    process: DeliveryProcess | None,
    end_action: RunEndAction,
    identity: PrIdentity | None,
    independent_review_on: bool,
) -> HandoffPlan | None:
    """Whether a worker run end should enqueue server-owned delivery work.

    Uses the delivery projection only, not worker prose. Review handoff applies after
    a successful completion that left independent review pending; merge dispatch when
    the projection's next action is merge for the worker."""
    if identity is None or process is None:
        return None
    if not independent_review_on:
        if (
            end_action == "complete"
            and process.next_action.action is ActionKind.MERGE
            and process.next_action.actor == "worker"
        ):
            return HandoffPlan(
                action=DispatchAction.MERGE_DISPATCH,
                reason="merge_step_pending_for_worker",
                pr=identity.url or identity.ref,
                head_sha=identity.head_sha,
            )
        return None
    step = next((s for s in process.steps if s.kind is StepKind.CODE_REVIEW), None)
    if step is None or not step.required:
        return None
    if end_action != "complete":
        return None
    if step.status is StepStatus.DONE:
        return None
    if step.status not in (
        StepStatus.PENDING,
        StepStatus.UNKNOWN,
        StepStatus.WAITING,
    ):
        return None
    if process.next_action.action not in (
        ActionKind.WAIT_REVIEW,
        ActionKind.SEND_COMPLETE,
        ActionKind.READ_EVIDENCE,
    ):
        return None
    return HandoffPlan(
        action=DispatchAction.REVIEW_HANDOFF,
        reason="independent_review_after_worker_run",
        pr=identity.url or identity.ref,
        head_sha=identity.head_sha,
    )


def plan_after_approval(
    *,
    process: DeliveryProcess | None,
    identity: PrIdentity | None,
    independent_review_on: bool,
) -> HandoffPlan | None:
    """Enqueue an authorized worker merge after independent review approves.

    The projection must name merge for the worker on the approved head; Argus never
    merges from this path, it only requeues once all forge gates pass in reconcile."""
    if not independent_review_on or identity is None or process is None:
        return None
    merge_step = next((s for s in process.steps if s.kind is StepKind.MERGE), None)
    if merge_step is None or not merge_step.required:
        return None
    if merge_step.status not in (
        StepStatus.PENDING,
        StepStatus.UNKNOWN,
        StepStatus.WAITING,
    ):
        return None
    if process.next_action.action is not ActionKind.MERGE:
        return None
    if process.next_action.actor != "worker":
        return None
    return HandoffPlan(
        action=DispatchAction.MERGE_DISPATCH,
        reason="merge_after_independent_approval",
        pr=identity.url or identity.ref,
        head_sha=identity.head_sha,
    )
