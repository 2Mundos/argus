"""The persisted delivery process: policy layers, evidence, audit (task delivery
process spec)."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from argus_api import main as _main  # noqa: F401 - loads the app import order
from argus_api.db import ts
from argus_api.events import record
from argus_api.settings import service as settings_svc
from argus_api.tasks import delivery_process as proc
from argus_api.tasks import independent_review as indep
from argus_api.tasks import readiness
from argus_api.tasks.reads import get_task
from argus_core.delivery import (
    CheckState,
    Delivery,
    DeliveryCheck,
    DeliveryReviewEvidence,
    FactOrigin,
    PrState,
    ShaFact,
)
from argus_core.delivery_process import PolicyField, StepKind, StepStatus, resolve_field
from argus_core.tasks import Deliverable, TaskState
from test_execution_routes import make_task

pytest_plugins = ["test_execution_routes"]

HEAD = "a" * 40
NEW = "c" * 40
PR = "https://github.com/acme/widget/pull/9"
AT = datetime(2026, 11, 30, tzinfo=UTC)


def forge(head: str, checks_on: str | None = None) -> Delivery:
    return Delivery(
        pr=PR,
        pr_state=PrState.OPEN,
        merged_at=None,
        checked_at=AT,
        flags=[],
        accept_decision_id=None,
        accept_blocked=None,
        head=ShaFact(sha=head, source=FactOrigin.FORGE, checked_at=AT),
        checks=[
            DeliveryCheck(
                name="ci",
                kind="status",
                state=CheckState.SUCCESS,
                sha=checks_on or head,
                checked_at=AT,
            )
        ],
        checks_combined=CheckState.SUCCESS,
        review=DeliveryReviewEvidence(
            forge_reviews_for_head=0, sha=head, source=FactOrigin.FORGE
        ),
    )


async def task_of(db, deliverable: Deliverable, kind: str = "generic", **kw):
    """A task with a code deliverable, without configuring a repository."""
    created = await make_task(db, deliverable=Deliverable.RESPONSE.value, **kw)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET deliverable = ?, kind = ? WHERE id = ?",
            (deliverable.value, kind, created.id),
        )
        return await get_task(tx.conn, created.id)


async def put(db, scope: str, key: str, value) -> None:
    async with db.write() as tx:
        await settings_svc.put_setting(tx, Path(), scope, key, value, "admin:test")


async def refresh(db, task_id: str, delivery: Delivery | None):
    async with db.write() as tx:
        return await proc.refresh(tx, task_id, delivery)


async def revisions(db, task_id: str) -> list[dict]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT data FROM events WHERE subject_id = ? AND kind = ? ORDER BY id",
            (task_id, proc.REVISED_EVENT),
        ) as cur,
    ):
        return [json.loads(r[0]) for r in await cur.fetchall()]


async def test_project_setting_overrides_global_with_its_source(db) -> None:
    await put(db, "global", settings_svc.AUTO_MERGE_KEY, False)
    await put(db, "demo", settings_svc.AUTO_MERGE_KEY, True)
    task = await task_of(db, Deliverable.PR_MERGED)
    got = await refresh(db, task.id, None)
    assert (got.policy.auto_merge.source, got.policy.auto_merge.value) == (
        "project",
        True,
    )
    assert got.policy.auto_merge.shadowed == ["global", "default"]
    assert (got.policy.merge.source, got.policy.merge.value) == ("project", True)
    assert got.policy.deliverable.source == "task"
    # The settings read the same layers the projection does.
    async with db.read() as conn:
        setting = await settings_svc.auto_merge_setting(conn, "demo")
    assert (setting.source, setting.value) == ("project", True)


@pytest.mark.parametrize(
    ("deliverable", "delivery", "auto"),
    [
        (Deliverable.PR_MERGED, {}, True),
        (Deliverable.PR_MERGED, {}, False),
        (Deliverable.PR_GREEN, {}, True),
        (Deliverable.PR_GREEN, {"allow_merge": True}, False),
        (Deliverable.PR_MERGED, {"deny_merge": True}, True),
        (Deliverable.PR_MERGED, {"deny_merge": True, "allow_merge": True}, False),
    ],
)
async def test_merge_field_agrees_with_decide_merge(
    db, deliverable, delivery, auto
) -> None:
    await put(db, "demo", settings_svc.AUTO_MERGE_KEY, auto)
    task = await task_of(db, deliverable, input={"delivery": delivery})
    async with db.read() as conn:
        layers = await proc.policy_layers(conn, task)
        decision = readiness.decide_merge(
            task, await settings_svc.auto_merge_setting(conn, "demo")
        )
    assert resolve_field(layers[PolicyField.MERGE])[1] is decision.authorized


async def test_code_review_task_skips_independent_review(db) -> None:
    task = await task_of(db, Deliverable.PR_GREEN, kind=indep.CODE_REVIEW_KIND)
    got = await refresh(db, task.id, None)
    assert got.policy.independent_review.source == "task"
    review = next(s for s in got.steps if s.kind is StepKind.CODE_REVIEW)
    assert (review.status, review.reason) == (
        StepStatus.SKIPPED,
        "independent_review_off_by_task",
    )


async def test_refresh_persists_and_audits_revisions(db) -> None:
    task = await task_of(db, Deliverable.PR_MERGED)
    first = await refresh(db, task.id, None)
    async with db.read() as conn:
        assert (await get_task(conn, task.id)).delivery_process == first
    await refresh(db, task.id, None)
    assert len(await revisions(db, task.id)) == 1  # unchanged policy: no new event
    await put(db, "global", settings_svc.ACCEPTANCE_KEY, False)
    second = await refresh(db, task.id, None)
    assert second.policy.revision != first.policy.revision
    events = await revisions(db, task.id)
    assert events[-1]["from"] == first.policy.revision
    assert events[-1]["to"] == second.policy.revision
    assert events[-1]["fields"] == {
        "acceptance": {
            "source": "global",
            "revision": second.policy.acceptance.revision,
        }
    }


async def test_unread_forge_fails_closed(db) -> None:
    task = await task_of(db, Deliverable.PR_GREEN)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = ? WHERE id = ?", (TaskState.IN_REVIEW, task.id)
        )

    class Broken:
        async def snapshot(self, conn, ref):
            raise RuntimeError("forge down")

    async with db.read() as conn:
        read = await proc.read_forge(conn, Broken(), await get_task(conn, task.id))  # ty: ignore[invalid-argument-type]
    got = await refresh(db, task.id, read)
    assert got.current_step is not None
    assert all(
        s.status is not StepStatus.DONE
        for s in got.steps
        if s.kind in (StepKind.PR_OPEN, StepKind.CI)
    )


async def test_moved_head_invalidates_approval_and_checks(db) -> None:
    async with db.write() as tx:  # stored as is: validation needs a reviewer pool
        await tx.conn.execute(
            "INSERT INTO settings (scope, key, value, updated_at, updated_by)"
            " VALUES ('demo', ?, ?, ?, 'admin:test')",
            (settings_svc.REVIEW_KEY, '{"mode": "different_model"}', ts(tx.now)),
        )
    task = await task_of(db, Deliverable.PR_GREEN)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = ? WHERE id = ?", (TaskState.IN_REVIEW, task.id)
        )
        await record(
            tx,
            "system",
            "task",
            task.id,
            indep.PASSED_EVENT,
            {"pr": PR, "head_sha": HEAD},
        )
    before = await refresh(db, task.id, forge(HEAD))
    steps = {s.kind: s for s in before.steps}
    assert steps[StepKind.CI].status is StepStatus.DONE
    assert steps[StepKind.CODE_REVIEW].status is StepStatus.DONE
    assert before.invalidated == []

    # A new push: the forge head moved, the checks it reports are still on the old one.
    after = await refresh(db, task.id, forge(NEW, checks_on=HEAD))
    steps = {s.kind: s for s in after.steps}
    assert after.head_sha == NEW
    assert (steps[StepKind.CI].status, steps[StepKind.CI].reason) == (
        StepStatus.UNKNOWN,
        "head_moved",
    )
    review = steps[StepKind.CODE_REVIEW]
    assert (review.status, review.reason) == (StepStatus.PENDING, "head_moved")
    assert review.evidence[0].stale and review.evidence[0].head_sha == HEAD
    assert set(after.invalidated) == {StepKind.CI, StepKind.CODE_REVIEW}
    assert after.next_action.action == "read_evidence"
