"""Binding a pull request the worker never reported (task deliverable spec 3.7), and
taking a task that failed for want of it to review once it merged (3.8).

The forge is read first, outside any write transaction; the write then re-checks the
task and records the change with its audit event. The binding changes no state; the
delivery reconciliation only opens the normal review decision, so no gate is waived.
"""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
from argus_core.continuation import (
    ArtifactKind,
    ArtifactState,
    Continuation,
    ContinuationArtifact,
    ContinuationProvenance,
    clean,
)
from argus_core.delivery import (
    Delivery,
    DeliveryReconciliation,
    FactOrigin,
    PrBinding,
    PrState,
    ShaFact,
)
from argus_core.tasks import FORGE_DELIVERABLES, Deliverable, Task, TaskResult

from argus_api.db import Database
from argus_api.errors import ConflictError, ValidationFailedError
from argus_api.events import record
from argus_api.tasks import continuation as cont
from argus_api.tasks import deliverable, delivery, service

EVENT = deliverable.BOUND_EVENT
DELIVERY_EVENT = "task.delivery_reconciled"
# What the channel sends when Argus refuses a COMPLETE for want of the deliverable
# (failure classes 3.1: a `channel_error` fail). Its text is fixed by the channel.
_DELIVERABLE_MISSING = re.compile(r"\(422 deliverable_missing\)")


def task_branch(task_id: str) -> str:
    """The branch the channel creates for a task (task workspace spec 3)."""
    return f"argus/task-{task_id[:8]}"


async def find_pr(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    agent_id: str,
    attempt: int,
) -> deliverable.PrSearch | None:
    """The one automatic attempt to bind a PR before a completion is refused for want
    of one (task deliverable spec 3.4). One forge list, here and outside the write,
    reads the project's repository's PRs created since the task was; none when no
    search is due (another deliverable, a PR already reported, a caller that is not
    the assignee). A PR counts only when it is on the task's branch or at a commit
    the task pushed, and its head is not past what the task pushed. A list that
    cannot be read in full binds nothing."""
    async with db.read() as conn:
        row = await service.task_row(conn, task_id)
        if (
            Deliverable(row["deliverable"]) not in deliverable.PR_DELIVERABLES
            or row["state"] != "claimed"
            or row["assignee_agent_id"] != agent_id
            or row["attempt"] != attempt
        ):
            return None
        have = cont.load(row)
        if deliverable.has_pr(have):
            return None
        proven = (await delivery.repositories(conn)).get(row["project"])
        branch = task_branch(task_id)
        if proven is None:
            return deliverable.PrSearch(
                None, f"Argus found no repository configured for {row['project']}."
            )
        pushed = _pushed_heads(have)
        since = datetime.fromisoformat(row["created_at"])
        listed = await checker.list_since(conn, proven, since)
    where = f"https://{'/'.join(proven)}"
    searched = f"Argus searched {where} for a pull request from {branch}"
    if pushed:
        searched += (
            f" or a head you pushed ({', '.join(sorted(h[:12] for h in pushed))})"
        )
    if listed is None:
        return deliverable.PrSearch(
            None,
            f"{searched}; the search could not be completed (the forge list could not"
            " be read in full).",
        )
    notes = [f"{len(listed)} pull requests read"]
    matches: list[tuple[delivery.PrRef, delivery.ForgeSnapshot]] = []
    for ref, snap in listed:
        at_pushed = snap.head_sha is not None and any(
            snap.head_sha.startswith(h) or h.startswith(snap.head_sha) for h in pushed
        )
        if snap.head_ref != branch and not at_pushed:
            continue  # not a candidate: another branch's PR is not worth a note
        why = _verdict(snap, branch, pushed)
        notes.append(f"#{ref.number} {why or 'matches'}")
        if why is None:
            matches.append((ref, snap))
    report = f"{searched}; {', '.join(notes)}."
    if len(matches) != 1:
        if matches:
            report += " More than one matches, so Argus bound none."
        return deliverable.PrSearch(None, report)
    ref, snap = matches[0]
    assert snap.head_sha is not None
    return deliverable.PrSearch(
        deliverable.PrMatch(where, ref.number, ref.url, snap.head_sha, snap.pr_state),
        report,
    )


async def noop_forge_read(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    agent_id: str,
    attempt: int,
    result: TaskResult,
) -> deliverable.NoopForge | None:
    """The forge's word on the task branch for a no-op completion (task deliverable
    spec 3.4.1), read before the write; None when the completion claims no no-op or
    the caller is not the assignee. Unreadable is `readable=False`, never absent."""
    async with db.read() as conn:
        row = await service.task_row(conn, task_id)
        if (
            not deliverable.claims_noop(row, result)
            or row["state"] != "claimed"
            or row["assignee_agent_id"] != agent_id
            or row["attempt"] != attempt
        ):
            return None
        branch = task_branch(task_id)
        repo = (await delivery.repositories(conn)).get(row["project"])
        if repo is None:
            return deliverable.NoopForge(branch, readable=False)
        readable, head = await checker.branch_read(conn, repo, branch)
        if not readable:
            return deliverable.NoopForge(branch, readable=False)
        if head is None:
            return deliverable.NoopForge(branch, readable=True)
        base = await checker.default_branch(conn, repo)
        base_read, base_head = (
            await checker.branch_read(conn, repo, base) if base else (False, None)
        )
        if not base_read or base_head is None:
            return deliverable.NoopForge(branch, readable=False)
        return deliverable.NoopForge(branch, True, head, base_head)


async def reported_pr_rejection(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    agent_id: str,
    attempt: int,
    kind: str | None,
    data: dict | None,
) -> str | None:
    """Why a `pr_opened` milestone is not this task's PR, or None to record it
    (progress milestones spec 3.3). One forge read, outside the write. The PR must be
    in the project's repository (another one is not judged), on the task's branch or at a head the task pushed,
    and created at or after the task. A PR the forge cannot show is not judged (an
    outage must not drop a real PR), nor is a project with no repository configured."""
    if kind != "pr_opened" or not data:
        return None
    async with db.read() as conn:
        row = await service.task_row(conn, task_id)
        if (
            row["state"] != "claimed"
            or row["assignee_agent_id"] != agent_id
            or row["attempt"] != attempt
        ):
            return None  # the write refuses a caller that does not hold the task
        proven = (await delivery.repositories(conn)).get(row["project"])
        if proven is None:
            return None
        ref = delivery.url_ref(str(data.get("url")), proven)
        if ref is None:
            return None  # another repository: the project's forge cannot judge it
        if ref.number != data.get("number"):
            return f"{data.get('url')} is not pull request #{data.get('number')}"
        pushed = _pushed_heads(cont.load(row))
        snap = await checker.snapshot(conn, ref)
    if snap.pr_state is PrState.UNKNOWN or snap.head_sha is None:
        return None
    branch = task_branch(task_id)
    # `_verdict`'s "not one you pushed" is for a bind: a PR reported while the worker
    # keeps pushing is ahead of the heads recorded so far, so it is not judged here.
    why = _verdict(snap, branch, pushed if snap.head_ref != branch else set())
    if why is None and (
        snap.created_at is not None
        and snap.created_at < datetime.fromisoformat(row["created_at"])
    ):
        why = "was created before the task"
    return None if why is None else f"#{ref.number} {why}"


async def _gate_due(conn: aiosqlite.Connection, row: aiosqlite.Row) -> bool:
    """Whether the completion may not wait in review: auto-merge on a `pr_merged`
    task, or acceptance off."""
    from argus_api.settings import service as settings_svc

    project = row["project"]
    return not await settings_svc.acceptance_enabled(conn, project) or (
        Deliverable(row["deliverable"]) is Deliverable.PR_MERGED
        and await settings_svc.auto_merge_enabled(conn, project)
    )


async def read_gate(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    agent_id: str,
    attempt: int,
    search: deliverable.PrSearch | None,
) -> deliverable.ForgeGate | None:
    """The forge's word a completion needs when it may not wait in review (task
    deliverable spec 3.4): a `pr_merged` task under `delivery.auto_merge`, or a
    green or merged one with `review.acceptance` off. Read here and outside the
    write. None when no such gate is due (the settings leave the review path, another
    deliverable, a caller that is not the assignee). The facts are the stored delivery
    projection's (`delivery_process.stored_delivery`); no forge read happens here."""
    from argus_api.tasks import delivery_process

    async with db.read() as conn:
        row = await service.task_row(conn, task_id)
        level = Deliverable(row["deliverable"])
        if (
            level not in FORGE_DELIVERABLES
            or row["state"] != "claimed"
            or row["assignee_agent_id"] != agent_id
            or row["attempt"] != attempt
        ):
            return None
        if await _gate_due(conn, row):
            # The stored facts, the same ones the task view and the process route
            # report: `completion_refresh` stored a bind or a first read before this.
            seen = await delivery_process.stored_delivery(conn, task_id)
        else:
            return None
    if seen is None:
        return deliverable.ForgeGate(PrState.UNKNOWN, None)
    return deliverable.ForgeGate(seen.pr_state, seen.checks_combined)


async def completion_refresh(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    agent_id: str,
    attempt: int,
    search: deliverable.PrSearch | None,
    result: TaskResult,
    policy_path: Path | None = None,
) -> None:
    """Store the forge facts the completion gate is about to read, outside the write.
    A PR `find_pr` matched is stored from that read; otherwise the task's PR (and a
    reviewer's parent PR) is read and stored as a forge event. The gate then reads
    only the stored facts, so it agrees with the task view and the process route
    (task delivery process spec 3.7)."""
    from argus_api.tasks import delivery_process

    async with db.read() as conn:
        row = await service.task_row(conn, task_id)
    if (
        row["state"] != "claimed"
        or row["assignee_agent_id"] != agent_id
        or row["attempt"] != attempt
    ):
        return  # the write refuses a caller that does not hold the task
    if search is not None and search.match is not None:
        match = search.match
        now = datetime.now(UTC)
        seen = Delivery(
            pr=match.url,
            pr_state=match.state,
            merged_at=None,
            checked_at=now,
            flags=[],
            accept_decision_id=None,
            accept_blocked=None,
            head=ShaFact(
                sha=match.head_sha,
                ref=task_branch(task_id),
                source=FactOrigin.FORGE,
                checked_at=now,
            ),
        )
        async with db.write() as tx:
            await delivery_process.refresh(tx, task_id, seen)
        return
    from argus_api.settings import service as settings_svc
    from argus_api.tasks import independent_review as indep

    ids: list[str] = []
    async with db.read() as conn:
        if row["kind"] == indep.CODE_REVIEW_KIND:
            verdict = (result.data or {}).get("verdict")
            if row["parent_id"] and verdict in ("approve", indep.FIX_VERDICT):
                ids.append(row["parent_id"])  # the review gate reads the parent's PR
        elif Deliverable(row["deliverable"]) in FORGE_DELIVERABLES and (
            await _gate_due(conn, row)
            or (
                await settings_svc.get_review(
                    conn, policy_path or indep.model_policy_path, row["project"]
                )
            ).mode
            != "off"
        ):
            ids.append(task_id)
    for i in ids:
        await delivery_process.refresh_task(
            db, checker, i, clear_unread=True, fresh=True
        )


def _pushed_heads(have: Continuation) -> set[str]:
    heads = {
        a.head_sha
        for a in have.artifacts
        if a.kind in (ArtifactKind.COMMIT, ArtifactKind.BRANCH) and a.head_sha
    }
    if have.wip and have.wip.ref:
        heads.add(have.wip.ref)
    return {h.lower() for h in heads}


def _verdict(snap: delivery.ForgeSnapshot, branch: str, pushed: set[str]) -> str | None:
    """Why a PR is not this attempt's, or None when it is."""
    if snap.pr_state is PrState.UNKNOWN or snap.head_sha is None:
        return "unreadable"
    if snap.pr_state is PrState.CLOSED:
        return "closed"
    at_pushed = any(
        snap.head_sha.startswith(h) or h.startswith(snap.head_sha) for h in pushed
    )
    if snap.head_ref != branch and not at_pushed:
        return f"is from {snap.head_ref or 'an unknown branch'}, not this attempt's"
    if pushed and not at_pushed:
        return f"head {snap.head_sha[:12]} is not one you pushed"
    return None


async def bind(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    body: PrBinding,
    actor: str,
) -> Task:
    async with db.read() as conn:
        row = await service.task_row(conn, task_id)
        ref = delivery.PrRef(*await _repository(conn, row, body), body.number)
        previous = await _bound(conn, row, ref, body)
        if previous is _REPLAY:
            return await service.get_task(conn, task_id)
        seen = await checker.snapshot(conn, ref)
        await _original(conn, row, ref, body, seen)
    if seen.pr_state is PrState.UNKNOWN or seen.head_sha is None:
        raise ConflictError(
            f"the forge could not confirm pull request {ref.url}",
            code="pr_unverified",
            details=[f"pr_state: {seen.pr_state}", *seen.partial],
        )
    if seen.head_sha != body.head_sha:
        raise ConflictError(
            f"pull request {ref.url} is at {seen.head_sha}, not {body.head_sha}",
            code="pr_stale_head",
            details=[f"forge head: {seen.head_sha}"],
        )
    if body.follow_up_of and seen.base_ref is None:
        raise ConflictError(
            f"the forge shows no base branch for {ref.url}", code="pr_unverified"
        )
    async with db.write() as tx:
        row = await service.task_row(tx.conn, task_id)
        previous = await _bound(tx.conn, row, ref, body)
        if previous is _REPLAY:
            return await service.get_task(tx.conn, task_id)
        await _original(tx.conn, row, ref, body, seen)
        if previous and previous.get("base_ref") not in (None, seen.base_ref):
            raise ConflictError(
                f"pull request {ref.url} changed base from {previous['base_ref']}"
                f" to {seen.base_ref}",
                code="pr_base_changed",
            )
        have = cont.load(row)
        pr = ContinuationArtifact(
            kind=ArtifactKind.PR,
            ref=str(ref.number),
            url=ref.url,
            head_sha=body.head_sha,
            state=ArtifactState(seen.pr_state.value),
            provenance=ContinuationProvenance.ORCHESTRATOR,
            observed_at=tx.now,
            note=(
                f"follow-up of task {body.follow_up_of}, bound after a forge read"
                if body.follow_up_of
                else "bound by reconciliation after a forge read"
            ),
        )
        after = await cont.store(
            tx,
            task_id,
            have,
            have.model_copy(
                update={"artifacts": cont.upsert_artifact(have.artifacts, pr)}
            ),
            actor,
            EVENT,
            audit=False,  # the event below says who and why
        )
        await record(
            tx,
            actor,
            "task",
            task_id,
            EVENT,
            {
                "reason": clean(body.reason, 1000),
                "repository": f"https://{ref.host}/{ref.owner}/{ref.repo}",
                "number": ref.number,
                "url": ref.url,
                "head_sha": body.head_sha,
                "pr_state": seen.pr_state.value,
                "task_state": row["state"],
                "revision": after.revision,
                "base_ref": seen.base_ref,
                "follow_up_of": body.follow_up_of,
                "previous_head_sha": previous.get("head_sha") if previous else None,
            },
        )
    # The forge read behind the bind is a forge event: store it on the projection.
    from argus_api.tasks import delivery_process

    await delivery_process.refresh_task(db, checker, task_id)
    async with db.read() as conn:
        return await service.get_task(conn, task_id)


async def _repository(
    conn: aiosqlite.Connection, row: aiosqlite.Row, body: PrBinding
) -> tuple[str, str, str]:
    """The task project's proven repository, which the caller must have named. Checked
    before the forge read, so a credential never goes to a repository from input."""
    project = row["project"]
    proven = (await delivery.repositories(conn)).get(project)
    if proven is None:
        raise ValidationFailedError(
            f"project {project} has no repository configured",
            code="deliverable_repository",
            details=[f"project: {project}"],
        )
    if delivery.parse_repository(body.repository) != proven:
        raise ValidationFailedError(
            f"{body.repository} is not the repository of project {project}",
            code="pr_wrong_repository",
            details=[f"repository: https://{'/'.join(proven)}"],
        )
    return proven


_REPLAY: dict = {}


async def _bound(
    conn: aiosqlite.Connection, row: aiosqlite.Row, ref: delivery.PrRef, body: PrBinding
) -> dict | None:
    """What binding this PR already has: `_REPLAY` when it is this very request, None
    when none, else the newest binding's event data (a compare-and-set advance). A
    PR bound to another head moves only when the caller names that head as
    `expected_head_sha` (409 `pr_stale_binding` when it is not, or nothing is bound);
    without it the PR is `pr_already_bound`. The follow-up relationship never changes
    once bound."""
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ? ORDER BY id DESC",
        (row["id"], EVENT),
    ) as cur:
        events = [json.loads(raw) for (raw,) in await cur.fetchall()]
    latest = next((d for d in events if d.get("url") == ref.url), None)
    if latest is None:
        if body.expected_head_sha:
            raise ConflictError(
                f"pull request {ref.url} is not bound to this task",
                code="pr_stale_binding",
            )
        return None
    same_head = latest.get("head_sha") == body.head_sha
    if (latest.get("follow_up_of") or None) != body.follow_up_of:
        raise ConflictError(
            f"pull request {ref.url} is bound with another follow-up relationship",
            code="pr_already_bound",
            details=[f"bound follow_up_of: {latest.get('follow_up_of')}"],
        )
    if same_head:
        return _REPLAY
    if body.expected_head_sha is None:
        raise ConflictError(
            f"pull request {ref.url} is bound to head {latest.get('head_sha')}",
            code="pr_already_bound",
            details=[f"bound head: {latest.get('head_sha')}"],
        )
    if body.expected_head_sha != latest.get("head_sha"):
        raise ConflictError(
            f"pull request {ref.url} is bound to head {latest.get('head_sha')},"
            f" not {body.expected_head_sha}",
            code="pr_stale_binding",
            details=[f"bound head: {latest.get('head_sha')}"],
        )
    return latest


async def _original(
    conn: aiosqlite.Connection,
    row: aiosqlite.Row,
    ref: delivery.PrRef,
    body: PrBinding,
    seen: delivery.ForgeSnapshot,
) -> None:
    """A declared follow-up must name another task of the same project that itself
    delivered this PR, created no later than the PR (422 `follow_up_original`); nothing else makes an older PR this
    task's."""
    original = body.follow_up_of
    if original is None:
        return
    if original == row["id"] or not await delivery.original_holds_pr(
        conn, row["project"], original, ref, seen.created_at
    ):
        raise ValidationFailedError(
            f"task {original} is not an earlier task of {row['project']} that"
            f" delivered {ref.url}",
            code="follow_up_original",
            details=[f"follow_up_of: {original}"],
        )


async def reconcile_delivery(
    db: Database,
    checker: delivery.PrChecker,
    task_id: str,
    body: DeliveryReconciliation,
    actor: str,
) -> Task:
    """`failed` (deliverable_missing) -> `in_review` when the bound PR merged at the
    named head. Every check runs again inside the write, so of concurrent requests
    exactly one moves the task and the others replay."""
    async with db.read() as conn:
        row = await service.task_row(conn, task_id)
        ref = delivery.PrRef(*await _repository(conn, row, body), body.number)
        if await _reconciled(conn, task_id, ref, body):
            return await service.get_task(conn, task_id)
        await _eligible(conn, row, ref, body)
        seen = await checker.snapshot(conn, ref)
    if seen.pr_state is PrState.UNKNOWN or seen.head_sha is None:
        raise ConflictError(
            f"the forge could not confirm pull request {ref.url}",
            code="pr_unverified",
            details=[f"pr_state: {seen.pr_state}", *seen.partial],
        )
    if seen.head_sha != body.head_sha:
        raise ConflictError(
            f"pull request {ref.url} is at {seen.head_sha}, not {body.head_sha}",
            code="pr_stale_head",
            details=[f"forge head: {seen.head_sha}"],
        )
    if seen.pr_state is not PrState.MERGED:
        raise ConflictError(
            f"pull request {ref.url} is {seen.pr_state}, not merged",
            code="pr_not_merged",
            details=[f"pr_state: {seen.pr_state}"],
        )
    if seen.merge_sha is None:
        raise ConflictError(
            f"the forge reports no merge commit for {ref.url}",
            code="pr_unverified",
            details=["merge_commit_sha: missing", *seen.partial],
        )
    async with db.write() as tx:
        row = await service.task_row(tx.conn, task_id)
        if await _reconciled(tx.conn, task_id, ref, body):
            return await service.get_task(tx.conn, task_id)
        failure = await _eligible(tx.conn, row, ref, body)
        branches = {
            a.ref for a in cont.load(row).artifacts if a.kind is ArtifactKind.BRANCH
        }
        if branches and seen.head_ref not in branches:
            raise ConflictError(
                f"pull request {ref.url} is from {seen.head_ref}, not the task's branch",
                code="pr_branch_mismatch",
                details=[f"task branch: {b}" for b in sorted(branches)],
            )
        return await service.review_failed(
            tx,
            row,
            actor,
            DELIVERY_EVENT,
            {
                "reason": clean(body.reason, 1000),
                "failure_event_id": body.failure_event_id,
                "failure_reason": failure.get("reason"),
                "failure_class": "deliverable_missing",
                "repository": f"https://{ref.host}/{ref.owner}/{ref.repo}",
                "number": ref.number,
                "url": ref.url,
                "head_sha": body.head_sha,
                "head_ref": seen.head_ref,
                "merge_sha": seen.merge_sha,
                "merged_at": seen.merged_at.isoformat() if seen.merged_at else None,
                "revision": cont.load(row).revision,
            },
        )


async def _eligible(
    conn: aiosqlite.Connection,
    row: aiosqlite.Row,
    ref: delivery.PrRef,
    body: DeliveryReconciliation,
) -> dict:
    """The facts Argus holds, checked before the forge read and again in the write:
    the failure the caller named is the current one and is `deliverable_missing`, and
    the named PR is the one bound to the task at the named head. Returns that
    failure's event data."""
    if row["state"] != "failed":
        raise ConflictError(
            f"task is {row['state']}, not failed", code="task_not_failed"
        )
    async with conn.execute(
        "SELECT id, data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND json_extract(data, '$.to') = 'failed' ORDER BY id DESC LIMIT 1",
        (row["id"],),
    ) as cur:
        found = await cur.fetchone()
    if (
        found is None
        or found[0] != body.failure_event_id
        or row["attempt"] != body.attempt
    ):
        raise ConflictError(
            "the task's failure is not the one named",
            code="stale_failure",
            details=[
                f"attempt: {row['attempt']}",
                f"failure_event_id: {found[0] if found else None}",
            ],
        )
    failure = json.loads(found[1])
    if failure.get("reason") != "channel_error" or not _DELIVERABLE_MISSING.search(
        str(failure.get("error") or "")
    ):
        raise ConflictError(
            "the task did not fail for a missing deliverable",
            code="failure_not_deliverable_missing",
            details=[f"failure reason: {failure.get('reason')}"],
        )
    bound = await _bound_heads(conn, row["id"], ref)
    if body.head_sha not in bound:
        raise ConflictError(
            f"pull request {ref.url} is not bound at {body.head_sha}",
            code="pr_stale_head" if bound else "pr_not_bound",
            details=[f"bound head: {h}" for h in bound]
            or ["bind it first with reconcile-pr"],
        )
    repos = await delivery.repositories(conn)
    others = {
        r
        for r in [
            delivery.extract([], [a], repos.get(row["project"]), set(repos.values()))
            for a in cont.load(row).artifacts
            if a.kind is ArtifactKind.PR
        ]
        if r != ref
    }
    if others:
        raise ConflictError(
            "the task holds more than one pull request",
            code="pr_ambiguous",
            details=[f"also: {r.url if r else 'an unresolved PR'}" for r in others],
        )
    return failure


async def _bound_heads(
    conn: aiosqlite.Connection, task_id: str, ref: delivery.PrRef
) -> list[str]:
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ?",
        (task_id, EVENT),
    ) as cur:
        rows = [json.loads(raw) for (raw,) in await cur.fetchall()]
    return [d["head_sha"] for d in rows if d.get("url") == ref.url]


async def _reconciled(
    conn: aiosqlite.Connection,
    task_id: str,
    ref: delivery.PrRef,
    body: DeliveryReconciliation,
) -> bool:
    """True when this failure was already reconciled with this PR and head (a replay);
    another PR or head for the same failure is refused."""
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ?",
        (task_id, DELIVERY_EVENT),
    ) as cur:
        for (raw,) in await cur.fetchall():
            data = json.loads(raw)
            if data.get("failure_event_id") != body.failure_event_id:
                continue
            if (data.get("url"), data.get("head_sha")) == (ref.url, body.head_sha):
                return True
            raise ConflictError(
                "this failure was reconciled with another pull request or head",
                code="delivery_already_reconciled",
                details=[f"url: {data.get('url')}", f"head: {data.get('head_sha')}"],
            )
    return False
