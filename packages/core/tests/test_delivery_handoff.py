"""Run-end review handoff planner (task delivery process spec 3.8)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from argus_core.continuation import (
    ArtifactKind,
    ContinuationArtifact,
    ContinuationProvenance,
    EffectiveContinuation,
)
from argus_core.delivery_handoff import (
    HandoffRefusal,
    PrIdentity,
    plan_handoff,
    validated_pr_identity,
)
from argus_core.delivery_process import (
    ActionKind,
    DeliveryProcess,
    ProcessNextAction,
    ProcessStep,
    StepKind,
    StepStatus,
)

PR = "https://github.com/acme/demo/pull/450"
HEAD = "a" * 40
T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _art(kind: ArtifactKind, ref: str, at: int, **kw: str) -> ContinuationArtifact:
    return ContinuationArtifact(
        kind=kind,
        ref=ref,
        provenance=ContinuationProvenance.WORKER,
        observed_at=T0 + timedelta(minutes=at),
        **kw,  # type: ignore[arg-type] - url / head_sha only
    )


def _cont(*arts: ContinuationArtifact) -> EffectiveContinuation:
    return EffectiveContinuation.model_construct(artifacts=list(arts))


REPORTED = _cont(
    _art(ArtifactKind.COMMIT, "b" * 40, 0, head_sha="b" * 40),
    _art(ArtifactKind.COMMIT, HEAD, 1, head_sha=HEAD),
    _art(ArtifactKind.PR, "450", 2, url=PR),
)


@pytest.mark.parametrize(
    ("continuation", "forge_pr", "forge_head", "expected"),
    [
        (REPORTED, PR, HEAD, PrIdentity(pr=PR, head_sha=HEAD)),
        (REPORTED, PR + "/", HEAD.upper(), PrIdentity(pr=PR + "/", head_sha=HEAD)),
        (None, PR, HEAD, HandoffRefusal.NO_PR_IDENTITY),
        (
            _cont(_art(ArtifactKind.PR, "450", 0, url=PR)),
            PR,
            HEAD,
            HandoffRefusal.NO_PR_IDENTITY,
        ),
        (
            _cont(_art(ArtifactKind.COMMIT, HEAD, 0, head_sha=HEAD)),
            PR,
            HEAD,
            HandoffRefusal.NO_PR_IDENTITY,
        ),
        (
            _cont(
                _art(ArtifactKind.COMMIT, "abc1234", 0, head_sha="abc1234"),
                _art(ArtifactKind.PR, "450", 1, url=PR),
            ),
            PR,
            HEAD,
            HandoffRefusal.NO_PR_IDENTITY,
        ),
        (
            REPORTED,
            "https://github.com/other/demo/pull/450",
            HEAD,
            HandoffRefusal.WRONG_PR,
        ),
        (REPORTED, PR, "b" * 40, HandoffRefusal.HEAD_MOVED),
        (REPORTED, PR, None, HandoffRefusal.HEAD_MOVED),
    ],
)
def test_identity_needs_structured_pr_and_head_equal_to_the_forge(
    continuation: EffectiveContinuation | None,
    forge_pr: str,
    forge_head: str | None,
    expected: PrIdentity | HandoffRefusal,
) -> None:
    got = validated_pr_identity(continuation, forge_pr=forge_pr, forge_head=forge_head)
    assert got == expected


def _process(
    action: ActionKind,
    review: StepStatus | None = StepStatus.PENDING,
    *,
    required: bool = True,
) -> DeliveryProcess:
    steps = (
        []
        if review is None
        else [
            ProcessStep(
                kind=StepKind.CODE_REVIEW, required=required, status=review, reason="x"
            )
        ]
    )
    return DeliveryProcess.model_construct(
        steps=steps,
        next_action=ProcessNextAction.model_construct(action=action),
    )


IDENTITY = PrIdentity(pr=PR, head_sha=HEAD)


@pytest.mark.parametrize(
    ("process", "identity", "pr_open", "expected"),
    [
        (_process(ActionKind.SEND_COMPLETE), IDENTITY, True, IDENTITY),
        (_process(ActionKind.WAIT_CI), IDENTITY, True, IDENTITY),
        (
            _process(ActionKind.SEND_COMPLETE),
            HandoffRefusal.HEAD_MOVED,
            True,
            HandoffRefusal.HEAD_MOVED,
        ),
        (
            _process(ActionKind.SEND_COMPLETE),
            IDENTITY,
            False,
            HandoffRefusal.PR_NOT_OPEN,
        ),
        (
            _process(ActionKind.SEND_COMPLETE, None),
            IDENTITY,
            True,
            HandoffRefusal.REVIEW_NOT_PENDING,
        ),
        (
            _process(ActionKind.SEND_COMPLETE, StepStatus.DONE),
            IDENTITY,
            True,
            HandoffRefusal.REVIEW_NOT_PENDING,
        ),
        (
            _process(ActionKind.SEND_COMPLETE, required=False),
            IDENTITY,
            True,
            HandoffRefusal.REVIEW_NOT_PENDING,
        ),
        (_process(ActionKind.FIX_CI), IDENTITY, True, HandoffRefusal.CHECKS_FAILED),
        (
            _process(ActionKind.PUSH_BRANCH),
            IDENTITY,
            True,
            HandoffRefusal.NOT_HANDOFF_STEP,
        ),
        (_process(ActionKind.MERGE), IDENTITY, True, HandoffRefusal.NOT_HANDOFF_STEP),
    ],
)
def test_plan_names_exactly_one_reason_or_the_identity_to_review(
    process: DeliveryProcess,
    identity: PrIdentity | HandoffRefusal,
    pr_open: bool,
    expected: PrIdentity | HandoffRefusal,
) -> None:
    got = plan_handoff(process=process, identity=identity, pr_open=pr_open)
    assert got == expected
