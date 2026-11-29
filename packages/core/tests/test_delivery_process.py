"""Delivery process policy and next action (docs/specs/task-delivery-process.spec.md)."""

from datetime import UTC, datetime

import pytest
from argus_core.continuation import (
    ArtifactKind,
    ArtifactState,
    Continuation,
    ContinuationArtifact,
    ContinuationProvenance,
    effective,
)
from argus_core.delivery_process import (
    PolicyInputs,
    SettingLayer,
    build_process,
    compute_next_action,
    resolve_policy,
    revision,
    validated_pr_identity,
)
from argus_core.tasks import Deliverable, TaskState


def _inputs(**over: object) -> PolicyInputs:
    base = {
        "independent_review": SettingLayer(
            value={"mode": "off", "max_rounds": 3, "max_reviewer_failures": 2,
                   "max_repairs": 0, "verify_findings": "off"},
            source="global",
        ),
        "review_policy": SettingLayer(
            value={"mode": "off", "default": "standard", "rules": []}, source="default"
        ),
        "auto_merge": SettingLayer(value=False, source="default"),
        "acceptance": SettingLayer(value=True, source="global"),
        "before_pr": SettingLayer(value=False, source="default"),
        "deliverable": SettingLayer(value="pr_merged", source="project"),
    }
    base.update(over)
    return PolicyInputs.model_validate(base)


def _policy(**over: object) -> PolicyInputs:
    return _inputs(**over)


def test_project_over_global_precedence_in_sources() -> None:
    got = resolve_policy(
        _policy(
            auto_merge=SettingLayer(value=True, source="project"),
            acceptance=SettingLayer(value=False, source="global"),
        )
    )
    assert got.auto_merge.source == "project"
    assert got.auto_merge.value is True
    assert got.acceptance.source == "global"


def test_combined_revision_changes_when_settings_change() -> None:
    first = resolve_policy(_policy()).revision
    second = resolve_policy(
        _policy(
            auto_merge=SettingLayer(value=True, source="project"),
        )
    ).revision
    assert first != second


def test_revision_is_stable_for_the_same_value() -> None:
    a = revision({"mode": "off", "max_rounds": 3})
    b = revision({"max_rounds": 3, "mode": "off"})
    assert a == b


@pytest.mark.parametrize(
    ("state", "ir_mode", "deliverable", "have_pr", "handoff", "want_action"),
    [
        (TaskState.CLAIMED, "off", Deliverable.PR_MERGED, False, None, "deliver"),
        (TaskState.CLAIMED, "different_model", Deliverable.PR_MERGED, True, None, "send_complete"),
        (TaskState.CLAIMED, "different_model", Deliverable.PR_MERGED, True, "child-1", "wait_review"),
        (TaskState.IN_REVIEW, "different_model", Deliverable.PR_MERGED, True, None, "wait_review"),
        (TaskState.SUCCEEDED, "different_model", Deliverable.PR_MERGED, True, None, "none"),
    ],
)
def test_next_action_table(
    state: TaskState,
    ir_mode: str,
    deliverable: Deliverable,
    have_pr: bool,
    handoff: str | None,
    want_action: str,
) -> None:
    policy = resolve_policy(
        _policy(
            independent_review=SettingLayer(
                value={
                    "mode": ir_mode,
                    "max_rounds": 3,
                    "max_reviewer_failures": 2,
                    "max_repairs": 0,
                    "verify_findings": "off",
                },
                source="global",
            )
        )
    )
    pr = None
    if have_pr:
        pr = validated_pr_identity(
            effective(
                Continuation(
                    artifacts=[
                        ContinuationArtifact(
                            kind=ArtifactKind.PR,
                            ref="450",
                            url="https://github.com/acme/r/pull/450",
                            head_sha="a" * 40,
                            state=ArtifactState.OPEN,
                            provenance=ContinuationProvenance.WORKER,
                            observed_at=datetime.now(UTC),
                            attempt=1,
                        )
                    ]
                ),
                [],
            )
        )
    nxt = compute_next_action(
        task_id="t1",
        state=state,
        kind="generic",
        deliverable=deliverable,
        policy=policy,
        pr_identity=pr,
        handoff_child_id=handoff,
    )
    assert nxt.action == want_action


def test_short_head_sha_is_not_validated_pr_identity() -> None:
    cont = effective(
        Continuation(
            artifacts=[
                ContinuationArtifact(
                    kind=ArtifactKind.PR,
                    ref="1",
                    head_sha="abc1234",
                    state=ArtifactState.OPEN,
                    provenance=ContinuationProvenance.WORKER,
                    observed_at=datetime.now(UTC),
                )
            ]
        ),
        [],
    )
    assert validated_pr_identity(cont) is None


def test_build_process_roundtrip() -> None:
    proc = build_process(
        inputs=_policy(),
        task_id="t1",
        state=TaskState.CLAIMED,
        kind="generic",
        deliverable=Deliverable.PR_MERGED,
        continuation=None,
        refreshed_at=datetime.now(UTC),
    )
    assert proc.next_action.action == "deliver"
    assert proc.policy.revision == resolve_policy(_policy()).revision