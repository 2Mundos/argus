"""What the merge queue does with a verified entry in `land` (docs/specs/merge-queue.spec.md
3.8): it posts the queue's status and, when the PR's task asked for it, merges the PR and
reads back that exactly the tested tree landed on the tested base.

`landing_base` is stored before the merge call. From then on only a read of the forge ends
the entry, so a crash or a timeout never merges twice and never verifies a merged PR again.
"""

import json
import logging
from dataclasses import dataclass
from datetime import timedelta

import aiosqlite
from argus_core.delivery import Delivery, PrState
from argus_core.settings import MergeQueueSetting
from argus_core.tasks import Deliverable, Review, TaskState

from argus_api import merge_queue as mq
from argus_api.db import Database, Tx, ts
from argus_api.decisions import store as decisions
from argus_api.errors import ConflictError, ValidationFailedError
from argus_api.merge_queue_forge import STATUS_CONTEXT, LandingForge, Pull
from argus_api.settings import service as settings_svc
from argus_api.tasks import delivery, readiness, review_policy
from argus_api.tasks import independent_review as indep
from argus_api.tasks import service as tasks_svc
from argus_api.tasks.independent_review._shared import get_model_policy_path

log = logging.getLogger(__name__)

UNREAD = "the forge could not be read before the merge"
MAX_MERGE_CALLS = 2


@dataclass(frozen=True)
class Rejection:
    """Why the queue rejected the head a task asked to merge."""

    verdict: mq.Verdict
    base_sha: str | None
    reason: str | None  # names the files of a conflict
    check: str | None  # the check that failed or timed out
    log_tail: str  # its output: written by the PR's code, never to be trusted


@dataclass(frozen=True)
class Landing:
    """How the queue lands a task's PR: no worker merges it."""

    base: str
    # Forge checks that say nothing about the merge: those the queue replaces, and its
    # own status, which it posts only after it was asked.
    replaced: frozenset[str]
    rejection: Rejection | None = None


async def landing_of(
    conn: aiosqlite.Connection, parent: aiosqlite.Row, pr: str, head_sha: str | None
) -> Landing | None:
    """None when the merge queue does not land this task's PR."""
    if Deliverable(parent["deliverable"]) is not Deliverable.PR_MERGED:
        return None
    setting = (await settings_svc.merge_queues(conn)).get(parent["project"])
    if setting is None or setting.mode != "land" or not setting.base:
        return None
    async with conn.execute(
        "SELECT * FROM merge_queue_entries WHERE project = ? AND pr = ?"
        " AND head_sha = ? AND task_id = ? ORDER BY id DESC LIMIT 1",
        (parent["project"], pr, (head_sha or "").lower(), parent["id"]),
    ) as cur:
        entry = await cur.fetchone()
    rejection = None
    if entry and entry["verdict"] in mq.REJECTED and not entry["retried_by"]:
        # The first check that fails ends the run, so it is the last one.
        last = (json.loads(entry["checks_json"] or "[]") or [{}])[-1]
        rejection = Rejection(
            mq.Verdict(entry["verdict"]),
            entry["base_sha"],
            entry["reason"],
            last.get("name"),
            last.get("log_tail") or "",
        )
    return Landing(
        setting.base, frozenset({*setting.forge_checks, STATUS_CONTEXT}), rejection
    )


def forge_approver(setting: MergeQueueSetting, seen: Delivery) -> str | None:
    evidence = seen.review
    if (
        setting.mode != "land"
        or seen.pr_state != PrState.OPEN
        or not seen.head
        or not evidence
        or evidence.sha != seen.head.sha
        or evidence.changes_requested is not False
        or seen.partial
        or seen.stale
    ):
        return None
    allowed = {name.lower() for name in setting.approvers}
    return next(
        (name for name in evidence.approved_by or [] if name.lower() in allowed), None
    )


async def approved_on_forge(
    conn: aiosqlite.Connection, row: aiosqlite.Row, seen: Delivery | None
) -> bool:
    """A live alternative for dispatch, or proof of its successful landing for settlement."""
    if (
        row["deliverable"] != Deliverable.PR_MERGED
        or not seen
        or not seen.head
        or not seen.head.sha
        or seen.stale
    ):
        return False
    if seen.pr_state == PrState.MERGED:
        async with conn.execute(
            "SELECT 1 FROM merge_queue_entries WHERE task_id = ? AND pr = ? AND head_sha = ?"
            " AND forge_approver IS NOT NULL AND landed_sha IS NOT NULL AND reason IS NULL",
            (row["id"], seen.pr, seen.head.sha.lower()),
        ) as cur:
            return await cur.fetchone() is not None
    if not seen.review or not seen.review.approved_by:
        return False
    setting = (await settings_svc.merge_queues(conn)).get(row["project"])
    return bool(
        setting
        and seen.base
        and seen.base.ref == setting.base
        and forge_approver(setting, seen)
    )


async def can_take_approval(
    tx: Tx,
    row: aiosqlite.Row,
    seen: Delivery | None,
) -> bool:
    """When an approval can replace the need to find a model reviewer."""
    if (
        not seen
        or seen.pr_state != PrState.OPEN
        or not seen.head
        or not seen.head.sha
        or row["review"] != Review.NONE
        or row["state"] != TaskState.IN_REVIEW
        or not delivery._FULL_SHA.fullmatch(seen.head.sha)
        or tx.now - seen.checked_at > timedelta(seconds=indep.FORGE_FRESH_S)
        or not await approved_on_forge(tx.conn, row, seen)
        or await indep.has_active_reviewer(tx.conn, row["id"])
    ):
        return False
    task = await tasks_svc.get_task(tx.conn, row["id"])
    return readiness.decide_merge(
        task, await settings_svc.auto_merge_setting(tx.conn, task.project)
    ).may_merge


async def has_request(conn: aiosqlite.Connection, task_id: str) -> bool:
    """Whether the queue still has a merge to do for the task."""
    async with conn.execute(
        "SELECT 1 FROM merge_queue_entries WHERE task_id = ? AND state != 'done'",
        (task_id,),
    ) as cur:
        return await cur.fetchone() is not None


async def refusal(
    conn: aiosqlite.Connection,
    task_id: str,
    pr: str,
    head_sha: str,
    moot: str | None = None,
) -> tuple[str | None, bool]:
    """(why the queue may not merge this head for the task, whether an approval on the
    forge by one of the `approvers` lifts it) (3.2). `moot` is an open decision that the
    request itself answers."""
    row = await tasks_svc.task_row(conn, task_id)
    task = await tasks_svc.get_task(conn, task_id)
    if (
        task.state is not TaskState.IN_REVIEW
        or row["block_reason"] != indep.AWAITING_FORGE
        or row["archived_at"]
        or row["review"] != Review.NONE
        or row["kind"] == indep.CODE_REVIEW_KIND
        or set(await decisions.open_ids(conn, "task", task_id)) - {moot}
        or await indep.has_active_reviewer(conn, task_id)
    ):
        return "its task is no longer waiting for this merge", False
    from argus_api.tasks import steward

    repair = await steward.pending_repair(conn, task_id)
    if repair and indep._same_sha(repair.get("head_sha"), head_sha):
        return "a repair is pending", False
    ref = await delivery.reference(conn, task)
    if ref is None or ref.url != pr:
        return "its task has another pull request", False
    grant = readiness.decide_merge(
        task, await settings_svc.auto_merge_setting(conn, task.project)
    )
    if task.deliverable is not Deliverable.PR_MERGED or not grant.may_merge:
        return "its task may not merge", False
    if await review_policy.human_gate(conn, row, pr, head_sha):
        return "a person merges this pull request", False
    review = await settings_svc.get_review(conn, get_model_policy_path(), task.project)
    if review.mode == "off":
        return None, False
    allowed, why = await indep.merge_gate_status(conn, row, pr=pr, head_sha=head_sha)
    if not allowed:
        return why or "independent_review_required", True
    if await indep.is_waived(conn, task_id):
        return "a waived review is not an approval", True
    return None, False


async def request(
    tx: Tx, task_id: str, pr: str, head_sha: str, actor: str, moot: str | None = None
) -> int:
    """Ask the queue to merge exactly this head of the task's PR; returns the entry. The
    same head asked again is the same entry. `moot`: see `refusal`."""
    task = await tasks_svc.get_task(tx.conn, task_id)
    setting = (await settings_svc.merge_queues(tx.conn)).get(task.project)
    if setting is None or setting.mode != "land":
        raise ConflictError("the merge queue of this project does not land")
    ref = await delivery.reference(tx.conn, task)
    if ref is None or ref.url != pr:
        raise ValidationFailedError("this is not the task's pull request")
    if not delivery._FULL_SHA.fullmatch(head_sha):
        raise ValidationFailedError("head_sha must be a full commit SHA")
    head_sha = head_sha.lower()
    why, liftable = await refusal(tx.conn, task_id, pr, head_sha, moot)
    if why and not (liftable and setting.approvers):
        raise ConflictError(f"the merge queue may not merge this head: {why}")
    async with tx.conn.execute(
        "SELECT * FROM merge_queue_entries WHERE project = ? AND pr = ?"
        " AND head_sha = ? AND retried_by IS NULL"
        " AND (verdict IS NOT 'cancelled' OR cancelled_by IS NOT NULL)",
        (task.project, pr, head_sha),
    ) as cur:
        entry = await cur.fetchone()
    if entry is not None:
        unmerged = entry["verdict"] == mq.Verdict.PASSED and not entry["landed_sha"]
        if entry["task_id"] and not unmerged:
            return entry["id"]
        if entry["cancelled_by"]:
            raise ConflictError("an operator took this head out of the queue")
        if entry["state"] != "done":
            await tx.conn.execute(
                "UPDATE merge_queue_entries SET task_id = ? WHERE id = ?",
                (task_id, entry["id"]),
            )
            await mq._event(tx, entry, "requested", actor=actor, task_id=task_id)
            return entry["id"]
        # Verified on sight, on a base that may be gone: verify it for the merge.
        await tx.conn.execute(
            "UPDATE merge_queue_entries SET retried_by = ? WHERE id = ?",
            (actor, entry["id"]),
        )
    async with tx.conn.execute(
        "INSERT INTO merge_queue_entries"
        " (project, pr, pr_number, head_sha, task_id, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?) RETURNING *",
        (task.project, pr, ref.number, head_sha, task_id, ts(tx.now)),
    ) as cur:
        added = await cur.fetchone()
    assert added is not None
    await mq._event(tx, added, "requested", actor=actor, task_id=task_id)
    return added["id"]


async def halt(tx: Tx, entry: aiosqlite.Row, reason: str) -> None:
    """Land nothing more in the project; the first reason is kept."""
    await tx.conn.execute(
        "INSERT INTO merge_queue_halts (project, entry_id, reason, halted_at)"
        " VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
        (entry["project"], entry["id"], reason, ts(tx.now)),
    )
    await mq._event(tx, entry, "halted", reason=reason)


async def resume(tx: Tx, project: str, actor: str) -> None:
    async with tx.conn.execute(
        "DELETE FROM merge_queue_halts WHERE project = ? RETURNING entry_id", (project,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise ConflictError("the merge queue is not halted")
    async with tx.conn.execute(
        "SELECT * FROM merge_queue_entries WHERE id = ?", (row["entry_id"],)
    ) as cur:
        entry = await cur.fetchone()
    assert entry is not None
    await mq._event(tx, entry, "resumed", actor=actor)


async def _running(conn: aiosqlite.Connection, entry_id: int) -> aiosqlite.Row | None:
    async with conn.execute(
        "SELECT * FROM merge_queue_entries WHERE id = ? AND state = 'running'",
        (entry_id,),
    ) as cur:
        return await cur.fetchone()


async def _landing(tx: Tx, project: str) -> MergeQueueSetting | None:
    """The setting while it still says `land`."""
    setting = (await settings_svc.merge_queues(tx.conn)).get(project)
    return setting if setting and setting.mode == "land" else None


def _changed(entry: aiosqlite.Row, base: str | None, setting: MergeQueueSetting) -> str:
    """Why what was tested is no longer what `setting` asks for, or ""."""
    if setting.base != base:
        return "the base branch of the queue changed"
    if entry["checks_digest"] != mq.checks_digest(setting):
        return "the checks of the queue changed"
    return ""


def _ineligible(pull: Pull, base: str | None) -> bool:
    return pull.state != "open" or pull.draft or pull.fork or pull.base_ref != base


class Lander:
    def __init__(self, db: Database, forge: LandingForge) -> None:
        self.db = db
        self.forge = forge

    async def _finish(self, entry_id: int, outcome: mq.Outcome) -> None:
        async with self.db.write() as tx:
            await mq.finish(tx, entry_id, outcome)

    async def _again(self, entry_id: int, reason: str) -> None:
        """Back to waiting at its place, to be verified on the base of that moment."""
        async with self.db.write() as tx:
            await self._requeue(tx, entry_id, reason)

    async def _requeue(self, tx: Tx, entry_id: int, reason: str) -> None:
        if entry := await _running(tx.conn, entry_id):
            await tx.conn.execute(
                "UPDATE merge_queue_entries SET landing_base = NULL, landing_calls = 0, forge_approver = NULL"
                " WHERE id = ?",
                (entry_id,),
            )
            await mq._requeue(
                tx, entry, reason, infra_retries=entry["infra_retries"], interruptions=0
            )

    async def _post(
        self,
        project: str,
        ref: delivery.PrRef,
        head: str,
        verdict: mq.Verdict,
        base: str | None,
        sha: str | None,
    ) -> bool:
        return await self.forge.post_status(
            project,
            ref,
            head,
            passed=verdict == mq.Verdict.PASSED,
            text=f"{verdict.value} when merged with {base}"
            + (f" at {sha[:9]}" if sha else ""),
        )

    async def publish_pending(self, listed: dict[str, list[delivery.OpenPr]]) -> None:
        """Retry only the last unpublished verdict of a still eligible head."""
        eligible = {
            (p, pr.ref.url, pr.head_sha): pr
            for p, prs in listed.items()
            for pr in prs
            if not pr.draft and not pr.fork
        }
        async with (
            self.db.read() as conn,
            conn.execute(
                "SELECT id FROM merge_queue_entries WHERE status_state = 'pending'"
                " AND state = 'done' AND retried_by IS NULL"
            ) as cur,
        ):
            pending = await cur.fetchall()
        for row in pending:
            async with (
                self.db.read() as conn,
                conn.execute(
                    "SELECT * FROM merge_queue_entries WHERE id = ? AND retried_by IS NULL"
                    " AND status_state = 'pending'",
                    (row["id"],),
                ) as cur,
            ):
                entry = await cur.fetchone()
                if not entry:
                    continue
                project = entry["project"]
                pr = eligible.get((project, entry["pr"], entry["head_sha"]))
                setting = (await settings_svc.merge_queues(conn)).get(project)
                if (
                    not pr
                    or not setting
                    or setting.mode != "land"
                    or pr.base_ref != setting.base
                    or _changed(entry, entry["verified_base"], setting)
                ):
                    continue
            if await self._post(
                project,
                pr.ref,
                pr.head_sha,
                mq.Verdict(entry["verdict"]),
                setting.base,
                entry["base_sha"],
            ):
                async with self.db.write() as tx:
                    await tx.conn.execute(
                        "UPDATE merge_queue_entries SET status_state = 'posted' WHERE id = ?",
                        (entry["id"],),
                    )
                    await mq._event(tx, entry, "status_posted")

    async def conclude(self, job: mq.Job, outcome: mq.Outcome) -> None:
        async with self.db.write() as tx:
            entry = await _running(tx.conn, job.entry_id)
            if entry is None:
                return
            setting = await _landing(tx, job.project)
            if setting is None:
                return await self._verified_only(tx, job.entry_id, outcome)
            if changed := _changed(entry, job.setting.base, setting):
                return await self._requeue(tx, job.entry_id, changed)
            if outcome.verdict in (mq.Verdict.INFRA_ERROR, mq.Verdict.CANCELLED):
                return await mq.finish(tx, job.entry_id, outcome)
        posted = await self._post(
            job.project,
            job.ref,
            job.head_sha,
            outcome.verdict,
            job.setting.base,
            outcome.base_sha,
        )
        failed = self.forge.failed
        if not posted:
            log.warning("merge-queue: no status on entry %s", job.entry_id)
        async with self.db.write() as tx:
            entry = await _running(tx.conn, job.entry_id)
            if entry is None:
                return
            if outcome.verdict != mq.Verdict.PASSED or entry["task_id"] is None:
                await tx.conn.execute(
                    "UPDATE merge_queue_entries SET status_state = ? WHERE id = ?",
                    ("posted" if posted else "pending", job.entry_id),
                )
                return await mq.finish(tx, job.entry_id, outcome)
        if not posted:
            return await self._unread(job, outcome, failed)
        await self._land(job, outcome)

    async def _verified_only(self, tx: Tx, entry_id: int, outcome: mq.Outcome) -> None:
        """The queue does not land (any more): the verdict stands, nothing is merged."""
        await tx.conn.execute(
            "UPDATE merge_queue_entries SET task_id = NULL WHERE id = ?"
            " AND state = 'running'",
            (entry_id,),
        )
        await mq.finish(tx, entry_id, outcome)

    async def _unread(self, job: mq.Job, outcome: mq.Outcome, failed: str) -> None:
        reason = (
            f"{UNREAD}: {failed}"
            if self.forge.ready(job.project, job.ref)
            else "the project has no landing credential for its repository"
        )
        await self._finish(
            job.entry_id,
            mq.Outcome(
                mq.Verdict.INFRA_ERROR,
                outcome.base_sha,
                outcome.tree_sha,
                outcome.checks,
                reason,
            ),
        )

    async def _land(self, job: mq.Job, outcome: mq.Outcome) -> None:
        """Everything the merge depends on, read again; the base last."""
        assert outcome.base_sha and outcome.tree_sha and job.setting.base
        pull = await self.forge.pull(job.project, job.ref)
        if pull is None:
            return await self._unread(job, outcome, self.forge.failed)
        reason = None
        if _ineligible(pull, job.setting.base):
            reason = "the pull request is closed or no longer eligible"
        elif pull.head_sha != job.head_sha:
            reason = "the pull request has a new head"
        if reason:
            return await self._finish(
                job.entry_id, mq.Outcome(mq.Verdict.CANCELLED, reason=reason)
            )
        seen = await self.forge.gates(job.project, job.ref)
        if seen is None:
            return await self._unread(job, outcome, self.forge.failed)
        tip = await self.forge.tip(job.project, job.ref, job.setting.base)
        if tip is None:
            return await self._unread(job, outcome, self.forge.failed)
        async with self.db.write() as tx:
            entry = await _running(tx.conn, job.entry_id)
            if entry is None:
                return
            setting = await _landing(tx, job.project)
            if setting is None:
                return await self._verified_only(tx, job.entry_id, outcome)
            if job.project in await mq.halts(tx.conn):
                return await self._requeue(tx, job.entry_id, mq.HALTED)
            if changed := _changed(entry, job.setting.base, setting):
                return await self._requeue(tx, job.entry_id, changed)
            if tip != outcome.base_sha:
                return await self._requeue(tx, job.entry_id, "the base moved")
            await mq.store_result(tx, job.entry_id, outcome)
            await tx.conn.execute(
                "UPDATE merge_queue_entries SET landing_base = ? WHERE id = ?",
                (setting.base, job.entry_id),
            )
        await self._settle(job.entry_id, seen)

    async def settle(self, entry_id: int) -> None:
        await self._settle(entry_id, None)

    async def _settle(self, entry_id: int, seen: Delivery | None) -> None:
        """With fresh gates, send once. On recovery read back before any further call."""
        status: int | None = None
        while True:
            async with self.db.read() as conn:
                entry = await _running(conn, entry_id)
                repositories = await delivery.repositories(conn)
            if entry is None:
                return
            project, base = entry["project"], entry["landing_base"]
            repo = repositories.get(project)
            ref = delivery.url_ref(entry["pr"], repo) if repo else None
            if ref is None or not self.forge.ready(project, ref):
                return await self._stopped(
                    entry, "a merge was sent, but the forge can no longer be read"
                )
            if seen is not None:
                style = await self._may_send(entry_id, ref, seen)
                if style is None:
                    return
                status = await self.forge.merge(project, ref, entry["head_sha"], style)
            pull = await self.forge.pull(project, ref)
            if pull is None:
                return await self._wait(entry_id)
            if pull.state == "merged":
                async with self.db.read() as conn:
                    sent = await _running(conn, entry_id)
                if sent:
                    await self._landed(sent, ref, pull.merge_sha, pull.head_sha)
                return
            if pull.state == "closed" or pull.head_sha != entry["head_sha"]:
                reason = "the pull request was closed or got a new head"
                cancelled = mq.Outcome(mq.Verdict.CANCELLED, reason=reason)
                return await self._finish(entry_id, cancelled)
            if entry["landing_calls"] + (seen is not None) >= MAX_MERGE_CALLS:
                break
            if _ineligible(pull, base):
                reason = "the pull request is no longer eligible"
                cancelled = mq.Outcome(mq.Verdict.CANCELLED, reason=reason)
                return await self._finish(entry_id, cancelled)
            seen = await self.forge.gates(project, ref)
            if seen is None:
                return await self._wait(entry_id)
            tip = await self.forge.tip(project, ref, base)
            if tip is None:
                return await self._wait(entry_id)
            if tip != entry["base_sha"]:
                return await self._again(entry_id, "the base moved")
        answer = f"HTTP {status}" if status else "no answer"
        async with self.db.write() as tx:
            await halt(tx, entry, f"the forge did not merge #{ref.number} ({answer})")
            await self._requeue(tx, entry_id, mq.HALTED)

    async def _may_send(
        self, entry_id: int, ref: delivery.PrRef, seen: Delivery
    ) -> str | None:
        """The merge style, after the last look at everything Argus knows itself, right
        before each merge call; the call is counted here. None: it is not to be sent."""
        async with self.db.write() as tx:
            entry = await _running(tx.conn, entry_id)
            if entry is None:
                return None
            setting = await _landing(tx, entry["project"])
            if setting is None or entry["project"] in await mq.halts(tx.conn):
                await self._requeue(tx, entry_id, "landing was stopped")
                return None
            if changed := _changed(entry, entry["landing_base"], setting):
                await self._requeue(tx, entry_id, changed)
                return None
            why, liftable = await refusal(
                tx.conn, entry["task_id"], ref.url, entry["head_sha"]
            )
            approver = forge_approver(setting, seen) if liftable else None
            if approver:
                why = None
            policy = readiness.forge_review_policy(
                await settings_svc.forge_agentic_review_required(
                    tx.conn, entry["project"]
                )
            )
            gate = readiness.pr_gate(
                seen, policy, {*setting.forge_checks, STATUS_CONTEXT}
            )
            if (
                not gate.ready
                or gate.head_sha != entry["head_sha"]
                or not seen.base
                or seen.base.ref != setting.base
            ):
                why = ", ".join(gate.reasons) or "the pull request changed"
            if why:
                reason = f"the queue may not merge it: {why}"
                cancelled = mq.Outcome(mq.Verdict.CANCELLED, reason=reason)
                await mq.finish(tx, entry_id, cancelled)
                return None
            await tx.conn.execute(
                "UPDATE merge_queue_entries SET landing_calls = landing_calls + 1"
                ", forge_approver = ? WHERE id = ?",
                (approver, entry_id),
            )
            return setting.merge_style

    async def _wait(self, entry_id: int) -> None:
        failed = self.forge.failed
        log.warning("merge-queue: entry %s: the merge could not be read back", entry_id)
        async with self.db.write() as tx:
            await tx.conn.execute(
                "UPDATE merge_queue_entries SET reason = ? WHERE id = ?",
                (
                    f"waiting for the forge to say whether it was merged: {failed}",
                    entry_id,
                ),
            )

    async def _landed(
        self, entry: aiosqlite.Row, ref: delivery.PrRef, sha: str | None, head: str
    ) -> None:
        commit = await self.forge.commit(entry["project"], ref, sha) if sha else None
        if sha is None or commit is None:
            return await self._wait(entry["id"])
        wrong = None
        if head != entry["head_sha"]:
            wrong = "with another head than the one tested"
        elif commit.first_parent != entry["base_sha"]:
            wrong = "on another base than the one tested"
        elif commit.tree_sha != entry["tree_sha"]:
            wrong = "with other content than the one tested"
        async with self.db.write() as tx:
            await tx.conn.execute(
                "UPDATE merge_queue_entries SET landed_sha = ? WHERE id = ?",
                (sha, entry["id"]),
            )
            reason = f"#{ref.number} was merged {wrong}" if wrong else None
            await mq.close_stored(tx, entry, reason)
            await mq._event(
                tx, entry, "landed", sha=sha, approver=entry["forge_approver"]
            )
            if reason:
                await halt(tx, entry, reason)

    async def _stopped(self, entry: aiosqlite.Row, reason: str) -> None:
        async with self.db.write() as tx:
            await mq.close_stored(tx, entry, reason)
            await halt(tx, entry, reason)
