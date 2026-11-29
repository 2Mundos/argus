"""Deterministic task delivery policy and next action (docs/specs/task-delivery-process.spec.md)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from argus_core.continuation import ArtifactKind, EffectiveContinuation
from argus_core.settings import IndependentReviewSetting, ReviewPolicySetting
from argus_core.tasks import TERMINAL, Deliverable, FORGE_DELIVERABLES, TaskState

PolicySource = Literal["project", "global", "default", "task"]
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
CODE_REVIEW_KIND = "code_review"


class SettingLayer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Any
    source: PolicySource


class PolicyInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    independent_review: SettingLayer
    review_policy: SettingLayer
    auto_merge: SettingLayer
    acceptance: SettingLayer
    before_pr: SettingLayer
    deliverable: SettingLayer


class EffectivePolicyField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Any
    source: PolicySource
    revision: str


class EffectiveDeliveryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    independent_review: EffectivePolicyField
    review_policy: EffectivePolicyField
    auto_merge: EffectivePolicyField
    acceptance: EffectivePolicyField
    before_pr: EffectivePolicyField
    deliverable: EffectivePolicyField
    revision: str


class PrIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    url: str | None = None
    head_sha: str


class ProcessNextAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str
    reason: str
    args: dict[str, Any] = Field(default_factory=dict)


class DeliveryProcess(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refreshed_at: datetime
    policy: EffectiveDeliveryPolicy
    pr_identity: PrIdentity | None = None
    next_action: ProcessNextAction
    handoff_key: str | None = None
    handoff_child_id: str | None = None


def revision(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def resolve_policy(inputs: PolicyInputs) -> EffectiveDeliveryPolicy:
    """Merge setting layers into effective fields and a combined revision."""
    fields: dict[str, EffectivePolicyField] = {}
    parts: list[str] = []
    for name in (
        "independent_review",
        "review_policy",
        "auto_merge",
        "acceptance",
        "before_pr",
        "deliverable",
    ):
        layer: SettingLayer = getattr(inputs, name)
        rev = revision(layer.value)
        fields[name] = EffectivePolicyField(
            value=layer.value, source=layer.source, revision=rev
        )
        parts.append(rev)
    combined = revision(parts)
    return EffectiveDeliveryPolicy(**fields, revision=combined)


def validated_pr_identity(
    continuation: EffectiveContinuation | None,
) -> PrIdentity | None:
    if continuation is None:
        return None
    prs = [a for a in continuation.artifacts if a.kind is ArtifactKind.PR]
    if not prs:
        return None
    for art in sorted(prs, key=lambda a: a.observed_at, reverse=True):
        sha = (art.head_sha or "").lower()
        if _FULL_SHA.fullmatch(sha):
            return PrIdentity(ref=art.ref, url=art.url, head_sha=sha)
    return None


def compute_next_action(
    *,
    task_id: str,
    state: TaskState,
    kind: str,
    deliverable: Deliverable,
    policy: EffectiveDeliveryPolicy,
    pr_identity: PrIdentity | None,
    handoff_child_id: str | None = None,
) -> ProcessNextAction:
    args: dict[str, Any] = {"task_id": task_id}
    if state in TERMINAL:
        return ProcessNextAction(
            action="none", reason="the task is terminal", args=args
        )
    if state is TaskState.IN_REVIEW:
        return ProcessNextAction(
            action="wait_review",
            reason="the task waits in review or acceptance",
            args=args,
        )
    if state is not TaskState.CLAIMED:
        return ProcessNextAction(
            action="none", reason="nothing waits on a worker delivery step", args=args
        )
    review = IndependentReviewSetting.model_validate(
        policy.independent_review.value
    )
    ir_on = (
        review.mode != "off"
        and kind != CODE_REVIEW_KIND
        and deliverable in FORGE_DELIVERABLES
    )
    if deliverable not in FORGE_DELIVERABLES:
        return ProcessNextAction(
            action="send_complete",
            reason="deliverable does not require a forge PR",
            args=args,
        )
    if pr_identity is None:
        return ProcessNextAction(
            action="deliver",
            reason="no pull request with a validated full head sha",
            args=args,
        )
    args = {
        **args,
        "pr": pr_identity.url or pr_identity.ref,
        "head_sha": pr_identity.head_sha,
    }
    if not ir_on:
        return ProcessNextAction(
            action="send_complete",
            reason="independent review is off; complete when work is done",
            args=args,
        )
    if handoff_child_id:
        args["child_id"] = handoff_child_id
        return ProcessNextAction(
            action="wait_review",
            reason="independent review is running for this head",
            args=args,
        )
    return ProcessNextAction(
        action="send_complete",
        reason="validated PR; complete or end the delegate run to open review",
        args=args,
    )


def handoff_key(attempt: int, pr_identity: PrIdentity) -> str:
    return f"{attempt}:{pr_identity.head_sha}:{pr_identity.ref}"


def build_process(
    *,
    inputs: PolicyInputs,
    task_id: str,
    state: TaskState,
    kind: str,
    deliverable: Deliverable,
    continuation: EffectiveContinuation | None,
    refreshed_at: datetime,
    handoff_key: str | None = None,
    handoff_child_id: str | None = None,
) -> DeliveryProcess:
    policy = resolve_policy(inputs)
    pr_identity = validated_pr_identity(continuation)
    next_action = compute_next_action(
        task_id=task_id,
        state=state,
        kind=kind,
        deliverable=deliverable,
        policy=policy,
        pr_identity=pr_identity,
        handoff_child_id=handoff_child_id,
    )
    return DeliveryProcess(
        refreshed_at=refreshed_at,
        policy=policy,
        pr_identity=pr_identity,
        next_action=next_action,
        handoff_key=handoff_key,
        handoff_child_id=handoff_child_id,
    )


def normalize_review_policy(value: Any) -> dict[str, Any]:
    return ReviewPolicySetting.model_validate(value).model_dump()


def normalize_independent_review(value: Any) -> dict[str, Any]:
    return IndependentReviewSetting.model_validate(value).model_dump()