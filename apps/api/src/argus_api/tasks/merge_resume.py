"""Facts of the authorized worker merge after an exact-head independent approval
(pre-merge independent review spec 3.6).

An approved `pr_merged` parent waits `awaiting_forge`. This module records the merge
resume and blocker events and answers whether an approval already earned its one worker
attempt. `delivery_dispatch.dispatch_merge` decides and dispatches the merge: it
requeues the parent once per approval for a worker attempt that holds the per-attempt
merge authorization scoped to the approved PR and head and runs `argus-task merge`,
the only forge writer. Argus never merges itself.
"""

import json
from typing import Any

import aiosqlite
from argus_core.decisions import REVIEW_OPTIONS, Audience, DecisionKind
from argus_core.delivery import PrState

from argus_api.db import Tx
from argus_api.decisions import store as decisions
from argus_api.events import record
from argus_api.tasks import deliverable, review_policy
from argus_api.tasks import independent_review as indep

RESUMED_EVENT = "review.merge_resumed"
BLOCKED_EVENT = "review.merge_resume_blocked"


async def _newest_id(
    conn: aiosqlite.Connection, task_id: str, kind: str
) -> tuple[int, dict[str, Any]]:
    async with conn.execute(
        "SELECT id, data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? ORDER BY id DESC LIMIT 1",
        (task_id, kind),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return 0, {}
    data = json.loads(row[1]) if row[1] else {}
    return row[0], data if isinstance(data, dict) else {}


async def resumed_for_approval(
    conn: aiosqlite.Connection, task_id: str, pr: str | None, head: str | None
) -> bool:
    """True when the current approval of exactly (pr, head) already earned its one
    worker attempt: a merge resume or a steward repair request newer than the approval,
    for the same PR and head."""
    passed = 0
    for kind in (indep.PASSED_EVENT, review_policy.SKIPPED_EVENT):
        passed = max(passed, (await _newest_id(conn, task_id, kind))[0])
    for kind in (RESUMED_EVENT, "review.steward_repair_requested"):
        resumed, data = await _newest_id(conn, task_id, kind)
        if (
            resumed > passed > 0
            and indep._same_pr(data.get("pr"), pr)
            and indep._same_sha(data.get("head_sha"), head)
        ):
            return True
    return False


async def block(tx: Tx, parent_id: str, reason: str, actor: str, **extra: Any) -> None:
    _, last = await _newest_id(tx.conn, parent_id, BLOCKED_EVENT)
    if last.get("reason") != reason or last.get("head_sha") != extra.get("head_sha"):
        await record(
            tx, actor, "task", parent_id, BLOCKED_EVENT, {"reason": reason, **extra}
        )


async def open_unmerged_decision(
    tx: Tx, parent: aiosqlite.Row, forge: deliverable.ForgeRead | None, actor: str
) -> None:
    """The merge attempt ended and the forge still shows the PR open: ask for a
    decision instead of looping or merging by another path."""
    seen = forge.delivery if forge is not None else None
    if seen is None or seen.pr_state is not PrState.OPEN:
        return  # merged (settle accepts), closed or unread: the sweeper decides
    await decisions.open_decision(
        tx,
        subject_type="task",
        subject_id=parent["id"],
        kind=DecisionKind.REVIEW,
        question=(
            f"The authorized merge attempt for {parent['title']!r} ended without"
            f" merging {seen.pr}. Merge it, then accept; or reject to try again."
        ),
        options=list(REVIEW_OPTIONS),
        audience=Audience.ORCHESTRATOR,
        requested_by=actor,
    )
