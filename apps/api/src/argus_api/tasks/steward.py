"""PR steward: an approved PR that cannot merge gets a repair or a decision
(docs/specs/pr-steward.spec.md).

`review_settle` calls `step` with the forge read it already took. A closed PR, or an
open one whose checks failed or that no longer merges, either requeues one bounded
worker repair (`review.independent.max_repairs`) or opens a decision for a person.
Argus never writes to the forge: the worker repairs and pushes through `argus-task`.
"""

import json
from datetime import timedelta
from typing import Any

import aiosqlite
from argus_core.decisions import (
    PR_NOT_READY_GATE,
    REVIEW_OPTIONS,
    Audience,
    DecisionKind,
)
from argus_core.delivery import CheckState, PrState
from argus_core.tasks import (
    FORGE_DELIVERABLES,
    TERMINAL,
    Action,
    Deliverable,
    TaskState,
)

from argus_api.db import Tx
from argus_api.decisions import store as decisions
from argus_api.errors import ConflictError, RateLimitedError
from argus_api.events import record
from argus_api.settings import service as settings_svc
from argus_api.tasks import continuation as cont
from argus_api.tasks import deliverable, readiness, steers
from argus_api.tasks import independent_review as indep

REQUESTED_EVENT = "review.steward_repair_requested"
PUSHED_EVENT = "review.steward_repair_pushed"
STOPPED_EVENT = "review.steward_stopped"
STEWARD_EVENTS = (REQUESTED_EVENT, PUSHED_EVENT, STOPPED_EVENT)
MAX_FAILED_CHECKS = 20
_BROKEN = (CheckState.FAILURE, CheckState.ERROR, CheckState.CANCELLED)


def classify(
    seen: Any,
    forge_policy: readiness.ForgeReview,
    now: Any,
    reviewed_pr: str | None,
    reviewed_head: str | None,
) -> tuple[list[str], list[str]] | None:
    """(classes, failed check names) when the fresh, complete read shows the approved
    PR closed or broken; None to keep waiting or settle as today (3.1)."""
    if (
        seen is None
        or not reviewed_head
        or seen.stale
        or seen.partial
        or now - seen.checked_at > timedelta(seconds=indep.FORGE_FRESH_S)
        or not indep._same_pr(seen.pr, reviewed_pr)
    ):
        return None
    if seen.pr_state is PrState.CLOSED:
        return ["pr_closed"], []
    if (
        seen.pr_state is not PrState.OPEN
        or seen.head is None
        or not indep._same_sha(seen.head.sha, reviewed_head)
    ):
        return None
    reasons = readiness.pr_gate(seen, forge_policy).reasons
    classes = [c for c in ("ci_failed", "not_mergeable") if c in reasons]
    failed = [c.name for c in seen.checks if c.state in _BROKEN][:MAX_FAILED_CHECKS]
    return (classes, failed) if classes else None


async def _ids(conn: aiosqlite.Connection, task_id: str, kind: str) -> list[int]:
    async with conn.execute(
        "SELECT id FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? ORDER BY id",
        (task_id, kind),
    ) as cur:
        return [r[0] for r in await cur.fetchall()]


async def repairs_requested(conn: aiosqlite.Connection, task_id: str) -> int:
    return len(await _ids(conn, task_id, REQUESTED_EVENT))


async def repaired_for_approval(conn: aiosqlite.Connection, task_id: str) -> bool:
    """True when a repair was requested after the newest approval."""
    passed = await _ids(conn, task_id, indep.PASSED_EVENT)
    asked = await _ids(conn, task_id, REQUESTED_EVENT)
    return bool(passed and asked and asked[-1] > passed[-1])


async def pending_repair(
    conn: aiosqlite.Connection, task_id: str
) -> dict[str, Any] | None:
    """Data of the newest repair request whose outcome is not recorded yet."""
    async with conn.execute(
        "SELECT id, kind, data FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind IN (?, ?) ORDER BY id DESC LIMIT 1",
        (task_id, REQUESTED_EVENT, PUSHED_EVENT),
    ) as cur:
        row = await cur.fetchone()
    if row is None or row[1] != REQUESTED_EVENT:
        return None
    data = json.loads(row[2]) if row[2] else {}
    return data if isinstance(data, dict) else {}


async def record_pushed(
    tx: Tx, task_id: str, pr: str | None, new_head: str | None, actor: str
) -> None:
    """A repair attempt completed on a moved head: note it; the caller reviews the new
    head from the start. A repair is not a review round."""
    asked = await pending_repair(tx.conn, task_id)
    old = asked.get("head_sha") if asked else None
    if not old or not new_head or indep._same_sha(old, new_head):
        return
    await record(
        tx,
        actor,
        "task",
        task_id,
        PUSHED_EVENT,
        {"pr": pr, "old_head_sha": old, "new_head_sha": new_head.lower()},
    )


def _what_broke(pr: str, head: str, classes: list[str], failed: list[str]) -> list[str]:
    lines = [f"Independent review approved {pr} at {head}, but it cannot merge:"]
    if "ci_failed" in classes:
        names = ", ".join(f"`{n}`" for n in failed) or "a check"
        lines.append(f"- failed checks: {names}")
    if "not_mergeable" in classes:
        lines.append("- the branch conflicts with its base and does not merge cleanly")
    return lines


def _repair_note(
    attempt: int, pr: str, head: str, classes: list[str], failed: list[str]
) -> str:
    lines = [f"## PR repair (attempt {attempt})", ""]
    lines += _what_broke(pr, head, classes, failed)
    lines += [
        "",
        "Change only what makes those checks pass or the branch merge cleanly; add no"
        " scope.",
        f"Read failures with `argus-task ci-digest --sha {head}`. For a conflict,"
        " rebase onto the base and resolve it.",
        'Push through `argus-task deliver --undo-note "<reason>"` so the PR keeps a'
        " note on how to undo the push.",
        "When the failure is not caused by the change (for example an unrelated flaky"
        " check), change nothing and say so in the completion.",
    ]
    return "\n".join(lines)


def _reviewer_repair_note(
    pr: str, head: str, classes: list[str], failed: list[str]
) -> str:
    lines = ["PR repair.", *_what_broke(pr, head, classes, failed)]
    lines += [
        f"Read failures with `argus-task ci-digest --sha {head}`.",
        "The only allowed change is what makes those checks pass or the branch merge"
        " cleanly. Do not merge, force-push, open a new PR or touch another branch;"
        " resolve a conflict by merging the base into the PR branch.",
        "Finish with verdict `fixed`, one normal fast-forward commit, pushed through"
        ' `argus-task deliver --undo-note "<reason>"`. The new head gets a fresh'
        " independent review before any merge.",
    ]
    return "\n".join(lines)[: steers.MAX_MESSAGE]


async def _approving_child(
    conn: aiosqlite.Connection,
    parent: aiosqlite.Row,
    setting: Any,
    reviewed_pr: str | None,
    reviewed_head: str | None,
) -> aiosqlite.Row | None:
    """The unfinished reviewer child that approved this PR and head, when it used no
    author model, provider or vendor; else None and the parent repairs."""
    task_id = parent["id"]
    kind, data = await indep._latest_approval_event(conn, task_id)
    child_id = data.get("child_id")
    if (
        kind != indep.PASSED_EVENT
        or not isinstance(child_id, str)
        or not indep._same_pr(data.get("pr"), reviewed_pr)
        or not indep._same_sha(data.get("head_sha"), reviewed_head)
    ):
        return None
    async with conn.execute(
        "SELECT * FROM tasks WHERE id = ? AND parent_id = ? AND kind = ?",
        (child_id, task_id, indep.CODE_REVIEW_KIND),
    ) as cur:
        child = await cur.fetchone()
    if child is None or child["state"] in TERMINAL:
        return None
    models, providers = await indep.authors(conn, task_id)
    used_models, used_providers = await indep.authors(conn, child_id)
    if (
        not used_models.isdisjoint(models)
        or not used_providers.isdisjoint(providers)
        or not indep.author_vendors(used_models, used_providers).isdisjoint(
            indep.author_vendors(models, providers)
        )
        or not await indep.child_models_clean(
            conn,
            child_id,
            mode=setting.mode,
            author_models=models,
            author_providers=providers,
            parent_id=task_id,
        )
    ):
        return None
    return child


async def _dispatch(tx: Tx, child: aiosqlite.Row, text: str, actor: str) -> bool | None:
    """Hand the repair to the child: a steer when it holds the lease, else its
    objective. None when the child cannot take it and the parent repairs; False when
    it should be tried again."""
    if child["state"] == TaskState.CLAIMED:
        try:
            await steers.create(tx, child["id"], text, actor)
        except RateLimitedError:
            return False
        except ConflictError:
            return None
        return True
    have = await cont.current(tx, child["id"])
    await cont.store(
        tx,
        child["id"],
        have,
        have.model_copy(update={"objective": text[:1000]}),
        actor,
        "pr_repair",
    )
    return True


async def _stop(
    tx: Tx,
    parent: aiosqlite.Row,
    cls: str,
    pr: str,
    head: str | None,
    failed: list[str],
    actor: str,
) -> None:
    await tx.conn.execute(
        "UPDATE tasks SET block_reason = NULL WHERE id = ?", (parent["id"],)
    )
    names = f" Failed checks: {', '.join(failed)}." if failed else ""
    what = {
        "pr_closed": "was closed without merging",
        "ci_failed": "has failing checks",
        "not_mergeable": "does not merge cleanly into its base",
    }[cls]
    decision_id = await decisions.open_decision(
        tx,
        subject_type="task",
        subject_id=parent["id"],
        kind=DecisionKind.REVIEW,
        question=(
            f"{parent['title']!r}: the approved pull request {pr} {what} ({cls}).{names}"
            " Fix or merge it on the forge, then accept; or reject to send the task"
            " back."
        ),
        options=list(REVIEW_OPTIONS),
        audience=Audience.HUMAN,
        requested_by=actor,
        payload={
            "gate": PR_NOT_READY_GATE,
            "class": cls,
            "pr": pr,
            "head_sha": head,
            "failed_checks": failed,
        },
    )
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        STOPPED_EVENT,
        {"class": cls, "pr": pr, "head_sha": head, "decision_id": decision_id},
    )


async def repair_child(
    conn: aiosqlite.Connection,
    parent: aiosqlite.Row,
    forge: deliverable.ForgeRead | None,
    reviewed_pr: str | None,
    reviewed_head: str | None,
    now: Any,
) -> aiosqlite.Row | None:
    """The unfinished approving child `step` would hand the repair to now, else None.
    Mirrors `step`'s gates for that path, so a sweep may let that child run on."""
    task_id = parent["id"]
    if (
        forge is None
        or parent["state"] != TaskState.IN_REVIEW
        or parent["block_reason"] != indep.AWAITING_FORGE
        or parent["kind"] == indep.CODE_REVIEW_KIND
        or Deliverable(parent["deliverable"]) not in FORGE_DELIVERABLES
        or await decisions.open_ids(conn, "task", task_id, (DecisionKind.REVIEW,))
    ):
        return None
    setting, _ = await indep._load_settings(conn, parent["project"])
    if setting.mode == "off" or setting.max_repairs <= 0:
        return None
    child = await _approving_child(conn, parent, setting, reviewed_pr, reviewed_head)
    if (
        child is None
        or await repaired_for_approval(conn, task_id)
        or await repairs_requested(conn, task_id) >= setting.max_repairs
    ):
        return None
    forge_policy = readiness.forge_review_policy(
        await settings_svc.forge_agentic_review_required(conn, parent["project"])
    )
    found = classify(forge.delivery, forge_policy, now, reviewed_pr, reviewed_head)
    return child if found is not None and found[0] != ["pr_closed"] else None


async def step(
    tx: Tx,
    parent: aiosqlite.Row,
    forge: deliverable.ForgeRead | None,
    reviewed_pr: str | None,
    reviewed_head: str | None,
    actor: str,
) -> bool:
    """Classify the read and repair or stop; true when the parent was requeued or a
    decision opened. Runs in the caller's write transaction; every gate is read again
    here, so a stale read or wakeup does nothing."""
    from argus_api.tasks import service as tasks_svc

    task_id = parent["id"]
    if (
        parent["state"] != TaskState.IN_REVIEW
        or parent["block_reason"] != indep.AWAITING_FORGE
        or parent["kind"] == indep.CODE_REVIEW_KIND
        or Deliverable(parent["deliverable"]) not in FORGE_DELIVERABLES
        or await decisions.open_ids(tx.conn, "task", task_id, (DecisionKind.REVIEW,))
    ):
        return False
    setting, _ = await indep._load_settings(tx.conn, parent["project"])
    if setting.mode == "off":
        return False
    child = await _approving_child(tx.conn, parent, setting, reviewed_pr, reviewed_head)
    if await indep.has_active_reviewer(
        tx.conn, task_id, except_id=child["id"] if child else None
    ) or (child and await repaired_for_approval(tx.conn, task_id)):
        return False
    seen = forge.delivery if forge is not None else None
    forge_policy = readiness.forge_review_policy(
        await settings_svc.forge_agentic_review_required(tx.conn, parent["project"])
    )
    found = classify(seen, forge_policy, tx.now, reviewed_pr, reviewed_head)
    if seen is None or found is None:
        return False
    classes, failed = found
    head = seen.head.sha.lower() if seen.head and seen.head.sha else None
    if classes == ["pr_closed"]:
        await _stop(tx, parent, "pr_closed", seen.pr, head, [], actor)
        return True
    if (
        setting.max_repairs > 0
        and not await repaired_for_approval(tx.conn, task_id)
        and await repairs_requested(tx.conn, task_id) < setting.max_repairs
    ):
        sent = None
        if child is not None:
            text = _reviewer_repair_note(seen.pr, head or "", classes, failed)
            sent = await _dispatch(tx, child, text, actor)
            if sent is False:
                return False
        data = {
            "pr": seen.pr,
            "head_sha": head,
            "classes": classes,
            "failed_checks": failed,
        }
        if sent and child is not None:
            await record(
                tx,
                actor,
                "task",
                task_id,
                REQUESTED_EVENT,
                {**data, "child_id": child["id"]},
            )
            return True
        note = _repair_note(parent["attempt"] + 1, seen.pr, head or "", classes, failed)
        await tasks_svc._apply(
            tx,
            parent,
            Action.REJECT,
            actor,
            set_={"spec": f"{parent['spec']}\n\n{note}", "block_reason": None},
            data={"steward_repair": True},
            open_review_decision=False,
        )
        await record(
            tx,
            actor,
            "task",
            task_id,
            REQUESTED_EVENT,
            data,
        )
        return True
    await _stop(tx, parent, classes[0], seen.pr, head, failed, actor)
    return True
