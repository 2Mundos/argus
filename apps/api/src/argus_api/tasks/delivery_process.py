"""Persisted delivery-process projection (docs/specs/task-delivery-process.spec.md)."""

from __future__ import annotations

import json
from pathlib import Path

import aiosqlite
from argus_core.continuation import (
    ArtifactKind,
    ArtifactState,
    ContinuationArtifact,
    ContinuationProvenance,
)
from argus_core.delivery_process import (
    DeliveryProcess,
    PolicyInputs,
    SettingLayer,
    build_process,
    handoff_key as make_handoff_key,
    normalize_independent_review,
    normalize_review_policy,
)
from argus_core.settings import IndependentReviewSetting
from argus_core.tasks import FORGE_DELIVERABLES, Deliverable, TaskState

from argus_api import model_policy
from argus_api.db import Tx, ts
from argus_api.errors import NotFoundError
from argus_api.settings import service as settings_svc
from argus_api.tasks import continuation as cont
from argus_api.tasks import independent_review as indep
from argus_api.tasks.reads import get_task

_TERMINAL_EXEC = ("succeeded", "failed", "cancelled")
_HANDOFF_ACTOR = "system:delivery_process"
_POLICY_PATH = indep.model_policy_path


def _layer(source: str, value: object) -> SettingLayer:
    return SettingLayer(value=value, source=source)  # type: ignore[arg-type]


async def policy_inputs(conn: aiosqlite.Connection, row: aiosqlite.Row) -> PolicyInputs:
    project = row["project"]
    indep_row = await settings_svc._setting(
        conn, _POLICY_PATH, project, settings_svc.REVIEW_KEY
    )
    policy_row = await settings_svc._setting(
        conn, Path(), project, settings_svc.POLICY_KEY
    )
    auto_row = await settings_svc.auto_merge_setting(conn, project)
    accept_row = await settings_svc._setting(
        conn, Path(), project, settings_svc.ACCEPTANCE_KEY
    )
    before_row = await settings_svc._setting(
        conn, Path(), project, settings_svc.REVIEW_BEFORE_PR_KEY
    )
    deliverable_row = await settings_svc._setting(
        conn, Path(), project, "task_default_deliverable"
    )
    task_deliverable = Deliverable(row["deliverable"])
    deliverable_source = (
        "task"
        if task_deliverable is not Deliverable(deliverable_row.value)
        else deliverable_row.source
    )
    return PolicyInputs(
        independent_review=_layer(
            indep_row.source,
            normalize_independent_review(indep_row.value),
        ),
        review_policy=_layer(
            policy_row.source,
            normalize_review_policy(policy_row.value),
        ),
        auto_merge=_layer(auto_row.source, bool(auto_row.value)),
        acceptance=_layer(accept_row.source, bool(accept_row.value)),
        before_pr=_layer(before_row.source, bool(before_row.value)),
        deliverable=_layer(deliverable_source, task_deliverable.value),
    )


def _parse_stored(raw: str | None) -> DeliveryProcess | None:
    if raw is None:
        return None
    return DeliveryProcess.model_validate(json.loads(raw))


async def refresh(
    tx: Tx, row: aiosqlite.Row, *, preserve_handoff: bool = True
) -> DeliveryProcess:
    task = await get_task(tx.conn, row["id"])
    stored = _parse_stored(row["delivery_process"]) if preserve_handoff else None
    proc = build_process(
        inputs=await policy_inputs(tx.conn, row),
        task_id=row["id"],
        state=TaskState(row["state"]),
        kind=row["kind"],
        deliverable=Deliverable(row["deliverable"]),
        continuation=task.continuation,
        refreshed_at=tx.now,
        handoff_key=stored.handoff_key if stored else None,
        handoff_child_id=stored.handoff_child_id if stored else None,
    )
    await tx.conn.execute(
        "UPDATE tasks SET delivery_process = ?, updated_at = ? WHERE id = ?",
        (proc.model_dump_json(), ts(tx.now), row["id"]),
    )
    return proc


async def load(conn: aiosqlite.Connection, task_id: str) -> DeliveryProcess | None:
    async with conn.execute(
        "SELECT delivery_process FROM tasks WHERE id = ?", (task_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"task not found: {task_id}")
    return _parse_stored(row[0])


async def ensure(
    tx: Tx, row: aiosqlite.Row
) -> DeliveryProcess:
    if row["delivery_process"] is not None:
        return _parse_stored(row["delivery_process"])  # type: ignore[return-value]
    return await refresh(tx, row)


async def _terminal_delegate(
    conn: aiosqlite.Connection, task_id: str, attempt: int
) -> bool:
    marks = ",".join("?" * len(_TERMINAL_EXEC))
    async with conn.execute(
        f"SELECT 1 FROM model_executions WHERE task_id = ? AND attempt = ?"  # noqa: S608
        f" AND layer = 'delegate' AND state IN ({marks}) LIMIT 1",
        (task_id, attempt, *_TERMINAL_EXEC),
    ) as cur:
        return await cur.fetchone() is not None


async def _handoff_allowed(
    conn: aiosqlite.Connection, row: aiosqlite.Row, proc: DeliveryProcess
) -> IndependentReviewSetting | None:
    if TaskState(row["state"]) is not TaskState.CLAIMED:
        return None
    if row["kind"] == indep.CODE_REVIEW_KIND:
        return None
    if Deliverable(row["deliverable"]) not in FORGE_DELIVERABLES:
        return None
    setting = await settings_svc.get_review(conn, _POLICY_PATH, row["project"])
    if setting.mode == "off" or await indep.is_waived(conn, row["id"]):
        return None
    if proc.pr_identity is None:
        return None
    return setting


async def on_worker_run_ended(tx: Tx, task_id: str, attempt: int) -> None:
    async with tx.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)) as cur:
        row = await cur.fetchone()
    if row is None or row["attempt"] != attempt:
        return
    if not await _terminal_delegate(tx.conn, task_id, attempt):
        await refresh(tx, row)
        return
    proc = await refresh(tx, row, preserve_handoff=True)
    setting = await _handoff_allowed(tx.conn, row, proc)
    if setting is None:
        return
    key = make_handoff_key(attempt, proc.pr_identity)  # type: ignore[arg-type]
    if proc.handoff_key == key and proc.handoff_child_id:
        return
    policy, _ = await settings_svc.effective_model_policy(
        tx.conn, _POLICY_PATH, row["project"]
    )
    mpolicy = model_policy.validate(policy)
    pr_url = proc.pr_identity.url or proc.pr_identity.ref  # type: ignore[union-attr]
    child = await indep.spawn_reviewer(
        tx,
        row,
        pr=pr_url,
        head_sha=proc.pr_identity.head_sha,  # type: ignore[union-attr]
        setting=setting,
        policy=mpolicy,
        actor=_HANDOFF_ACTOR,
        forge=None,
    )
    task = await get_task(tx.conn, task_id)
    proc = build_process(
        inputs=await policy_inputs(tx.conn, row),
        task_id=task_id,
        state=TaskState(row["state"]),
        kind=row["kind"],
        deliverable=Deliverable(row["deliverable"]),
        continuation=task.continuation,
        refreshed_at=tx.now,
        handoff_key=key,
        handoff_child_id=child,
    )
    await tx.conn.execute(
        "UPDATE tasks SET delivery_process = ?, updated_at = ? WHERE id = ?",
        (proc.model_dump_json(), ts(tx.now), task_id),
    )


async def record_pr_for_tests(
    tx: Tx,
    task_id: str,
    *,
    ref: str,
    url: str | None,
    head_sha: str,
    attempt: int,
) -> None:
    async with tx.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        return
    have = cont.load(row)
    art = ContinuationArtifact(
        kind=ArtifactKind.PR,
        ref=ref,
        url=url,
        head_sha=head_sha,
        state=ArtifactState.OPEN,
        provenance=ContinuationProvenance.WORKER,
        observed_at=tx.now,
        attempt=attempt,
    )
    await cont.store(
        tx,
        task_id,
        have,
        have.model_copy(update={"artifacts": cont.upsert_artifact(have.artifacts, art)}),
        _HANDOFF_ACTOR,
        "delivery_process",
    )