"""Delivery handoff identity and planning (task delivery process)."""

from datetime import UTC, datetime

from argus_core.continuation import (
    ArtifactKind,
    ArtifactState,
    ContinuationArtifact,
    ContinuationPhase,
    ContinuationProvenance,
    EffectiveContinuation,
)
from argus_core.delivery import CheckState, PrState
from argus_core.delivery_dispatch import (
    DispatchAction,
    artifact_pr_identity,
    dispatch_dedupe_key,
    plan_after_approval,
    plan_after_run_ended,
)
from argus_core.delivery_handoff import PrIdentity
from argus_core.delivery_process import (
    CheckEvidence,
    DeliveryProcess,
    PolicyField,
    PrEvidence,
    ProcessEvidence,
    ReviewEvidence,
    build_process,
)
from argus_core.tasks import TaskState

HEAD = "a" * 40
OTHER = "b" * 40
PR = "https://github.com/acme/widget/pull/9"
NOW = datetime(2026, 11, 30, tzinfo=UTC)


def _cont(head: str = HEAD) -> EffectiveContinuation:
    return EffectiveContinuation(
        revision=1,
        phase=ContinuationPhase.RESUME,
        phase_source="derived",
        objective=None,
        artifacts=[
            ContinuationArtifact(
                kind=ArtifactKind.PR,
                ref=PR,
                url=PR,
                head_sha=head,
                state=ArtifactState.OPEN,
                observed_at=NOW,
                provenance=ContinuationProvenance.WORKER,
            )
        ],
        wip=None,
        interruption=None,
        checklist=[],
        checklist_state="unstructured",
        pending=[],
        decisions=[],
        environment=[],
        reconciliation=[],
        gaps=[],
    )


def _process(**kw) -> DeliveryProcess:
    ev = ProcessEvidence(
        head_sha=HEAD,
        pr=PrEvidence(
            ref=PR, url=PR, state=PrState.OPEN, head_sha=HEAD, source="forge"
        ),
        checks=CheckEvidence(head_sha=HEAD, combined=CheckState.SUCCESS),
        independent_review=None,
    )
    return build_process(
        task_id="t1",
        state=kw.get("state", TaskState.IN_REVIEW),
        layers={
            PolicyField.DELIVERABLE: {"default": "pr_merged"},
            PolicyField.INDEPENDENT_REVIEW: {"default": {"mode": "different_model"}},
            PolicyField.REVIEW_POLICY: {"default": {"mode": "off"}},
            PolicyField.FORGE_REVIEW: {"default": False},
            PolicyField.CI: {"default": True},
            PolicyField.ACCEPTANCE: {"default": True},
            PolicyField.AUTO_MERGE: {"default": False},
            PolicyField.MERGE: {"default": False},
            PolicyField.BEFORE_PR: {"default": False},
        },
        evidence=ev,
        refreshed_at=NOW,
    )


def test_artifact_pr_identity_requires_full_sha() -> None:
    assert artifact_pr_identity(_cont("abc1234")) is None
    got = artifact_pr_identity(_cont())
    assert got is not None and got.head_sha == HEAD


def test_forge_readback_refuses_head_mismatch() -> None:
    assert artifact_pr_identity(_cont(), forge_head=OTHER, forge_pr=PR) is None


def test_dispatch_dedupe_key_stable() -> None:
    a = dispatch_dedupe_key(
        task_id="t1",
        attempt=2,
        process_revision="rev",
        action=DispatchAction.REVIEW_HANDOFF,
        pr=PR,
        head_sha=HEAD,
    )
    b = dispatch_dedupe_key(
        task_id="t1",
        attempt=2,
        process_revision="rev",
        action=DispatchAction.REVIEW_HANDOFF,
        pr=PR,
        head_sha=HEAD,
    )
    assert a == b
    c = dispatch_dedupe_key(
        task_id="t1",
        attempt=3,
        process_revision="rev",
        action=DispatchAction.REVIEW_HANDOFF,
        pr=PR,
        head_sha=HEAD,
    )
    assert c != a


def test_plan_review_handoff_after_complete() -> None:
    proc = _process(state=TaskState.IN_REVIEW)
    plan = plan_after_run_ended(
        process=proc,
        end_action="complete",
        identity=artifact_pr_identity(_cont()),
        independent_review_on=True,
    )
    assert plan is not None
    assert plan.action is DispatchAction.REVIEW_HANDOFF


def test_plan_skips_non_complete_end() -> None:
    proc = _process(state=TaskState.IN_REVIEW)
    assert (
        plan_after_run_ended(
            process=proc,
            end_action="expire",
            identity=artifact_pr_identity(_cont()),
            independent_review_on=True,
        )
        is None
    )


def test_plan_merge_dispatch_when_independent_off() -> None:
    ev = ProcessEvidence(
        head_sha=HEAD,
        pr=PrEvidence(
            ref=PR, url=PR, state=PrState.OPEN, head_sha=HEAD, source="forge"
        ),
        checks=CheckEvidence(head_sha=HEAD, combined=CheckState.SUCCESS),
        independent_review=None,
    )
    proc = build_process(
        task_id="t1",
        state=TaskState.IN_REVIEW,
        layers={
            PolicyField.DELIVERABLE: {"default": "pr_merged"},
            PolicyField.INDEPENDENT_REVIEW: {"default": {"mode": "off"}},
            PolicyField.REVIEW_POLICY: {"default": {"mode": "off"}},
            PolicyField.FORGE_REVIEW: {"default": False},
            PolicyField.CI: {"default": True},
            PolicyField.ACCEPTANCE: {"default": False},
            PolicyField.AUTO_MERGE: {"default": True},
            PolicyField.MERGE: {"default": True},
            PolicyField.BEFORE_PR: {"default": False},
        },
        evidence=ev,
        refreshed_at=NOW,
    )
    plan = plan_after_run_ended(
        process=proc,
        end_action="complete",
        identity=artifact_pr_identity(_cont()),
        independent_review_on=False,
    )
    assert plan is not None
    assert plan.action is DispatchAction.MERGE_DISPATCH


def test_plan_after_approval_merge() -> None:
    ev = ProcessEvidence(
        head_sha=HEAD,
        pr=PrEvidence(
            ref=PR, url=PR, state=PrState.OPEN, head_sha=HEAD, source="forge"
        ),
        checks=CheckEvidence(head_sha=HEAD, combined=CheckState.SUCCESS),
        independent_review=ReviewEvidence(verdict="approve", head_sha=HEAD),
    )
    proc = build_process(
        task_id="t1",
        state=TaskState.IN_REVIEW,
        layers={
            PolicyField.DELIVERABLE: {"default": "pr_merged"},
            PolicyField.INDEPENDENT_REVIEW: {"default": {"mode": "different_model"}},
            PolicyField.REVIEW_POLICY: {"default": {"mode": "off"}},
            PolicyField.FORGE_REVIEW: {"default": False},
            PolicyField.CI: {"default": True},
            PolicyField.ACCEPTANCE: {"default": False},
            PolicyField.AUTO_MERGE: {"default": True},
            PolicyField.MERGE: {"default": True},
            PolicyField.BEFORE_PR: {"default": False},
        },
        evidence=ev,
        refreshed_at=NOW,
    )
    identity = PrIdentity(pr=PR, head_sha=HEAD)
    plan = plan_after_approval(
        process=proc,
        identity=identity,
        independent_review_on=True,
    )
    assert plan is not None
    assert plan.action is DispatchAction.MERGE_DISPATCH
