"""The persisted delivery process of a task (docs/specs/task-delivery-process.spec.md).

Pure: the API reads settings, task facts and forge evidence and hands them here.
Per-field precedence lives only in `resolve_field`; the steps, their skip, wait and
block reasons and the typed next action live only in `build_process`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from argus_core import tasks as _tasks
from argus_core.continuation import ArtifactState
from argus_core.delivery import CheckState, PrState
from argus_core.settings import IndependentReviewSetting
from argus_core.tasks import FORGE_DELIVERABLES, Deliverable, ProgressKind, TaskState

# What counts as a publishable artifact: one predicate, so a future `role=patch`
# joins it here (task delivery spec 3.4).
PUBLISHABLE_SUFFIXES = (".patch",)


def is_publishable(name: str) -> bool:
    return name.lower().endswith(PUBLISHABLE_SUFFIXES)


PolicySource = Literal["task", "project", "global", "default"]
# Strongest first: the first layer that is set decides the field.
PRECEDENCE: tuple[PolicySource, ...] = ("task", "project", "global", "default")


def resolve_field(layers: Mapping[str, Any]) -> tuple[PolicySource, Any]:
    """(source, value) of the strongest layer present in `layers`.

    A layer is set when its key is present (its value may be falsy). The default
    layer must be present, so every field resolves."""
    if "default" not in layers:
        raise ValueError("a policy field needs a default layer")
    source = next(s for s in PRECEDENCE if s in layers)
    return source, layers[source]


class PolicyField(StrEnum):
    DELIVERABLE = "deliverable"
    INDEPENDENT_REVIEW = "independent_review"
    REVIEW_POLICY = "review_policy"
    FORGE_REVIEW = "forge_review"
    CI = "ci"
    ACCEPTANCE = "acceptance"
    AUTO_MERGE = "auto_merge"
    MERGE = "merge"
    BEFORE_PR = "before_pr"


class EffectivePolicyField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Any
    source: PolicySource
    # SHA-256 of the canonical JSON value.
    revision: str
    # Weaker layers that were set and lost to `source`.
    shadowed: list[PolicySource] = Field(default_factory=list)


class EffectiveDeliveryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deliverable: EffectivePolicyField
    independent_review: EffectivePolicyField
    review_policy: EffectivePolicyField
    forge_review: EffectivePolicyField
    ci: EffectivePolicyField
    acceptance: EffectivePolicyField
    auto_merge: EffectivePolicyField
    merge: EffectivePolicyField
    before_pr: EffectivePolicyField
    # SHA-256 over every field's name, source and revision.
    revision: str


def revision(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def resolve_policy(
    layers: Mapping[PolicyField, Mapping[str, Any]],
) -> EffectiveDeliveryPolicy:
    fields: dict[str, EffectivePolicyField] = {}
    for name in PolicyField:
        source, value = resolve_field(layers[name])
        weaker = PRECEDENCE[PRECEDENCE.index(source) + 1 :]
        fields[name.value] = EffectivePolicyField(
            value=value,
            source=source,
            revision=revision(value),
            shadowed=[s for s in weaker if s in layers[name]],
        )
    combined = revision(
        [[name, f.source, f.revision] for name, f in sorted(fields.items())]
    )
    return EffectiveDeliveryPolicy(**fields, revision=combined)


def merge_layers(
    *,
    deliverable: Deliverable,
    deny_merge: bool,
    allow_merge: bool,
    auto_merge: Mapping[str, Any],
) -> dict[str, Any]:
    """Layers of the `merge` field (task deliverable spec 3.3.1, 3.4).

    An owner's `deny_merge` is a task layer that vetoes everything below it, then an
    owner's `allow_merge`; `delivery.auto_merge` authorizes only a `pr_merged` task."""
    layers: dict[str, Any] = {"default": False}
    if deliverable is Deliverable.PR_MERGED:
        layers.update({k: bool(v) for k, v in auto_merge.items()})
    if deny_merge:
        layers["task"] = False
    elif allow_merge:
        layers["task"] = True
    return layers


class StepKind(StrEnum):
    COMPLETION = "completion"  # the worker reports its result
    # A `response` attempt uploaded a publishable artifact: a bound PR carries it.
    ARTIFACT_PUBLISHED = "artifact_published"
    BRANCH = "branch"
    PR_OPEN = "pr_open"
    CI = "ci"
    CODE_REVIEW = "code_review"  # independent review by a different model
    FORGE_REVIEW = "forge_review"  # the forge's agentic review of the head
    MERGE = "merge"
    ACCEPTANCE = "acceptance"


class StepStatus(StrEnum):
    DONE = "done"
    WAIVED = "waived"  # an audited operator waiver, never a policy skip
    PENDING = "pending"  # someone must act
    WAITING = "waiting"  # an action is in flight
    FAILED = "failed"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"  # evidence unread or invalidated: fails closed
    SKIPPED = "skipped"  # not required by the effective policy or deliverable


# Only these satisfy a required step; SKIPPED never does.
SATISFIED = frozenset({StepStatus.DONE, StepStatus.WAIVED})


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "branch",
        "pr",
        "checks",
        "independent_review",
        "forge_review",
        "task",
        "artifact",
    ]
    ref: str | None = None
    head_sha: str | None = None
    state: str
    observed_at: datetime | None = None
    # Recorded for an older head than the current one: it proves nothing now.
    stale: bool = False


class ProcessStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: StepKind
    required: bool
    status: StepStatus
    reason: str
    # The policy field that made the step required or skipped, when one did.
    policy: PolicyField | None = None
    evidence: list[EvidenceRef] = Field(default_factory=list)


class ActionKind(StrEnum):
    NONE = "none"
    PUSH_BRANCH = "push_branch"
    OPEN_PR = "open_pr"
    WAIT_PR = "wait_pr"  # Argus opens the PR after review approves the head
    WAIT_CI = "wait_ci"
    FIX_CI = "fix_ci"
    SEND_COMPLETE = "send_complete"
    WAIT_CLAIM = "wait_claim"
    WAIT_REVIEW = "wait_review"
    ADDRESS_REVIEW = "address_review"
    WAIT_FORGE_REVIEW = "wait_forge_review"
    MERGE = "merge"
    REQUEST_MERGE = "request_merge"
    WAIT_ACCEPTANCE = "wait_acceptance"
    PUBLISH_ARTIFACT = "publish_artifact"  # the owner opens and binds the PR
    READ_EVIDENCE = "read_evidence"
    RESOLVE_BLOCK = "resolve_block"


Actor = Literal["worker", "argus", "reviewer", "owner", "none"]


class ProcessNextAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: ActionKind
    actor: Actor
    step: StepKind | None = None
    reason: str
    # The progress milestone the worker reports after acting; always a real kind.
    progress_kind: ProgressKind | None = None
    args: dict[str, Any] = Field(default_factory=dict)


class BranchEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    state: ArtifactState
    head_sha: str | None = None
    observed_at: datetime | None = None


class PrEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    url: str | None = None
    state: PrState
    head_sha: str | None = None
    source: Literal["forge", "task"]
    observed_at: datetime | None = None


class CheckEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    head_sha: str | None
    combined: CheckState
    observed_at: datetime | None = None


ReviewVerdict = Literal[
    "approve", "request_changes", "pending", "waived", "none", "unknown"
]


class ReviewEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: ReviewVerdict
    head_sha: str | None = None
    child_id: str | None = None


class ForgeReviewEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    head_sha: str | None
    approvals: int | None  # null: not read, never zero


class ArtifactEvidence(BaseModel):
    """A publishable artifact the completing attempt uploaded."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    sha256: str


class ProcessEvidence(BaseModel):
    """What Argus holds for the task. `None` means not read, which fails closed."""

    model_config = ConfigDict(extra="forbid")

    head_sha: str | None = None  # current head: forge PR head, else task-reported
    branch: BranchEvidence | None = None
    pr: PrEvidence | None = None
    checks: CheckEvidence | None = None
    independent_review: ReviewEvidence | None = None
    forge_review: ForgeReviewEvidence | None = None
    # Newest publishable artifact of the current attempt; only a response reads it.
    artifact: ArtifactEvidence | None = None


class DeliveryProcess(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refreshed_at: datetime
    policy: EffectiveDeliveryPolicy
    deliverable: Deliverable
    head_sha: str | None = None
    steps: list[ProcessStep]
    current_step: StepKind | None
    next_action: ProcessNextAction
    # Steps whose evidence names an older head than `head_sha`.
    invalidated: list[StepKind] = Field(default_factory=list)


_LADDER: dict[Deliverable, tuple[StepKind, ...]] = {
    Deliverable.BRANCH: (StepKind.BRANCH,),
    Deliverable.PR_OPEN: (StepKind.BRANCH, StepKind.PR_OPEN),
    Deliverable.PR_GREEN: (StepKind.BRANCH, StepKind.PR_OPEN, StepKind.CI),
    Deliverable.PR_MERGED: (
        StepKind.BRANCH,
        StepKind.PR_OPEN,
        StepKind.CI,
        StepKind.MERGE,
    ),
}
_CI_STATUS = {
    CheckState.SUCCESS: (StepStatus.DONE, "checks_passed"),
    CheckState.PENDING: (StepStatus.WAITING, "ci_running"),
    CheckState.FAILURE: (StepStatus.FAILED, "ci_failed"),
    CheckState.ERROR: (StepStatus.FAILED, "ci_failed"),
    CheckState.CANCELLED: (StepStatus.FAILED, "ci_cancelled"),
    CheckState.SKIPPED: (StepStatus.BLOCKED, "ci_skipped_is_not_success"),
    CheckState.UNKNOWN: (StepStatus.UNKNOWN, "ci_unknown"),
}


def _same_head(a: str | None, b: str | None) -> bool:
    return bool(a and b and len(a) == 40 and a.lower() == b.lower())


def _skipped(
    kind: StepKind, reason: str, policy: PolicyField | None = None
) -> ProcessStep:
    return ProcessStep(
        kind=kind,
        required=False,
        status=StepStatus.SKIPPED,
        reason=reason,
        policy=policy,
    )


def _off(policy: EffectiveDeliveryPolicy, field: PolicyField) -> str:
    return f"{field.value}_off_by_{getattr(policy, field.value).source}"


def _completion(state: TaskState) -> tuple[StepStatus, str]:
    if state in (TaskState.IN_REVIEW, TaskState.SUCCEEDED):
        return StepStatus.DONE, "result_reported"
    if state is TaskState.CLAIMED:
        return StepStatus.PENDING, "result_not_reported"
    if state is TaskState.BLOCKED:
        return StepStatus.BLOCKED, "task_blocked"
    if state in (TaskState.FAILED, TaskState.CANCELLED):
        return StepStatus.FAILED, f"task_{state.value}"
    return StepStatus.WAITING, "task_not_claimed"


def _branch(ev: ProcessEvidence) -> ProcessStep:
    if ev.pr is not None and ev.pr.state in (PrState.OPEN, PrState.MERGED):
        return ProcessStep(
            kind=StepKind.BRANCH,
            required=True,
            status=StepStatus.DONE,
            reason="pr_carries_branch",
            evidence=[_pr_ref(ev.pr)],
        )
    if ev.branch is None:
        return ProcessStep(
            kind=StepKind.BRANCH,
            required=True,
            status=StepStatus.PENDING,
            reason="no_branch_pushed",
        )
    ref = EvidenceRef(
        kind="branch",
        ref=ev.branch.ref,
        head_sha=ev.branch.head_sha,
        state=ev.branch.state.value,
        observed_at=ev.branch.observed_at,
    )
    if ev.branch.state in (ArtifactState.OPEN, ArtifactState.MERGED):
        status, reason = StepStatus.DONE, "branch_pushed"
    elif ev.branch.state is ArtifactState.UNKNOWN:
        status, reason = StepStatus.UNKNOWN, "branch_unread"
    else:
        status, reason = StepStatus.PENDING, "branch_not_pushed"
    return ProcessStep(
        kind=StepKind.BRANCH,
        required=True,
        status=status,
        reason=reason,
        evidence=[ref],
    )


def _pr_ref(pr: PrEvidence) -> EvidenceRef:
    return EvidenceRef(
        kind="pr",
        ref=pr.url or pr.ref,
        head_sha=pr.head_sha,
        state=pr.state.value,
        observed_at=pr.observed_at,
    )


def _pr_open(ev: ProcessEvidence, held: bool) -> ProcessStep:
    if ev.pr is None:
        status, reason = (
            (StepStatus.WAITING, "argus_opens_pr_after_review")
            if held
            else (StepStatus.PENDING, "no_pr")
        )
        return ProcessStep(
            kind=StepKind.PR_OPEN, required=True, status=status, reason=reason
        )
    status, reason = {
        PrState.OPEN: (StepStatus.DONE, "pr_open"),
        PrState.MERGED: (StepStatus.DONE, "pr_merged"),
        PrState.CLOSED: (StepStatus.BLOCKED, "pr_closed_unmerged"),
        PrState.UNKNOWN: (StepStatus.UNKNOWN, "pr_unread"),
    }[ev.pr.state]
    return ProcessStep(
        kind=StepKind.PR_OPEN,
        required=True,
        status=status,
        reason=reason,
        evidence=[_pr_ref(ev.pr)],
    )


def _ci(ev: ProcessEvidence) -> ProcessStep:
    if ev.pr is not None and ev.pr.state is PrState.MERGED:
        return ProcessStep(
            kind=StepKind.CI,
            required=True,
            status=StepStatus.DONE,
            reason="pr_merged",
            policy=PolicyField.CI,
            evidence=[_pr_ref(ev.pr)],
        )
    if ev.checks is None:
        return ProcessStep(
            kind=StepKind.CI,
            required=True,
            status=StepStatus.UNKNOWN,
            reason="ci_unread",
            policy=PolicyField.CI,
        )
    stale = not _same_head(ev.checks.head_sha, ev.head_sha)
    ref = EvidenceRef(
        kind="checks",
        head_sha=ev.checks.head_sha,
        state=ev.checks.combined.value,
        observed_at=ev.checks.observed_at,
        stale=stale,
    )
    status, reason = (
        (StepStatus.UNKNOWN, "head_moved") if stale else _CI_STATUS[ev.checks.combined]
    )
    return ProcessStep(
        kind=StepKind.CI,
        required=True,
        status=status,
        reason=reason,
        policy=PolicyField.CI,
        evidence=[ref],
    )


def _code_review(ev: ProcessEvidence) -> ProcessStep:
    review = ev.independent_review
    if review is None:
        return ProcessStep(
            kind=StepKind.CODE_REVIEW,
            required=True,
            status=StepStatus.UNKNOWN,
            reason="review_unread",
            policy=PolicyField.INDEPENDENT_REVIEW,
        )
    ref = EvidenceRef(
        kind="independent_review",
        ref=review.child_id,
        head_sha=review.head_sha,
        state=review.verdict,
    )
    if review.verdict == "waived":
        status, reason = StepStatus.WAIVED, "operator_waived"
    elif review.verdict == "approve":
        if _same_head(review.head_sha, ev.head_sha):
            status, reason = StepStatus.DONE, "approved_for_head"
        else:
            ref.stale = True
            status, reason = StepStatus.PENDING, "head_moved"
    elif review.verdict == "request_changes":
        stale = not _same_head(review.head_sha, ev.head_sha)
        ref.stale = stale
        status, reason = (
            (StepStatus.PENDING, "head_moved")
            if stale
            else (StepStatus.FAILED, "changes_requested")
        )
    elif review.verdict == "pending":
        status, reason = StepStatus.WAITING, "reviewer_running"
    elif review.verdict == "unknown":
        status, reason = StepStatus.UNKNOWN, "review_verdict_unknown"
    else:
        status, reason = StepStatus.PENDING, "review_not_started"
    return ProcessStep(
        kind=StepKind.CODE_REVIEW,
        required=True,
        status=status,
        reason=reason,
        policy=PolicyField.INDEPENDENT_REVIEW,
        evidence=[ref],
    )


def _forge_review(ev: ProcessEvidence) -> ProcessStep:
    review = ev.forge_review
    if review is None or review.approvals is None:
        return ProcessStep(
            kind=StepKind.FORGE_REVIEW,
            required=True,
            status=StepStatus.UNKNOWN,
            reason="forge_review_unread",
            policy=PolicyField.FORGE_REVIEW,
        )
    stale = not _same_head(review.head_sha, ev.head_sha)
    ref = EvidenceRef(
        kind="forge_review",
        head_sha=review.head_sha,
        state=f"{review.approvals}_for_head",
        stale=stale,
    )
    if stale:
        status, reason = StepStatus.UNKNOWN, "head_moved"
    elif review.approvals > 0:
        status, reason = StepStatus.DONE, "forge_review_on_head"
    else:
        status, reason = StepStatus.WAITING, "forge_review_required"
    return ProcessStep(
        kind=StepKind.FORGE_REVIEW,
        required=True,
        status=status,
        reason=reason,
        policy=PolicyField.FORGE_REVIEW,
        evidence=[ref],
    )


def _merge(ev: ProcessEvidence, policy: EffectiveDeliveryPolicy) -> ProcessStep:
    if ev.pr is not None and ev.pr.state is PrState.MERGED:
        status, reason = StepStatus.DONE, "pr_merged"
    elif ev.pr is not None and ev.pr.state is PrState.UNKNOWN:
        status, reason = StepStatus.UNKNOWN, "pr_unread"
    elif policy.merge.value:
        status, reason = (
            StepStatus.PENDING,
            f"merge_authorized_by_{policy.merge.source}",
        )
    elif policy.merge.source == "task":
        status, reason = StepStatus.WAITING, "merge_denied_by_task"
    else:
        status, reason = StepStatus.WAITING, "merge_not_authorized"
    return ProcessStep(
        kind=StepKind.MERGE,
        required=True,
        status=status,
        reason=reason,
        policy=PolicyField.MERGE,
        evidence=[_pr_ref(ev.pr)] if ev.pr is not None else [],
    )


def _artifact_published(art: ArtifactEvidence, ev: ProcessEvidence) -> ProcessStep:
    """The artifact's bytes are published once a PR is bound; the step never opens or
    merges one. Evidence names the artifact id and sha256 (the bytes), then the PR."""
    refs = [EvidenceRef(kind="artifact", ref=art.id, state=f"sha256:{art.sha256}")]
    if ev.pr is None:
        status, reason = StepStatus.PENDING, f"artifact_not_published:{art.name}"
    elif ev.pr.state is PrState.CLOSED:
        refs.append(_pr_ref(ev.pr))
        status, reason = StepStatus.PENDING, f"bound_pr_closed:{art.name}"
    else:  # open, merged, or bound by reconciliation after a forge read
        refs.append(_pr_ref(ev.pr))
        status, reason = StepStatus.DONE, "pr_bound"
    return ProcessStep(
        kind=StepKind.ARTIFACT_PUBLISHED,
        required=True,
        status=status,
        reason=reason,
        policy=PolicyField.DELIVERABLE,
        evidence=refs,
    )


def _acceptance(state: TaskState) -> tuple[StepStatus, str]:
    if state is TaskState.SUCCEEDED:
        return StepStatus.DONE, "accepted"
    if state is TaskState.IN_REVIEW:
        return StepStatus.WAITING, "awaiting_acceptance"
    return StepStatus.PENDING, "not_in_review"


def build_steps(
    *,
    state: TaskState,
    policy: EffectiveDeliveryPolicy,
    evidence: ProcessEvidence,
) -> list[ProcessStep]:
    """Every step in delivery order, required or skipped with its reason."""
    deliverable = Deliverable(policy.deliverable.value)
    ladder = _LADDER.get(deliverable, ())
    gated = deliverable in FORGE_DELIVERABLES
    review = IndependentReviewSetting.model_validate(policy.independent_review.value)
    ir_on = gated and review.mode != "off"
    held = ir_on and bool(policy.before_pr.value)
    self_merge = StepKind.MERGE in ladder and bool(policy.merge.value) and not ir_on

    steps: dict[StepKind, ProcessStep] = {}
    status, reason = _completion(state)
    steps[StepKind.COMPLETION] = ProcessStep(
        kind=StepKind.COMPLETION,
        required=True,
        status=status,
        reason=reason,
        evidence=[EvidenceRef(kind="task", state=state.value)],
    )
    for step in (StepKind.BRANCH, StepKind.PR_OPEN, StepKind.CI, StepKind.MERGE):
        if step not in ladder:
            steps[step] = _skipped(
                step,
                f"deliverable_{deliverable.value}_needs_no_{step.value}",
                PolicyField.DELIVERABLE,
            )
    if StepKind.BRANCH in ladder:
        steps[StepKind.BRANCH] = _branch(evidence)
    if StepKind.PR_OPEN in ladder:
        steps[StepKind.PR_OPEN] = _pr_open(evidence, held)
    if StepKind.CI in ladder:
        steps[StepKind.CI] = _ci(evidence)
    if StepKind.MERGE in ladder:
        steps[StepKind.MERGE] = _merge(evidence, policy)

    if not gated:
        why = f"deliverable_{deliverable.value}_has_no_review_gate"
        steps[StepKind.CODE_REVIEW] = _skipped(
            StepKind.CODE_REVIEW, why, PolicyField.DELIVERABLE
        )
        steps[StepKind.FORGE_REVIEW] = _skipped(
            StepKind.FORGE_REVIEW, why, PolicyField.DELIVERABLE
        )
    else:
        steps[StepKind.CODE_REVIEW] = (
            _code_review(evidence)
            if ir_on
            else _skipped(
                StepKind.CODE_REVIEW,
                _off(policy, PolicyField.INDEPENDENT_REVIEW),
                PolicyField.INDEPENDENT_REVIEW,
            )
        )
        steps[StepKind.FORGE_REVIEW] = (
            _forge_review(evidence)
            if policy.forge_review.value
            else _skipped(
                StepKind.FORGE_REVIEW,
                _off(policy, PolicyField.FORGE_REVIEW),
                PolicyField.FORGE_REVIEW,
            )
        )
    if policy.acceptance.value:
        status, reason = _acceptance(state)
        steps[StepKind.ACCEPTANCE] = ProcessStep(
            kind=StepKind.ACCEPTANCE,
            required=True,
            status=status,
            reason=reason,
            policy=PolicyField.ACCEPTANCE,
        )
    else:
        steps[StepKind.ACCEPTANCE] = _skipped(
            StepKind.ACCEPTANCE,
            _off(policy, PolicyField.ACCEPTANCE),
            PolicyField.ACCEPTANCE,
        )

    C, B, P, CI, R, F, M, A = (
        StepKind.COMPLETION,
        StepKind.BRANCH,
        StepKind.PR_OPEN,
        StepKind.CI,
        StepKind.CODE_REVIEW,
        StepKind.FORGE_REVIEW,
        StepKind.MERGE,
        StepKind.ACCEPTANCE,
    )
    if not ladder:
        order = (C, B, P, CI, R, F, M, A)
    elif held:
        order = (B, C, R, P, CI, F, M, A)
    elif self_merge:
        order = (B, P, CI, R, F, M, C, A)
    else:
        order = (B, P, CI, C, R, F, M, A)
    ordered = [steps[k] for k in order]
    if deliverable is Deliverable.RESPONSE and evidence.artifact is not None:
        # Only a response that uploaded a publishable artifact gains the step; every
        # other projection is unchanged.
        at = ordered.index(steps[C]) + 1
        ordered.insert(at, _artifact_published(evidence.artifact, evidence))
    return ordered


def current_step(steps: list[ProcessStep]) -> ProcessStep | None:
    """The first required step not satisfied; a skipped step never gates."""
    for step in steps:
        if step.required and step.status not in SATISFIED:
            return step
    return None


_ACTIONS: dict[
    tuple[StepKind, StepStatus], tuple[ActionKind, Actor, ProgressKind | None]
] = {
    (StepKind.BRANCH, StepStatus.PENDING): (
        ActionKind.PUSH_BRANCH,
        "worker",
        ProgressKind.COMMIT_CREATED,
    ),
    (StepKind.PR_OPEN, StepStatus.PENDING): (
        ActionKind.OPEN_PR,
        "worker",
        ProgressKind.PR_OPENED,
    ),
    (StepKind.PR_OPEN, StepStatus.WAITING): (ActionKind.WAIT_PR, "argus", None),
    (StepKind.CI, StepStatus.WAITING): (
        ActionKind.WAIT_CI,
        "worker",
        ProgressKind.CI_RUNNING,
    ),
    (StepKind.CI, StepStatus.FAILED): (
        ActionKind.FIX_CI,
        "worker",
        ProgressKind.CI_FAILED,
    ),
    (StepKind.CI, StepStatus.BLOCKED): (
        ActionKind.FIX_CI,
        "worker",
        ProgressKind.CI_FAILED,
    ),
    (StepKind.COMPLETION, StepStatus.PENDING): (
        ActionKind.SEND_COMPLETE,
        "worker",
        None,
    ),
    (StepKind.COMPLETION, StepStatus.WAITING): (ActionKind.WAIT_CLAIM, "argus", None),
    (StepKind.CODE_REVIEW, StepStatus.WAITING): (
        ActionKind.WAIT_REVIEW,
        "reviewer",
        None,
    ),
    (StepKind.CODE_REVIEW, StepStatus.FAILED): (
        ActionKind.ADDRESS_REVIEW,
        "worker",
        None,
    ),
    (StepKind.FORGE_REVIEW, StepStatus.WAITING): (
        ActionKind.WAIT_FORGE_REVIEW,
        "reviewer",
        None,
    ),
    (StepKind.MERGE, StepStatus.PENDING): (ActionKind.MERGE, "worker", None),
    (StepKind.MERGE, StepStatus.WAITING): (ActionKind.REQUEST_MERGE, "owner", None),
    (StepKind.ACCEPTANCE, StepStatus.WAITING): (
        ActionKind.WAIT_ACCEPTANCE,
        "owner",
        None,
    ),
    (StepKind.ARTIFACT_PUBLISHED, StepStatus.PENDING): (
        ActionKind.PUBLISH_ARTIFACT,
        "owner",
        None,
    ),
}


def next_action(
    *,
    task_id: str,
    state: TaskState,
    step: ProcessStep | None,
    evidence: ProcessEvidence,
) -> ProcessNextAction:
    args: dict[str, Any] = {"task_id": task_id}
    if evidence.pr is not None:
        args["pr"] = evidence.pr.url or evidence.pr.ref
    if evidence.head_sha:
        args["head_sha"] = evidence.head_sha
    if state in (TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED):
        return ProcessNextAction(
            action=ActionKind.NONE,
            actor="none",
            reason=f"task_{state.value}",
            args=args,
        )
    if step is None:
        return ProcessNextAction(
            action=ActionKind.NONE,
            actor="none",
            reason="every_required_step_satisfied",
            args=args,
        )
    if step.kind is StepKind.ARTIFACT_PUBLISHED and step.evidence:
        args["artifact_id"] = step.evidence[0].ref
    if step.kind is StepKind.CODE_REVIEW and step.evidence and step.evidence[0].ref:
        args["child_id"] = step.evidence[0].ref
    if state is TaskState.BLOCKED:
        return ProcessNextAction(
            action=ActionKind.RESOLVE_BLOCK,
            actor="owner",
            step=step.kind,
            reason="task_blocked",
            args=args,
        )
    if step.status is StepStatus.UNKNOWN:
        return ProcessNextAction(
            action=ActionKind.READ_EVIDENCE,
            actor="argus",
            step=step.kind,
            reason=step.reason,
            args=args,
        )
    if step.kind is StepKind.CODE_REVIEW and step.status is StepStatus.PENDING:
        # Not started, or the approval covers an older head: a completion asks for one.
        action, actor = (
            (ActionKind.SEND_COMPLETE, "worker")
            if state is TaskState.CLAIMED
            else (ActionKind.WAIT_REVIEW, "argus")
        )
        return ProcessNextAction(
            action=action, actor=actor, step=step.kind, reason=step.reason, args=args
        )
    found = _ACTIONS.get((step.kind, step.status))
    if found is None:
        return ProcessNextAction(
            action=ActionKind.RESOLVE_BLOCK,
            actor="owner",
            step=step.kind,
            reason=step.reason,
            args=args,
        )
    action, actor, progress = found
    return ProcessNextAction(
        action=action,
        actor=actor,
        step=step.kind,
        reason=step.reason,
        progress_kind=progress,
        args=args,
    )


def build_process(
    *,
    task_id: str,
    state: TaskState,
    layers: Mapping[PolicyField, Mapping[str, Any]],
    evidence: ProcessEvidence,
    refreshed_at: datetime,
) -> DeliveryProcess:
    policy = resolve_policy(layers)
    steps = build_steps(state=state, policy=policy, evidence=evidence)
    step = current_step(steps)
    return DeliveryProcess(
        refreshed_at=refreshed_at,
        policy=policy,
        deliverable=Deliverable(policy.deliverable.value),
        head_sha=evidence.head_sha,
        steps=steps,
        current_step=step.kind if step else None,
        next_action=next_action(
            task_id=task_id, state=state, step=step, evidence=evidence
        ),
        invalidated=[s.kind for s in steps if any(e.stale for e in s.evidence)],
    )


_tasks._rebuild_task_models()
