"""The delivery process projection (docs/specs/task-delivery-process.spec.md)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from argus_core.continuation import ArtifactState
from argus_core.delivery import CheckState, PrState
from argus_core.delivery_process import (
    SATISFIED,
    ActionKind,
    ArtifactEvidence,
    BranchEvidence,
    CheckEvidence,
    ForgeReviewEvidence,
    PolicyField,
    PrEvidence,
    ProcessEvidence,
    ReviewEvidence,
    StepKind,
    StepStatus,
    build_process,
    is_publishable,
    merge_layers,
    resolve_field,
    resolve_policy,
)
from argus_core.tasks import Deliverable, ProgressKind, TaskState

NOW = datetime(2026, 11, 30, tzinfo=UTC)
HEAD = "a" * 40
OLD = "b" * 40
PR = "https://github.com/acme/widget/pull/9"


def layers(**override: dict[str, Any]) -> dict[PolicyField, dict[str, Any]]:
    base: dict[PolicyField, dict[str, Any]] = {
        PolicyField.DELIVERABLE: {"default": "pr_merged"},
        PolicyField.INDEPENDENT_REVIEW: {"default": {"mode": "different_model"}},
        PolicyField.REVIEW_POLICY: {"default": {"mode": "off"}},
        PolicyField.FORGE_REVIEW: {"default": False},
        PolicyField.CI: {"default": True},
        PolicyField.ACCEPTANCE: {"default": True},
        PolicyField.AUTO_MERGE: {"default": False},
        PolicyField.MERGE: {"default": False},
        PolicyField.BEFORE_PR: {"default": False},
    }
    return {**base, **{PolicyField(k): v for k, v in override.items()}}


def green(**review: Any) -> ProcessEvidence:
    """A pushed branch with an open PR, green checks and an approval, all on HEAD."""
    return ProcessEvidence(
        head_sha=HEAD,
        branch=BranchEvidence(ref="argus/x", state=ArtifactState.OPEN),
        pr=PrEvidence(
            ref=PR, url=PR, state=PrState.OPEN, head_sha=HEAD, source="forge"
        ),
        checks=CheckEvidence(head_sha=HEAD, combined=CheckState.SUCCESS),
        independent_review=ReviewEvidence(
            **({"verdict": "approve", "head_sha": HEAD} | review)
        ),
        forge_review=ForgeReviewEvidence(head_sha=HEAD, approvals=1),
    )


def process(
    evidence: ProcessEvidence,
    state: TaskState = TaskState.IN_REVIEW,
    **override: dict[str, Any],
):
    return build_process(
        task_id="t1",
        state=state,
        layers=layers(**override),
        evidence=evidence,
        refreshed_at=NOW,
    )


def step(proc, kind: StepKind):
    return next(s for s in proc.steps if s.kind is kind)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({"task": 1, "project": 2, "global": 3, "default": 4}, ("task", 1)),
        ({"project": 2, "global": 3, "default": 4}, ("project", 2)),
        ({"global": 3, "default": 4}, ("global", 3)),
        ({"default": 4}, ("default", 4)),
        # A set layer wins even when its value is falsy.
        ({"project": False, "global": True, "default": True}, ("project", False)),
        ({"task": None, "default": 4}, ("task", None)),
        ({"global": 0, "default": 4}, ("global", 0)),
    ],
)
def test_resolve_field_precedence(given, expected) -> None:
    assert resolve_field(given) == expected


def test_resolve_field_needs_a_default() -> None:
    with pytest.raises(ValueError, match="default"):
        resolve_field({"project": 1})


def test_policy_records_source_revision_and_shadowed_layers() -> None:
    policy = resolve_policy(
        layers(auto_merge={"project": True, "global": False, "default": False})
    )
    assert policy.auto_merge.value is True
    assert policy.auto_merge.source == "project"
    assert policy.auto_merge.shadowed == ["global", "default"]
    same_value_other_source = resolve_policy(
        layers(auto_merge={"global": True, "default": False})
    )
    # Same value, other layer: the field revision holds, the policy revision moves.
    assert same_value_other_source.auto_merge.revision == policy.auto_merge.revision
    assert same_value_other_source.revision != policy.revision
    assert resolve_policy(layers()).revision == resolve_policy(layers()).revision


@pytest.mark.parametrize(
    ("deliverable", "deny", "allow", "auto", "expected"),
    [
        (Deliverable.PR_MERGED, False, False, {"default": False}, ("default", False)),
        (
            Deliverable.PR_MERGED,
            False,
            False,
            {"project": True, "default": False},
            ("project", True),
        ),
        (
            Deliverable.PR_MERGED,
            False,
            False,
            {"global": True, "default": False},
            ("global", True),
        ),
        # auto_merge authorizes only pr_merged.
        (
            Deliverable.PR_GREEN,
            False,
            False,
            {"global": True, "default": False},
            ("default", False),
        ),
        (Deliverable.PR_GREEN, False, True, {"default": False}, ("task", True)),
        # An explicit deny vetoes every grant.
        (
            Deliverable.PR_MERGED,
            True,
            True,
            {"project": True, "default": False},
            ("task", False),
        ),
        (
            Deliverable.PR_MERGED,
            True,
            False,
            {"global": True, "default": False},
            ("task", False),
        ),
    ],
)
def test_merge_field_layers(deliverable, deny, allow, auto, expected) -> None:
    got = merge_layers(
        deliverable=deliverable, deny_merge=deny, allow_merge=allow, auto_merge=auto
    )
    assert resolve_field(got) == expected


REQUIRED = {
    Deliverable.RESPONSE: {StepKind.COMPLETION, StepKind.ACCEPTANCE},
    Deliverable.KNOWLEDGE: {StepKind.COMPLETION, StepKind.ACCEPTANCE},
    Deliverable.ARTIFACT: {StepKind.COMPLETION, StepKind.ACCEPTANCE},
    Deliverable.SUBTASKS: {StepKind.COMPLETION, StepKind.ACCEPTANCE},
    Deliverable.BRANCH: {StepKind.COMPLETION, StepKind.BRANCH, StepKind.ACCEPTANCE},
    Deliverable.PR_OPEN: {
        StepKind.COMPLETION,
        StepKind.BRANCH,
        StepKind.PR_OPEN,
        StepKind.ACCEPTANCE,
    },
    Deliverable.PR_GREEN: {
        StepKind.COMPLETION,
        StepKind.BRANCH,
        StepKind.PR_OPEN,
        StepKind.CI,
        StepKind.CODE_REVIEW,
        StepKind.ACCEPTANCE,
    },
    Deliverable.PR_MERGED: {
        StepKind.COMPLETION,
        StepKind.BRANCH,
        StepKind.PR_OPEN,
        StepKind.CI,
        StepKind.CODE_REVIEW,
        StepKind.MERGE,
        StepKind.ACCEPTANCE,
    },
}


@pytest.mark.parametrize("deliverable", list(Deliverable))
def test_every_deliverable_lists_every_step(deliverable: Deliverable) -> None:
    proc = process(
        green(), deliverable={"task": deliverable.value, "default": "response"}
    )
    assert proc.deliverable is deliverable
    assert {s.kind for s in proc.steps} == set(StepKind) - {StepKind.ARTIFACT_PUBLISHED}
    assert {s.kind for s in proc.steps if s.required} == REQUIRED[deliverable]
    for s in proc.steps:
        assert s.required or (s.status is StepStatus.SKIPPED and s.reason)


@pytest.mark.parametrize(
    ("override", "kind", "reason"),
    [
        (
            {
                "independent_review": {
                    "project": {"mode": "off"},
                    "default": {"mode": "different_model"},
                }
            },
            StepKind.CODE_REVIEW,
            "independent_review_off_by_project",
        ),
        (
            {"forge_review": {"default": False}},
            StepKind.FORGE_REVIEW,
            "forge_review_off_by_default",
        ),
        (
            {"acceptance": {"global": False, "default": True}},
            StepKind.ACCEPTANCE,
            "acceptance_off_by_global",
        ),
    ],
)
def test_policy_off_is_an_explicit_skip(override, kind, reason) -> None:
    s = step(process(green(), **override), kind)
    assert (s.required, s.status, s.reason) == (False, StepStatus.SKIPPED, reason)
    assert s.policy is not None


def test_review_steps_stay_distinct() -> None:
    proc = process(green(), forge_review={"project": True, "default": False})
    kinds = [s.kind for s in proc.steps if s.required]
    for k in (
        StepKind.CI,
        StepKind.CODE_REVIEW,
        StepKind.FORGE_REVIEW,
        StepKind.ACCEPTANCE,
    ):
        assert kinds.count(k) == 1
    assert step(proc, StepKind.FORGE_REVIEW).status is StepStatus.DONE


@pytest.mark.parametrize(
    ("combined", "status", "satisfied"),
    [
        (CheckState.SUCCESS, StepStatus.DONE, True),
        (CheckState.PENDING, StepStatus.WAITING, False),
        (CheckState.FAILURE, StepStatus.FAILED, False),
        (CheckState.ERROR, StepStatus.FAILED, False),
        (CheckState.CANCELLED, StepStatus.FAILED, False),
        (CheckState.SKIPPED, StepStatus.BLOCKED, False),
        (CheckState.UNKNOWN, StepStatus.UNKNOWN, False),
    ],
)
def test_ci_state_mapping(combined, status, satisfied) -> None:
    ev = green().model_copy(
        update={"checks": CheckEvidence(head_sha=HEAD, combined=combined)}
    )
    proc = process(ev)
    ci = step(proc, StepKind.CI)
    assert ci.status is status
    assert (ci.status in SATISFIED) is satisfied
    if not satisfied:
        assert proc.current_step is StepKind.CI


def test_skipped_never_satisfies_a_required_gate() -> None:
    assert StepStatus.SKIPPED not in SATISFIED
    ev = green().model_copy(
        update={"checks": CheckEvidence(head_sha=HEAD, combined=CheckState.SKIPPED)}
    )
    proc = process(ev)
    assert proc.current_step is StepKind.CI
    assert proc.next_action.action is ActionKind.FIX_CI
    assert step(proc, StepKind.CI).reason == "ci_skipped_is_not_success"


@pytest.mark.parametrize(
    ("update", "kind", "reason"),
    [
        ({"checks": None}, StepKind.CI, "ci_unread"),
        ({"independent_review": None}, StepKind.CODE_REVIEW, "review_unread"),
        (
            {"independent_review": ReviewEvidence(verdict="unknown")},
            StepKind.CODE_REVIEW,
            "review_verdict_unknown",
        ),
        (
            {
                "pr": PrEvidence(
                    ref=PR, state=PrState.UNKNOWN, head_sha=HEAD, source="task"
                )
            },
            StepKind.PR_OPEN,
            "pr_unread",
        ),
        (
            {
                "branch": BranchEvidence(ref="argus/x", state=ArtifactState.UNKNOWN),
                "pr": None,
            },
            StepKind.BRANCH,
            "branch_unread",
        ),
        (
            {"forge_review": ForgeReviewEvidence(head_sha=HEAD, approvals=None)},
            StepKind.FORGE_REVIEW,
            "forge_review_unread",
        ),
        ({"forge_review": None}, StepKind.FORGE_REVIEW, "forge_review_unread"),
    ],
)
def test_unread_evidence_fails_closed(update, kind, reason) -> None:
    proc = process(
        green().model_copy(update=update),
        forge_review={"project": True, "default": False},
    )
    s = step(proc, kind)
    assert (s.status, s.reason) == (StepStatus.UNKNOWN, reason)
    assert proc.current_step is kind
    assert proc.next_action.action is ActionKind.READ_EVIDENCE
    assert proc.next_action.actor == "argus"


def test_everything_on_head_leaves_acceptance() -> None:
    proc = process(green(), merge={"project": True, "default": False})
    assert proc.current_step is StepKind.MERGE
    assert proc.next_action.action is ActionKind.MERGE
    merged = green().model_copy(
        update={
            "pr": PrEvidence(
                ref=PR, url=PR, state=PrState.MERGED, head_sha=HEAD, source="forge"
            )
        }
    )
    proc = process(merged)
    assert proc.current_step is StepKind.ACCEPTANCE
    assert proc.next_action.action is ActionKind.WAIT_ACCEPTANCE
    done = process(merged, state=TaskState.SUCCEEDED)
    assert done.current_step is None
    assert done.next_action.action is ActionKind.NONE


def test_moved_head_invalidates_approval_and_checks() -> None:
    ev = green().model_copy(update={"head_sha": OLD.replace("b", "c")})
    proc = process(ev, forge_review={"project": True, "default": False})
    for kind in (StepKind.CI, StepKind.CODE_REVIEW, StepKind.FORGE_REVIEW):
        s = step(proc, kind)
        assert s.status not in SATISFIED
        assert s.reason == "head_moved"
        assert all(e.stale for e in s.evidence)
    assert set(proc.invalidated) == {
        StepKind.CI,
        StepKind.CODE_REVIEW,
        StepKind.FORGE_REVIEW,
    }
    assert proc.current_step is StepKind.CI
    assert proc.next_action.action is ActionKind.READ_EVIDENCE


def test_moved_head_turns_a_change_request_into_a_new_review() -> None:
    ev = green(verdict="request_changes", head_sha=OLD)
    proc = process(ev, state=TaskState.CLAIMED)
    review = step(proc, StepKind.CODE_REVIEW)
    assert (review.status, review.reason) == (StepStatus.PENDING, "head_moved")
    on_head = process(green(verdict="request_changes"), state=TaskState.CLAIMED)
    assert step(on_head, StepKind.CODE_REVIEW).status is StepStatus.FAILED


@pytest.mark.parametrize(
    ("update", "state", "action", "progress"),
    [
        (
            {"branch": None, "pr": None},
            TaskState.CLAIMED,
            ActionKind.PUSH_BRANCH,
            ProgressKind.COMMIT_CREATED,
        ),
        ({"pr": None}, TaskState.CLAIMED, ActionKind.OPEN_PR, ProgressKind.PR_OPENED),
        (
            {"checks": CheckEvidence(head_sha=HEAD, combined=CheckState.PENDING)},
            TaskState.CLAIMED,
            ActionKind.WAIT_CI,
            ProgressKind.CI_RUNNING,
        ),
        (
            {"checks": CheckEvidence(head_sha=HEAD, combined=CheckState.FAILURE)},
            TaskState.CLAIMED,
            ActionKind.FIX_CI,
            ProgressKind.CI_FAILED,
        ),
        ({}, TaskState.CLAIMED, ActionKind.SEND_COMPLETE, None),
        (
            {"independent_review": ReviewEvidence(verdict="pending")},
            TaskState.IN_REVIEW,
            ActionKind.WAIT_REVIEW,
            None,
        ),
        (
            {
                "independent_review": ReviewEvidence(
                    verdict="request_changes", head_sha=HEAD
                )
            },
            TaskState.IN_REVIEW,
            ActionKind.ADDRESS_REVIEW,
            None,
        ),
        ({}, TaskState.IN_REVIEW, ActionKind.REQUEST_MERGE, None),
        ({}, TaskState.BLOCKED, ActionKind.RESOLVE_BLOCK, None),
    ],
)
def test_ladder_next_action(update, state, action, progress) -> None:
    proc = process(green().model_copy(update=update), state=state)
    assert proc.next_action.action is action
    assert proc.next_action.progress_kind == progress
    assert proc.next_action.args["task_id"] == "t1"


def test_merge_denied_by_task_names_the_owner() -> None:
    proc = process(green(), merge={"task": False, "project": True, "default": False})
    merge = step(proc, StepKind.MERGE)
    assert (merge.status, merge.reason) == (StepStatus.WAITING, "merge_denied_by_task")
    assert proc.next_action.action is ActionKind.REQUEST_MERGE
    assert proc.next_action.actor == "owner"


def test_review_before_pr_holds_the_pr_for_argus() -> None:
    ev = green(verdict="none", head_sha=None).model_copy(
        update={"pr": None, "checks": None}
    )
    proc = process(
        ev, state=TaskState.CLAIMED, before_pr={"project": True, "default": False}
    )
    order = [s.kind for s in proc.steps if s.required]
    assert order.index(StepKind.CODE_REVIEW) < order.index(StepKind.PR_OPEN)
    assert proc.next_action.action is ActionKind.SEND_COMPLETE
    approved = process(
        green().model_copy(update={"pr": None, "checks": None}),
        before_pr={"project": True, "default": False},
    )
    assert approved.current_step is StepKind.PR_OPEN
    assert approved.next_action.action is ActionKind.WAIT_PR
    assert approved.next_action.actor == "argus"


def test_self_merge_completes_after_the_merge() -> None:
    proc = process(
        green().model_copy(update={"independent_review": None}),
        state=TaskState.CLAIMED,
        independent_review={
            "project": {"mode": "off"},
            "default": {"mode": "different_model"},
        },
        merge={"project": True, "default": False},
    )
    order = [s.kind for s in proc.steps if s.required]
    assert order.index(StepKind.MERGE) < order.index(StepKind.COMPLETION)
    assert proc.next_action.action is ActionKind.MERGE


ART = ArtifactEvidence(id="art-1", name="fix.patch", sha256="d" * 64)


def test_publishable_is_one_predicate() -> None:
    assert is_publishable("fix.patch") and is_publishable("FIX.PATCH")
    assert not is_publishable("report.md") and not is_publishable("patch")


def response(evidence: ProcessEvidence, **kw: Any):
    return process(
        evidence,
        deliverable={"task": "response", "default": "response"},
        acceptance={"default": False},
        **kw,
    )


def test_a_response_artifact_adds_a_pending_step_until_a_pr_is_bound() -> None:
    proc = response(ProcessEvidence(artifact=ART))
    gate = step(proc, StepKind.ARTIFACT_PUBLISHED)
    assert (gate.required, gate.status) == (True, StepStatus.PENDING)
    assert gate.reason == "artifact_not_published:fix.patch"
    assert [(e.kind, e.ref, e.state) for e in gate.evidence] == [
        ("artifact", "art-1", f"sha256:{'d' * 64}")
    ]
    assert proc.current_step is StepKind.ARTIFACT_PUBLISHED
    assert (proc.next_action.action, proc.next_action.actor) == (
        ActionKind.PUBLISH_ARTIFACT,
        "owner",
    )
    assert proc.next_action.args["artifact_id"] == "art-1"

    bound = ProcessEvidence(artifact=ART, pr=green().pr)
    gate = step(response(bound), StepKind.ARTIFACT_PUBLISHED)
    assert (gate.status, gate.reason) == (StepStatus.DONE, "pr_bound")
    assert [e.kind for e in gate.evidence] == ["artifact", "pr"]
    assert response(bound).current_step is None

    closed = green().pr.model_copy(update={"state": PrState.CLOSED})
    gate = step(
        response(ProcessEvidence(artifact=ART, pr=closed)), StepKind.ARTIFACT_PUBLISHED
    )
    assert gate.status is StepStatus.PENDING


def test_the_artifact_step_only_exists_for_a_response() -> None:
    for d in set(Deliverable) - {Deliverable.RESPONSE}:
        proc = process(
            ProcessEvidence(artifact=ART),
            deliverable={"task": d.value, "default": "response"},
        )
        assert StepKind.ARTIFACT_PUBLISHED not in {s.kind for s in proc.steps}
    proc = response(ProcessEvidence())
    assert StepKind.ARTIFACT_PUBLISHED not in {s.kind for s in proc.steps}
    assert step(proc, StepKind.BRANCH).reason == "deliverable_response_needs_no_branch"
