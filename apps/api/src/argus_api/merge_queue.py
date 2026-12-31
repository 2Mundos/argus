"""The merge queue's entries and loop (docs/specs/merge-queue.spec.md).

One loop finds the open pull requests of every project whose `delivery.merge_queue` is
on, keeps one entry per project, PR and head, and hands them one at a time to a
`Verifier` (`merge_queue_verifier.py`). In shadow it writes nothing to the forge and
decides nothing; in land a `Lander` (`merge_queue_land.py`) concludes a verification.
`merge_queue_view.py` reads the entries and lets an operator act on them.
"""

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from typing import Literal, Protocol

import aiosqlite
from argus_core.delivery import PrState
from argus_core.settings import MergeQueueSetting

from argus_api.db import Database, Tx, ts
from argus_api.errors import ConflictError
from argus_api.events import record
from argus_api.ops import LoopStats
from argus_api.runtime.service import ReadyImage, ready_image
from argus_api.settings import service as settings_svc
from argus_api.tasks import delivery, review_policy

log = logging.getLogger(__name__)

ACTOR = "system:merge-queue"
MAX_INFRA_RETRIES = 1
MAX_INTERRUPTIONS = 3  # restarts in a row before an operator looks
LOG_TAIL_CAP = 4_000  # characters kept per check
NO_IMAGE = "waiting for the project's runtime image"
HALTED = "the merge queue is halted; an admin resumes it"

Entry = aiosqlite.Row
Cause = Literal["pull_request", "base_combination", "flaky_test", "verifier"]


class Verdict(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CONFLICT = "conflict"
    INFRA_ERROR = "infra_error"
    CANCELLED = "cancelled"


REJECTED = (Verdict.FAILED, Verdict.TIMED_OUT, Verdict.CONFLICT)


@dataclass(frozen=True)
class CheckResult:
    name: str
    exit_code: int | None  # None: the check passed its timeout or never finished
    duration_s: float
    log_tail: str = ""


@dataclass(frozen=True)
class Outcome:
    verdict: Verdict
    base_sha: str | None = None
    tree_sha: str | None = None
    checks: tuple[CheckResult, ...] = ()
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.verdict is Verdict.PASSED and not (self.base_sha and self.tree_sha):
            raise ValueError("a passed verdict names the base and tree it tested")


@dataclass(frozen=True)
class Job:
    entry_id: int
    project: str
    ref: delivery.PrRef
    head_sha: str
    setting: MergeQueueSetting
    image: ReadyImage


class Verifier(Protocol):
    async def verify(self, job: Job) -> Outcome:
        """Merge the head with the current base and run the checks on the result.

        Enforces each check's timeout, and removes what it started when cancelled.
        An exception is an `infra_error`."""
        ...

    async def has_image(self, image: ReadyImage) -> bool:
        """Whether the image is still there to run: a `ready` build is only a record,
        and a cleanup of the daemon can have removed what it names."""
        ...

    async def sweep(self) -> None:
        """Remove what a verification before a restart left behind."""
        ...


class Concluder(Protocol):
    async def conclude(self, job: Job, outcome: Outcome) -> None:
        """Store an entry's outcome; in land, also merge its PR if that was asked."""
        ...

    async def publish_pending(self, listed: dict[str, list[delivery.OpenPr]]) -> None:
        """Retry publication of verdicts for still eligible heads."""
        ...

    async def settle(self, entry_id: int) -> None:
        """Finish a landing whose merge call may have been sent before a restart."""
        ...


def _checks_json(outcome: Outcome) -> str:
    return json.dumps(
        [
            asdict(replace(c, log_tail=c.log_tail[-LOG_TAIL_CAP:]))
            for c in outcome.checks
        ]
    )


async def store_result(tx: Tx, entry_id: int, outcome: Outcome) -> None:
    """Keep what a passed entry tested while it is being merged."""
    await tx.conn.execute(
        "UPDATE merge_queue_entries SET base_sha = ?, tree_sha = ?, checks_json = ?"
        " WHERE id = ?",
        (outcome.base_sha, outcome.tree_sha, _checks_json(outcome), entry_id),
    )


async def close_stored(tx: Tx, entry: Entry, reason: str | None) -> None:
    """Close a passed entry whose result `store_result` kept."""
    await tx.conn.execute(
        "UPDATE merge_queue_entries SET state = 'done', verdict = 'passed',"
        " reason = ?, finished_at = ? WHERE id = ?",
        (reason, ts(tx.now), entry["id"]),
    )
    await _event(tx, entry, "finished", verdict=Verdict.PASSED.value, reason=reason)


async def _close(
    tx: Tx, entry: Entry, outcome: Outcome, *, interruptions: int | None = None
) -> None:
    await tx.conn.execute(
        "UPDATE merge_queue_entries SET state = 'done', verdict = ?, reason = ?,"
        " base_sha = ?, tree_sha = ?, checks_json = ?,"
        " interruptions = coalesce(?, interruptions),"
        " finished_at = ? WHERE id = ?",
        (
            outcome.verdict,
            outcome.reason,
            outcome.base_sha,
            outcome.tree_sha,
            _checks_json(outcome),
            interruptions,
            ts(tx.now),
            entry["id"],
        ),
    )
    await _event(
        tx, entry, "finished", verdict=outcome.verdict.value, reason=outcome.reason
    )


async def _requeue(
    tx: Tx, entry: Entry, reason: str, *, infra_retries: int, interruptions: int
) -> None:
    await tx.conn.execute(
        "UPDATE merge_queue_entries SET state = 'waiting', reason = ?,"
        " infra_retries = ?, interruptions = ?, started_at = NULL WHERE id = ?",
        (reason, infra_retries, interruptions, entry["id"]),
    )
    await _event(tx, entry, "requeued", reason=reason)


async def _event(
    tx: Tx, entry: Entry, what: str, *, actor: str = ACTOR, **data: str | None
) -> None:
    await record(
        tx,
        actor,
        "project",
        entry["project"],
        f"merge_queue.{what}",
        {
            "entry_id": entry["id"],
            "pr": entry["pr"],
            "head_sha": entry["head_sha"],
            **data,
        },
    )


async def _interrupted(tx: Tx, entry: Entry) -> None:
    """A running entry nobody runs (a restart, or its result could not be stored)
    starts again without using its infra_error retry."""
    count = entry["interruptions"] + 1
    if count > MAX_INTERRUPTIONS:
        reason = f"verification was interrupted {count} times in a row"
        await _close(
            tx, entry, Outcome(Verdict.INFRA_ERROR, reason=reason), interruptions=count
        )
    else:
        await _requeue(
            tx,
            entry,
            "verification was interrupted",
            infra_retries=entry["infra_retries"],
            interruptions=count,
        )


def checks_digest(setting: MergeQueueSetting) -> str:
    """Identifies what an entry was checked with, commands and timeouts included."""
    checks = json.dumps([c.model_dump() for c in setting.checks], sort_keys=True)
    return hashlib.sha256(checks.encode()).hexdigest()[:16]


async def cancel(tx: Tx, entry: Entry, actor: str) -> None:
    """Take an entry out of the queue until an operator retries it. The loop stops a
    running verification at its next poll."""
    if entry["state"] == "done":
        raise ConflictError("this entry is already finished")
    if entry["landing_base"]:
        raise ConflictError("this entry is being merged")
    await tx.conn.execute(
        "UPDATE merge_queue_entries SET state = 'done', verdict = 'cancelled',"
        " reason = 'cancelled by an operator', cancelled_by = ?, finished_at = ?"
        " WHERE id = ?",
        (actor, ts(tx.now), entry["id"]),
    )
    await _event(tx, entry, "finished", actor=actor, verdict=Verdict.CANCELLED.value)


async def retry(tx: Tx, entry: Entry, actor: str) -> int:
    """Verify the entry's head again as a new entry, at the end of the queue."""
    if entry["state"] != "done" or entry["retried_by"]:
        raise ConflictError("this entry is still in the queue or was already retried")
    if entry["verdict"] == Verdict.CANCELLED and not entry["cancelled_by"]:
        raise ConflictError(
            "the queue cancelled this entry; the pull request enters again by itself"
            " when it is eligible"
        )
    if entry["project"] not in await settings_svc.merge_queues(tx.conn):
        raise ConflictError("the merge queue of this project is off")
    async with tx.conn.execute(
        "SELECT 1 FROM merge_queue_entries WHERE project = ? AND pr = ? AND id > ?",
        (entry["project"], entry["pr"], entry["id"]),
    ) as cur:
        if await cur.fetchone():
            raise ConflictError("this pull request has a newer entry")
    await tx.conn.execute(
        "UPDATE merge_queue_entries SET retried_by = ? WHERE id = ?",
        (actor, entry["id"]),
    )
    async with tx.conn.execute(
        "INSERT INTO merge_queue_entries"
        " (project, pr, pr_number, head_sha, task_id, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?) RETURNING *",
        (
            entry["project"],
            entry["pr"],
            entry["pr_number"],
            entry["head_sha"],
            entry["task_id"],
            ts(tx.now),
        ),
    ) as cur:
        added = await cur.fetchone()
    assert added is not None
    await _event(tx, added, "entered", actor=actor)
    return added["id"]


async def set_cause(
    tx: Tx, entry: Entry, cause: Cause | None, note: str | None, actor: str
) -> None:
    """Record why an entry was rejected; None takes the cause back."""
    if entry["verdict"] not in REJECTED:
        raise ConflictError("only a failed, timed out or conflicting entry has a cause")
    await tx.conn.execute(
        "UPDATE merge_queue_entries SET cause = ?, cause_note = ? WHERE id = ?",
        (cause, note if cause else None, entry["id"]),
    )
    await _event(tx, entry, "cause_set", actor=actor, cause=cause)


async def finish(tx: Tx, entry_id: int, outcome: Outcome) -> None:
    """Store a verifier's result, unless the entry was cancelled meanwhile."""
    async with tx.conn.execute(
        "SELECT * FROM merge_queue_entries WHERE id = ? AND state = 'running'",
        (entry_id,),
    ) as cur:
        entry = await cur.fetchone()
    if entry is None:
        return
    if (
        outcome.verdict is Verdict.INFRA_ERROR
        and entry["infra_retries"] < MAX_INFRA_RETRIES
    ):
        await _requeue(
            tx,
            entry,
            outcome.reason or "infra_error",
            infra_retries=entry["infra_retries"] + 1,
            interruptions=0,
        )
    else:
        await _close(tx, entry, outcome)


async def landing_bases(
    conn: aiosqlite.Connection, repo: tuple[str, str, str]
) -> frozenset[str]:
    """The branches of `repo` only the queue may move (3.8), whichever project lands on
    it. It reads the stored value, not the model: one this version cannot read must
    still protect its base."""
    async with conn.execute(
        "SELECT scope, json_extract(value, '$.base') AS base FROM settings"
        " WHERE key = ? AND json_extract(value, '$.mode') = 'land'",
        (settings_svc.MERGE_QUEUE_KEY,),
    ) as cur:
        landing = {r["scope"]: str(r["base"]) for r in await cur.fetchall()}
    if not landing:
        return frozenset()
    repositories = await delivery.repositories(conn)
    return frozenset(b for p, b in landing.items() if repositories.get(p) == repo)


async def halts(conn: aiosqlite.Connection) -> set[str]:
    """The projects whose queue lands nothing until an admin resumes it."""
    async with conn.execute("SELECT project FROM merge_queue_halts") as cur:
        return {r["project"] for r in await cur.fetchall()}


async def _land_by_task(
    conn: aiosqlite.Connection, project: str, prs: dict[str, delivery.OpenPr]
) -> set[str]:
    """The PRs of live `pr_merged` tasks: in land they enter when their merge is asked
    for, not on sight (3.2)."""
    async with conn.execute(
        "SELECT id, project, json_extract(delivery_forge, '$.pr') AS pr FROM tasks"
        " WHERE project = ? AND deliverable = 'pr_merged' AND delivery_forge IS NOT NULL"
        " AND state NOT IN ('succeeded', 'failed', 'cancelled')",
        (project,),
    ) as cur:
        tasks = await cur.fetchall()
    later = set()
    for task in tasks:
        pr = prs.get(task["pr"])
        if pr and not await review_policy.human_gate(
            conn, task, pr.ref.url, pr.head_sha
        ):
            later.add(pr.ref.url)
    return later


async def reconcile(
    tx: Tx,
    listed: dict[str, list[delivery.OpenPr]],
    running_id: int | None,
    *,
    keep_running: bool = False,
) -> bool:
    """Bring the entries in line with the settings and the PRs just listed; True while
    `running_id` is still to be verified. A project whose list could not be read is not
    in `listed`, and its entries stay. `keep_running` is `_outlives_its_pr`."""
    projects = await settings_svc.merge_queues(tx.conn)
    # {project: {PR URL: PR}} of the PRs that may be in the queue (3.2).
    eligible = {
        project: {
            pr.ref.url: pr
            for pr in prs
            if pr.base_ref == projects[project].base and not pr.draft and not pr.fork
        }
        for project, prs in listed.items()
        if project in projects
    }
    async with tx.conn.execute(
        "SELECT * FROM merge_queue_entries WHERE state != 'done' ORDER BY id"
    ) as cur:
        entries = list(await cur.fetchall())
    for entry in entries:
        if entry["landing_base"]:
            continue  # its PR may be closed because the queue merged it
        reason = None
        if entry["project"] not in projects:
            reason = "the merge queue is off or its setting is invalid"
        elif (prs := eligible.get(entry["project"])) is not None:
            pr = prs.get(entry["pr"])
            if pr is None and keep_running and entry["id"] == running_id:
                pass
            elif pr is None:
                reason = "the pull request is closed or no longer eligible"
            elif pr.head_sha != entry["head_sha"]:
                reason = "the pull request has a new head"
        if reason:
            await _close(tx, entry, Outcome(Verdict.CANCELLED, reason=reason))
        elif entry["state"] == "running" and entry["id"] != running_id:
            await _interrupted(tx, entry)
    # Requests end with `land`; the entries go on as in shadow.
    landing = [p for p, s in projects.items() if s.mode == "land"]
    await tx.conn.execute(
        "UPDATE merge_queue_entries SET task_id = NULL WHERE state != 'done'"
        " AND task_id IS NOT NULL AND landing_base IS NULL"
        " AND project NOT IN (SELECT value FROM json_each(?))",
        (json.dumps(landing),),
    )
    for project, prs in eligible.items():
        later = (
            await _land_by_task(tx.conn, project, prs) if project in landing else set()
        )
        for pr in sorted(prs.values(), key=lambda p: p.ref.number):
            if pr.ref.url in later:
                continue
            if project in landing:
                # Preserve the shadow run as evidence. A finished observation
                # cannot supply a status under a different base or check list.
                await tx.conn.execute(
                    "UPDATE merge_queue_entries SET retried_by = ?"
                    " WHERE project = ? AND pr = ? AND head_sha = ?"
                    " AND retried_by IS NULL AND task_id IS NULL"
                    " AND verdict IN ('passed','failed','timed_out','conflict')"
                    " AND (status_state IS NULL OR verified_base IS NOT ? OR checks_digest IS NOT ?)",
                    (
                        ACTOR,
                        project,
                        pr.ref.url,
                        pr.head_sha,
                        projects[project].base,
                        checks_digest(projects[project]),
                    ),
                )
            async with tx.conn.execute(
                "INSERT INTO merge_queue_entries"
                " (project, pr, pr_number, head_sha, created_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING RETURNING *",
                (project, pr.ref.url, pr.ref.number, pr.head_sha, ts(tx.now)),
            ) as cur:
                added = await cur.fetchone()
            if added is not None:
                await _event(tx, added, "entered")
    async with tx.conn.execute(
        "SELECT 1 FROM merge_queue_entries WHERE id = ? AND state = 'running'",
        (running_id,),
    ) as cur:
        return await cur.fetchone() is not None


async def take_next(tx: Tx, images: Mapping[str, ReadyImage]) -> Job | None:
    """Mark the oldest waiting entry running, unless one already is. An entry whose
    project has no runtime image in `images` keeps waiting and does not hold up
    others."""
    projects = await settings_svc.merge_queues(tx.conn)
    repositories = await delivery.repositories(tx.conn)
    halted = await halts(tx.conn)
    async with tx.conn.execute(
        "SELECT * FROM merge_queue_entries WHERE state != 'done'"
        " ORDER BY state = 'running' DESC, id"
    ) as cur:
        entries = list(await cur.fetchall())
    if entries and entries[0]["state"] == "running":
        return None
    for entry in entries:
        setting = projects.get(entry["project"])
        repo = repositories.get(entry["project"])
        ref = delivery.url_ref(entry["pr"], repo) if repo else None
        if setting is None or ref is None:
            continue  # the next reconcile closes it
        image = images.get(entry["project"])
        hold = None
        if entry["task_id"] and entry["project"] in halted:
            hold = HALTED
        elif image is None:
            hold = NO_IMAGE
        if hold or image is None:
            if entry["reason"] != hold:
                await tx.conn.execute(
                    "UPDATE merge_queue_entries SET reason = ? WHERE id = ?",
                    (hold, entry["id"]),
                )
            continue
        await tx.conn.execute(
            "UPDATE merge_queue_entries SET state = 'running', started_at = ?,"
            " reason = NULL, checks_digest = ?, verified_base = ?, status_state = NULL WHERE id = ?",
            (ts(tx.now), checks_digest(setting), setting.base, entry["id"]),
        )
        await _event(tx, entry, "started")
        return Job(
            entry["id"], entry["project"], ref, entry["head_sha"], setting, image
        )
    return None


class MergeQueue:
    def __init__(
        self,
        db: Database,
        checker: delivery.PrChecker,
        verifier: Verifier | None = None,
        disk_admits: Callable[[], bool] = lambda: True,
        lander: Concluder | None = None,
    ) -> None:
        self.db = db
        self.checker = checker
        self.verifier = verifier
        self.disk_admits = disk_admits
        self.lander = lander
        self._running: tuple[int, asyncio.Task[None]] | None = None

    def _active(self) -> tuple[int, asyncio.Task[None]] | None:
        if self._running and self._running[1].done():
            self._running = None
        return self._running

    async def poll(self) -> None:
        """One forge list per project that is on, then the entries follow it."""
        listed = {}
        async with self.db.read() as conn:
            projects = await settings_svc.merge_queues(conn)
            repositories = await delivery.repositories(conn)
        for project in projects:
            # Without a repository no PR is eligible, so its entries are cancelled.
            prs: list[delivery.OpenPr] | None = []
            if repo := repositories.get(project):
                async with self.db.read() as conn:  # not held across projects
                    prs = await self.checker.list_open(conn, repo)
            if prs is not None:
                listed[project] = prs
        active = self._active()
        running_id = active[0] if active else None
        keep = running_id is not None and await self._outlives_its_pr(
            running_id, listed
        )
        async with self.db.write() as tx:
            wanted = await reconcile(tx, listed, running_id, keep_running=keep)
        if active and not wanted:
            await self.stop()
        elif active is None:
            await self._settle_landing()
        if self.lander and any(s.mode == "land" for s in projects.values()):
            await self.lander.publish_pending(listed)

    async def _settle_landing(self) -> None:
        """Take up a landing that a restart, or a forge that did not answer, left open.
        It holds the queue until the forge says what happened."""
        async with (
            self.db.read() as conn,
            conn.execute(
                "SELECT id FROM merge_queue_entries WHERE state = 'running'"
                " AND landing_base IS NOT NULL"
            ) as cur,
        ):
            row = await cur.fetchone()
        if row and self.lander:
            task = asyncio.create_task(self._settle(self.lander, row["id"]))
            self._running = (row["id"], task)

    async def _settle(self, lander: Concluder, entry_id: int) -> None:
        try:
            await lander.settle(entry_id)
        except Exception:
            log.exception("merge-queue: could not settle entry %s", entry_id)

    async def _outlives_its_pr(
        self, entry_id: int, listed: dict[str, list[delivery.OpenPr]]
    ) -> bool:
        """Whether the running entry goes on although its PR is no longer open: in
        shadow, when that head was merged after the entry started, so its verdict still
        says what the queue would have done. An unread PR does not end it either."""
        async with self.db.read() as conn:
            async with conn.execute(
                "SELECT * FROM merge_queue_entries WHERE id = ?", (entry_id,)
            ) as cur:
                entry = await cur.fetchone()
            if entry is None or entry["project"] not in listed:
                return False  # nothing to decide: reconcile leaves it
            if any(pr.ref.url == entry["pr"] for pr in listed[entry["project"]]):
                return False  # still open: its facts decide
            setting = (await settings_svc.merge_queues(conn)).get(entry["project"])
            repo = (await delivery.repositories(conn)).get(entry["project"])
            ref = delivery.url_ref(entry["pr"], repo) if repo else None
            if setting is None or setting.mode != "shadow" or ref is None:
                return False
            snap = await self.checker.snapshot(conn, ref, fresh=True)
        if snap.pr_state is PrState.UNKNOWN:
            return True
        return (
            snap.pr_state is PrState.MERGED
            and snap.head_sha == entry["head_sha"]
            and snap.base_ref == setting.base
            and snap.merged_at is not None
            # Merged before it started, its base already has the change.
            and ts(snap.merged_at) >= entry["started_at"]
        )

    async def start_next(self) -> None:
        if self.verifier is None or self._active() or not self.disk_admits():
            return
        images = await self._images(self.verifier)
        async with self.db.write() as tx:
            job = await take_next(tx, images)
        if job:
            task = asyncio.create_task(self._verify(self.verifier, job))
            self._running = (job.entry_id, task)

    async def _images(self, verifier: Verifier) -> dict[str, ReadyImage]:
        """The runtime image of each project with a waiting entry, if it can be run."""
        found = {}
        async with self.db.read() as conn:
            async with conn.execute(
                "SELECT DISTINCT project FROM merge_queue_entries"
                " WHERE state = 'waiting'"
            ) as cur:
                projects = [r["project"] for r in await cur.fetchall()]
            for project in projects:
                if image := await ready_image(conn, project):
                    found[project] = image
        return {p: i for p, i in found.items() if await verifier.has_image(i)}

    async def _verify(self, verifier: Verifier, job: Job) -> None:
        try:
            outcome = await verifier.verify(job)
        except Exception as exc:
            log.exception("merge-queue: verifier failed on entry %s", job.entry_id)
            outcome = Outcome(
                Verdict.INFRA_ERROR, reason=f"the verifier failed: {type(exc).__name__}"
            )
        try:
            if self.lander:  # it reads the mode of now, not of the start
                await self.lander.conclude(job, outcome)
            else:
                async with self.db.write() as tx:
                    await finish(tx, job.entry_id, outcome)
        except Exception:
            # Still `running` with nobody on it: the next poll treats it as interrupted.
            log.exception("merge-queue: entry %s result not stored", job.entry_id)

    async def _sweep(self) -> None:
        """Clean up after a restart; Docker is asked only when an entry was running."""
        async with (
            self.db.read() as conn,
            conn.execute(
                "SELECT 1 FROM merge_queue_entries WHERE state = 'running'"
            ) as cur,
        ):
            interrupted = await cur.fetchone()
        if interrupted and self.verifier:
            await self.verifier.sweep()

    async def stop(self) -> None:
        """Cancel the verification in flight and wait until it has cleaned up."""
        if active := self._active():
            active[1].cancel()
            await asyncio.wait({active[1]})
            self._running = None

    async def run(self, interval_s: float, stats: LoopStats | None = None) -> None:
        next_poll = time.monotonic() + interval_s
        try:
            await self._sweep()
        except Exception:
            # The next verification sweeps again before it starts.
            log.exception("merge-queue: could not clean up after a restart")
        try:
            while True:
                left = max(0.0, next_poll - time.monotonic())
                if active := self._active():
                    # A finished verification lets the next one start before the poll.
                    await asyncio.wait({active[1]}, timeout=left)
                else:
                    await asyncio.sleep(left)
                started = time.monotonic()
                try:
                    if started >= next_poll:
                        next_poll = started + interval_s
                        await self.poll()
                    await self.start_next()
                    if stats:
                        stats.record(time.monotonic() - started)
                except Exception:
                    log.exception("merge-queue pass failed; trying again next interval")
                    if stats:
                        stats.record(time.monotonic() - started, ok=False)
        finally:
            await self.stop()
