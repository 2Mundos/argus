"""Server-owned delivery handoff and dispatch reconciliation."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from argus_api import main as _main  # noqa: F401 - loads the app import order
from argus_api.settings import service as settings_svc
from argus_api.tasks import delivery_dispatch
from argus_api.tasks import independent_review as indep
from argus_core.continuation import (
    ArtifactKind,
    ArtifactState,
    ContinuationArtifact,
    ContinuationProvenance,
)
from argus_core.delivery import (
    CheckState,
    Delivery,
    DeliveryCheck,
    FactOrigin,
    PrState,
    ShaFact,
)
from argus_core.delivery_dispatch import DispatchAction, dispatch_dedupe_key
from argus_core.tasks import Deliverable
from test_execution_routes import make_task


class _Checker:
    def __init__(self, delivery: Delivery) -> None:
        self._delivery = delivery

    async def delivery_of(self, conn, task):
        return self._delivery


HEAD = "a" * 40
PR = "https://github.com/acme/widget/pull/9"
AT = datetime(2026, 11, 30, tzinfo=UTC)

pytest_plugins = ["test_execution_routes"]


def _forge() -> Delivery:
    return Delivery(
        pr=PR,
        pr_state=PrState.OPEN,
        merged_at=None,
        checked_at=AT,
        flags=[],
        accept_decision_id=None,
        accept_blocked=None,
        head=ShaFact(sha=HEAD, source=FactOrigin.FORGE, checked_at=AT),
        checks=[
            DeliveryCheck(
                name="ci",
                kind="status",
                state=CheckState.SUCCESS,
                sha=HEAD,
                checked_at=AT,
            )
        ],
        checks_combined=CheckState.SUCCESS,
        review=None,
    )


async def _parent(db, deliverable: Deliverable = Deliverable.PR_MERGED):
    parent = await make_task(db, deliverable=Deliverable.RESPONSE.value)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET deliverable = ?, required_capabilities = ? WHERE id = ?",
            (deliverable.value, json.dumps(["repository:write"]), parent.id),
        )
        await settings_svc.put_setting(
            tx,
            Path(),
            "demo",
            "review.independent",
            {"mode": "different_model", "max_rounds": 3},
            "admin:test",
        )
        art = ContinuationArtifact(
            kind=ArtifactKind.PR,
            ref=PR,
            url=PR,
            head_sha=HEAD,
            state=ArtifactState.OPEN,
            observed_at=AT,
            provenance=ContinuationProvenance.WORKER,
        )
        await tx.conn.execute(
            "UPDATE tasks SET continuation = ? WHERE id = ?",
            (
                json.dumps(
                    {
                        "artifacts": [art.model_dump(mode="json")],
                        "checklist": [],
                        "decisions": [],
                        "environment": [],
                        "wip": None,
                    }
                ),
                parent.id,
            ),
        )
    return parent


async def _events(db, task_id: str) -> list[str]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT kind FROM events WHERE subject_type = 'task' AND subject_id = ?",
            (task_id,),
        ) as cur,
    ):
        return [r[0] for r in await cur.fetchall()]


@pytest.mark.asyncio
async def test_worker_run_ended_recorded_on_claim_end(db) -> None:
    parent = await _parent(db)
    async with db.write() as tx:
        from argus_api.tasks import service as tasks_svc

        row = await tasks_svc.task_row(tx.conn, parent.id)
        await delivery_dispatch.on_claim_ended(tx, row, "fail")
    assert delivery_dispatch.RUN_ENDED_EVENT in await _events(db, parent.id)


@pytest.mark.asyncio
async def test_worker_run_complete_enqueues_durable_dispatch(db) -> None:
    parent = await _parent(db)
    async with db.write() as tx:
        from argus_api.tasks import delivery_process as proc
        from argus_api.tasks import service as tasks_svc

        await tx.conn.execute(
            "UPDATE tasks SET state = 'in_review' WHERE id = ?", (parent.id,)
        )
        row = await tasks_svc.task_row(tx.conn, parent.id)
        await proc.refresh(tx, parent.id, _forge())
        row = await tasks_svc.task_row(tx.conn, parent.id)
        await delivery_dispatch.on_claim_ended(tx, row, "complete")
        await delivery_dispatch.on_claim_ended(tx, row, "complete")
    assert delivery_dispatch.RUN_ENDED_EVENT in await _events(db, parent.id)
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT action, state FROM task_delivery_dispatches WHERE task_id = ?",
            (parent.id,),
        ) as cur,
    ):
        rows = await cur.fetchall()
    assert len(rows) == 1
    assert rows[0][0] == DispatchAction.REVIEW_HANDOFF.value
    assert rows[0][1] == "pending"


@pytest.mark.asyncio
async def test_reconcile_handoff_spawns_reviewer_idempotent(db) -> None:
    parent = await _parent(db)
    checker = _Checker(_forge())
    async with db.write() as tx:
        from argus_api.tasks import delivery_process as proc
        from argus_api.tasks import service as tasks_svc

        row = await tasks_svc.task_row(tx.conn, parent.id)
        await tx.conn.execute(
            "UPDATE tasks SET state = 'in_review' WHERE id = ?", (parent.id,)
        )
        row = await tasks_svc.task_row(tx.conn, parent.id)
        process = await proc.refresh(tx, parent.id, _forge())
        await delivery_dispatch.plan_and_enqueue(tx, row, "complete", process)
    async with db.read() as conn:
        row = await tasks_svc.task_row(conn, parent.id)
        rev = process.policy.revision
        key = dispatch_dedupe_key(
            task_id=parent.id,
            attempt=row["attempt"],
            process_revision=rev,
            action=DispatchAction.REVIEW_HANDOFF,
            pr=PR,
            head_sha=HEAD,
        )
        async with conn.execute(
            "SELECT count(*) FROM task_delivery_dispatches WHERE dedupe_key = ?",
            (key,),
        ) as cur:
            assert (await cur.fetchone())[0] == 1
    await delivery_dispatch.reconcile_task(db, checker, parent.id)
    await delivery_dispatch.reconcile_task(db, checker, parent.id)
    async with db.read() as conn:
        await indep.has_active_reviewer(conn, parent.id)
        async with conn.execute(
            "SELECT state FROM task_delivery_dispatches WHERE dedupe_key = ?",
            (key,),
        ) as cur:
            state = (await cur.fetchone())[0]
        assert state == "done"


@pytest.mark.asyncio
async def test_forge_mismatch_fails_dispatch(db) -> None:
    parent = await _parent(db)
    async with db.write() as tx:
        from argus_api.tasks import delivery_process as proc
        from argus_api.tasks import service as tasks_svc

        await tx.conn.execute(
            "UPDATE tasks SET state = 'in_review' WHERE id = ?", (parent.id,)
        )
        row = await tasks_svc.task_row(tx.conn, parent.id)
        process = await proc.refresh(tx, parent.id, _forge())
        await delivery_dispatch.plan_and_enqueue(tx, row, "complete", process)
    bad = Delivery(
        pr=PR,
        pr_state=PrState.OPEN,
        merged_at=None,
        checked_at=AT,
        flags=[],
        accept_decision_id=None,
        accept_blocked=None,
        head=ShaFact(sha="b" * 40, source=FactOrigin.FORGE, checked_at=AT),
        checks=[],
        checks_combined=CheckState.PENDING,
        review=None,
    )
    from argus_api.tasks import service as tasks_svc
    from argus_api.tasks.deliverable import ForgeRead

    async with db.write() as tx:
        row = await tasks_svc.task_row(tx.conn, parent.id)
        outcomes = await delivery_dispatch.reconcile(tx, row, ForgeRead(bad))
    assert outcomes
    assert outcomes[0].get("failed") == "forge_pr_identity_mismatch"


@pytest.mark.asyncio
async def test_merge_dispatch_waits_until_forge_gates(db) -> None:
    from argus_api.events import record
    from argus_api.tasks import service as tasks_svc
    from argus_api.tasks.deliverable import ForgeRead

    parent = await _parent(db, deliverable=Deliverable.PR_MERGED)
    async with db.write() as tx:
        await settings_svc.put_setting(
            tx, Path(), "demo", "delivery.auto_merge", True, "admin:test"
        )
        await tx.conn.execute(
            "UPDATE tasks SET state = 'in_review', block_reason = 'awaiting_forge'"
            " WHERE id = ?",
            (parent.id,),
        )
        await record(
            tx,
            "test",
            "task",
            parent.id,
            indep.PASSED_EVENT,
            {"child_id": "rev1", "verdict": "approve", "pr": PR, "head_sha": HEAD},
        )
        from argus_api.tasks import delivery_process as proc

        row = await tasks_svc.task_row(tx.conn, parent.id)
        process = await proc.refresh(tx, parent.id, _forge())
        assert await delivery_dispatch.plan_and_enqueue_approval(
            tx, row, process, approved_pr=PR, approved_head=HEAD
        )
    pending_ci = _forge()
    pending_ci.checks_combined = CheckState.PENDING
    pending_ci.checks = []
    async with db.write() as tx:
        row = await tasks_svc.task_row(tx.conn, parent.id)
        outcomes = await delivery_dispatch.reconcile(tx, row, ForgeRead(pending_ci))
    assert outcomes and outcomes[0].get("waiting") == "merge_dispatch"
    await delivery_dispatch.reconcile_task(db, _Checker(_forge()), parent.id)


@pytest.mark.asyncio
async def test_failed_dispatch_tries_end_in_one_assistance_blocker(db) -> None:
    from argus_api.tasks import service as tasks_svc

    parent = await _parent(db)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = 'in_review' WHERE id = ?", (parent.id,)
        )
        from argus_api.tasks import delivery_process as proc

        await proc.refresh(tx, parent.id, _forge())
        row = await tasks_svc.task_row(tx.conn, parent.id)
        await delivery_dispatch.on_claim_ended(tx, row, "complete")
    for _ in range(delivery_dispatch.MAX_TRIES + 2):
        await delivery_dispatch.record_failed_try(db, parent.id, "boom")
    async with db.read() as conn:
        async with conn.execute(
            "SELECT state, tries FROM task_delivery_dispatches WHERE task_id = ?",
            (parent.id,),
        ) as cur:
            rows = [tuple(r) for r in await cur.fetchall()]
        async with conn.execute(
            "SELECT COUNT(*) FROM decisions WHERE subject_id = ? AND state = 'open'",
            (parent.id,),
        ) as cur:
            opened = (await cur.fetchone())[0]
    assert rows == [("failed", delivery_dispatch.MAX_TRIES)]
    assert opened == 1
    assert (await _events(db, parent.id)).count(delivery_dispatch.FAILED_EVENT) == 1
