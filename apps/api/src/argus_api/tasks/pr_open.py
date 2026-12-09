"""Argus opens a held pull request once independent review approves its head
(settings spec 3.14, `review.before_pr`).

`argus-task deliver` pushed the branch and opened no PR. When the approval lands the
parent is blocked `awaiting_pr_open`; this reads the forge outside any write, opens
the PR from the branch (or binds the open one already there), and the write re-checks
the task and the approval before binding it. It fails closed: a branch not at the
approved head, a head with no approval, or a forge write that failed opens nothing and
leaves an explicit block reason. Only `awaiting_pr_open` and `pr_open_failed` are tried
again (the review-settle loop); the other refusals wait for a new review.
"""

import json
from dataclasses import dataclass
from datetime import datetime

import aiosqlite
from argus_core.continuation import (
    ArtifactKind,
    ArtifactState,
    ContinuationArtifact,
    ContinuationProvenance,
)
from argus_core.delivery import PrState
from argus_core.tasks import TaskResult

from argus_api.db import Database, ts
from argus_api.events import record
from argus_api.settings import service as settings_svc
from argus_api.tasks import continuation as cont
from argus_api.tasks import deliverable, delivery
from argus_api.tasks import independent_review as indep
from argus_api.tasks import service as tasks
from argus_api.tasks.pr_body import closing_reference

ACTOR = "system:review-before-pr"
RETRY = (indep.AWAITING_PR_OPEN, indep.PR_OPEN_FAILED)


@dataclass
class _Opened:
    ref: delivery.PrRef
    snap: delivery.ForgeSnapshot
    created: bool


@dataclass
class _Refused:
    reason: str
    detail: str


async def _forge(
    conn: aiosqlite.Connection,
    checker: delivery.PrChecker,
    row: aiosqlite.Row,
    head: str,
    branch: str,
) -> _Opened | _Refused:
    """Open or find the PR of `branch` at the approved `head` (forge reads and one
    write; no transaction is open)."""
    repo = (await delivery.repositories(conn)).get(row["project"])
    if repo is None:
        return _Refused(indep.PR_OPEN_FAILED, "no repository is configured")
    live = await checker.branch_head(conn, repo, branch)
    if live is None:
        return _Refused(indep.PR_OPEN_FAILED, f"the forge did not show {branch}")
    if live != head:
        return _Refused(
            indep.PR_OPEN_HEAD_MISMATCH, f"{branch} is at {live}, approved {head}"
        )

    async def find() -> _Opened | _Refused | None:
        since = datetime.fromisoformat(row["created_at"])
        listed = await checker.list_since(conn, repo, since)
        if listed is None:
            return _Refused(indep.PR_OPEN_FAILED, "the forge PR list was unreadable")
        for ref, snap in listed:
            if snap.head_ref == branch and snap.pr_state is PrState.OPEN:
                if snap.head_sha != head:
                    return _Refused(
                        indep.PR_OPEN_HEAD_MISMATCH,
                        f"{ref.url} is at {snap.head_sha}, approved {head}",
                    )
                return _Opened(ref, snap, created=False)
        return None

    if (found := await find()) is not None:
        return found
    result = TaskResult.model_validate_json(row["result"]) if row["result"] else None
    data = result.data if result is not None and result.data else {}
    base = data.get("base") if isinstance(data.get("base"), str) else None
    base = base or await checker.default_branch(conn, repo)
    if base is None:
        return _Refused(indep.PR_OPEN_FAILED, "the forge did not show a base branch")
    body = (
        (result.summary + "\n\n" if result is not None else "")
        + f"Opened by Argus for task {row['id']} after independent review"
        f" approved {head}."
    )
    closing = closing_reference(body)
    if closing and await settings_svc.pr_body_refs_only_enabled(conn, row["project"]):
        return _Refused(
            indep.PR_OPEN_FAILED,
            f"the PR body uses the closing keyword '{closing.keyword} {closing.ref}'"
            f" and delivery.pr_body_refs_only is on; the result summary must say"
            f" 'Refs {closing.ref}'",
        )
    made = await checker.create_pull_request(
        conn,
        repo,
        head=branch,
        base=base,
        title=row["title"][:200],
        body=body,
    )
    if made is None:
        # A duplicate refused, or a write that landed with a lost reply: bind what
        # the forge now shows, never report the write as done.
        found = await find()
        return found or _Refused(indep.PR_OPEN_FAILED, "the forge did not create it")
    ref, snap = made
    if snap.head_sha != head:
        return _Refused(
            indep.PR_OPEN_HEAD_MISMATCH, f"{ref.url} opened at {snap.head_sha}"
        )
    return _Opened(ref, snap, created=True)


async def open_reviewed(
    db: Database, checker: delivery.PrChecker, task_id: str, actor: str = ACTOR
) -> bool:
    """Open and bind the held PR of an approved task; True when it was bound."""
    async with db.read() as conn:
        row = await tasks.task_row(conn, task_id)
        if row["state"] != "in_review" or row["block_reason"] not in RETRY:
            return False
        approval = await indep.reviewed_approval_of(conn, task_id)
        _, child = await indep._latest_approval_event(conn, task_id)
        branch = indep.delivery_branch(row)
        head = approval[1]
        outcome = (
            _Refused(indep.PR_OPEN_UNAPPROVED, "no approval names a head")
            if head is None
            else await _forge(conn, checker, row, head, branch)
        )
    async with db.write() as tx:
        row = await tasks.task_row(tx.conn, task_id)
        if row["state"] != "in_review" or row["block_reason"] not in RETRY:
            return False  # answered, cancelled or opened meanwhile
        if await indep.reviewed_approval_of(tx.conn, task_id) != approval:
            return False  # a newer verdict; it decides what follows
        if isinstance(outcome, _Refused):
            if outcome.reason != row["block_reason"]:
                await indep._block(
                    tx,
                    row,
                    outcome.reason,
                    actor,
                    head_sha=head,
                    branch=branch,
                    detail=outcome.detail,
                )
            return False
        assert head is not None
        have = cont.load(row)
        if deliverable.has_pr(have):
            return False
        ref, snap = outcome.ref, outcome.snap
        artifact = ContinuationArtifact(
            kind=ArtifactKind.PR,
            ref=str(ref.number),
            url=ref.url,
            head_sha=head,
            state=ArtifactState(snap.pr_state.value),
            provenance=ContinuationProvenance.ARGUS,
            observed_at=tx.now,
            attempt=row["attempt"],
            note=(
                "opened by Argus after independent review approved the head"
                if outcome.created
                else "bound by Argus after independent review approved the head"
            ),
        )
        after = await cont.store(
            tx,
            task_id,
            have,
            have.model_copy(
                update={"artifacts": cont.upsert_artifact(have.artifacts, artifact)}
            ),
            actor,
            deliverable.BOUND_EVENT,
            audit=False,
        )
        repository = f"https://{ref.host}/{ref.owner}/{ref.repo}"
        await record(
            tx,
            actor,
            "task",
            task_id,
            deliverable.BOUND_EVENT,
            {
                "reason": "review.before_pr: approved head",
                "source": "argus_opened" if outcome.created else "argus_found",
                "repository": repository,
                "number": ref.number,
                "url": ref.url,
                "head_sha": head,
                "pr_state": snap.pr_state.value,
                "task_state": row["state"],
                "revision": after.revision,
            },
        )
        # The `pr_opened` milestone, as a worker's would read (progress milestones).
        milestone = {"number": ref.number, "url": ref.url, "head_sha": head}
        message = f"PR opened: #{ref.number} {ref.url}"
        await tx.conn.execute(
            "UPDATE tasks SET progress_message = ?, progress_kind = 'pr_opened',"
            " progress_data = ?, progress_at = ?, block_reason = NULL WHERE id = ?",
            (message, json.dumps({**milestone, "at": ts(tx.now)}), ts(tx.now), task_id),
        )
        await record(
            tx,
            actor,
            "task",
            task_id,
            "task.progress",
            {
                "attempt": row["attempt"],
                "message": message,
                "percent": row["progress_percent"],
                "kind": "pr_opened",
                "data": milestone,
            },
        )
        # The approval now names the PR, so the merge gate binds it to this exact
        # head unchanged (pre-merge independent review spec 3.6).
        await record(
            tx,
            actor,
            "task",
            task_id,
            indep.PASSED_EVENT,
            {
                **({"child_id": child["child_id"]} if "child_id" in child else {}),
                "verdict": "approve",
                "head_sha": head,
                "pr": ref.url,
            },
        )
        row = await tasks.task_row(tx.conn, task_id)
        await indep._after_approval(tx, row, None, head, ref.url, actor)
        return True
