"""API delivery process projection and worker run-ended handoff."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ["test_execution_routes"]
from argus_api import main as _main  # noqa: F401
from argus_api.modeltrace import service as modeltrace
from argus_api.settings import service as settings_svc
from argus_api.tasks import delivery_process as proc
from argus_api.tasks import independent_review as indep
from argus_api.tasks import service as tasks
from argus_core.model_trace import ExecutionReport
from argus_core.settings import IndependentReviewSetting
from argus_core.tasks import Deliverable, TaskState
from test_execution_routes import A, CODEX_ALT, OPUS_ALT, make_task, review_policy

SETTING = IndependentReviewSetting(mode="different_provider")
HEAD = "f" * 40
PR_URL = "https://github.com/acme/widget/pull/9"


async def _enable_ir(db) -> None:
    async with db.write() as tx:
        await settings_svc.put_setting(
            tx,
            Path(),
            "global",
            "review.independent",
            SETTING.model_dump(),
            "admin:test",
        )


async def _claimed_task(db, fleet) -> str:
    await review_policy(db, [OPUS_ALT, CODEX_ALT])
    await _enable_ir(db)
    task = await make_task(db, deliverable=Deliverable.PR_MERGED.value)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = ?, assignee_agent_id = ?, attempt = 1 WHERE id = ?",
            (TaskState.CLAIMED, A, task.id),
        )
        await proc.record_pr_for_tests(
            tx, task.id, ref="9", url=PR_URL, head_sha=HEAD, attempt=1
        )
        row = await tasks.task_row(tx.conn, task.id)
        await proc.refresh(tx, row)
    return task.id


async def _delegate_ended(tx, task_id: str) -> None:
    await modeltrace.record_execution(
        tx,
        A,
        task_id,
        1,
        ExecutionReport(
            key="delegate-1",
            layer="delegate",
            runtime="nanoclaw",
            engine="claude",
            executor="agent",
            provider="anthropic",
            requested_model="claude-sonnet-5-5",
            configured_model="claude-sonnet-5-5",
            state="succeeded",
        ),
    )


async def test_project_auto_merge_overrides_global(db) -> None:
    async with db.write() as tx:
        await settings_svc.put_setting(
            tx, Path(), "global", "delivery.auto_merge", False, "admin"
        )
        await settings_svc.put_setting(
            tx, Path(), "demo", "delivery.auto_merge", True, "admin"
        )
    async with db.write() as tx:
        task = await make_task(db, project="demo")
        inputs = await proc.policy_inputs(tx.conn, await tasks.task_row(tx.conn, task.id))
    assert inputs.auto_merge.source == "project"
    assert inputs.auto_merge.value is True


async def test_settings_change_updates_revision(db, fleet) -> None:
    task_id = await _claimed_task(db, fleet)
    first = (await proc.load(db.conn, task_id)).policy.revision
    async with db.write() as tx:
        await settings_svc.put_setting(
            tx, Path(), "global", "delivery.auto_merge", True, "admin"
        )
        row = await tasks.task_row(tx.conn, task_id)
        second = (await proc.refresh(tx, row)).policy.revision
    assert first != second


async def test_refresh_next_action_when_claimed_with_pr(db, fleet) -> None:
    task_id = await _claimed_task(db, fleet)
    stored = await proc.load(db.conn, task_id)
    assert stored is not None
    assert stored.next_action.action == "send_complete"
    assert stored.pr_identity is not None
    assert stored.pr_identity.head_sha == HEAD


async def test_no_handoff_without_full_sha(db, fleet, monkeypatch) -> None:
    await review_policy(db, [OPUS_ALT, CODEX_ALT])
    await _enable_ir(db)
    task = await make_task(db, deliverable=Deliverable.PR_MERGED.value)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = ?, assignee_agent_id = ?, attempt = 1 WHERE id = ?",
            (TaskState.CLAIMED, A, task.id),
        )
        await proc.record_pr_for_tests(
            tx, task.id, ref="9", url=PR_URL, head_sha="abc1234", attempt=1
        )
    spawn_calls: list[str] = []

    async def track_spawn(tx, parent, **kwargs):
        spawn_calls.append(parent["id"])
        return "child-x"

    monkeypatch.setattr(indep, "spawn_reviewer", track_spawn)
    async with db.write() as tx:
        await _delegate_ended(tx, task.id)
        await proc.on_worker_run_ended(tx, task.id, 1)
    assert spawn_calls == []


async def test_run_ended_spawns_reviewer_once(db, fleet, monkeypatch) -> None:
    task_id = await _claimed_task(db, fleet)
    calls: list[tuple[str, str]] = []

    async def spawn(tx, parent, *, pr, head_sha, setting, policy, actor, forge=None, **kw):
        calls.append((head_sha, pr or ""))
        return "review-child"

    monkeypatch.setattr(indep, "spawn_reviewer", spawn)
    async with db.write() as tx:
        await _delegate_ended(tx, task_id)
        await proc.on_worker_run_ended(tx, task_id, 1)
        await proc.on_worker_run_ended(tx, task_id, 1)
    assert len(calls) == 1
    assert calls[0][0] == HEAD
    stored = await proc.load(db.conn, task_id)
    assert stored is not None
    assert stored.handoff_child_id == "review-child"
    assert stored.next_action.action == "wait_review"


async def test_in_review_next_action(db, fleet) -> None:
    task_id = await _claimed_task(db, fleet)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = ? WHERE id = ?",
            (TaskState.IN_REVIEW, task_id),
        )
        row = await tasks.task_row(tx.conn, task_id)
        stored = await proc.refresh(tx, row)
    assert stored.next_action.action == "wait_review"