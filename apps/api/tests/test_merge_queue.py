"""The merge queue's entries and loop with a fake verifier and forge list
(docs/specs/merge-queue.spec.md 3.2, 3.5, 3.6)."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from api_support import insert_project
from argus_api import main as _main  # noqa: F401  (loads the packages in order)
from argus_api import merge_queue as mq
from argus_api import merge_queue_view as view
from argus_api import ops
from argus_api.db import Database
from argus_api.errors import ConflictError
from argus_api.settings import service as settings_svc
from argus_api.tasks.delivery import ForgeSnapshot, OpenPr, PrRef
from argus_core.delivery import PrState
from argus_core.runtime import RuntimeSpec, recipe_digest, resolve

REPO = ("github.com", "o", "r")
A, B, C = "a" * 40, "b" * 40, "c" * 40
PASSED = mq.Outcome(mq.Verdict.PASSED, base_sha=B, tree_sha=C)
FAILED = mq.Outcome(mq.Verdict.FAILED, base_sha=B, tree_sha=C)
INFRA = mq.Outcome(mq.Verdict.INFRA_ERROR, reason="lost container")
SHADOW: dict[str, Any] = {
    "mode": "shadow",
    "base": "main",
    "forge_checks": ["python"],
    "checks": [{"name": "python", "command": "make test", "timeout_s": 60}],
    "resources": {"cpus": 1, "memory_mb": 1024, "disk_mb": 1024},
}


def pr(number: int, head: str = A, **kw: Any) -> OpenPr:
    facts = {"base_ref": "main", "draft": False, "fork": False, **kw}
    return OpenPr(ref=PrRef(*REPO, number), head_sha=head, **facts)


class Forge:
    """The open PRs of REPO; None is a list that could not be read."""

    def __init__(self, *prs: OpenPr) -> None:
        self.prs: list[OpenPr] | None = list(prs)
        # PR 1, once it is no longer listed.
        self.closed = ForgeSnapshot(PrState.CLOSED, None, head_sha=A, base_ref="main")

    async def list_open(self, _conn, repo) -> list[OpenPr] | None:
        assert repo == REPO
        return self.prs

    async def snapshot(self, _conn, ref: PrRef, *, fresh: bool) -> ForgeSnapshot:
        assert fresh and ref == PrRef(*REPO, 1)
        return self.closed


class Verifier:
    """Each verification waits for the test to give its outcome."""

    def __init__(self) -> None:
        self.jobs: asyncio.Queue[tuple[mq.Job, asyncio.Future[mq.Outcome]]] = (
            asyncio.Queue()
        )
        self.cleaned: list[int] = []
        self.sweeps = 0
        self.image_gone = False

    async def has_image(self, _image: object) -> bool:
        return not self.image_gone

    async def sweep(self) -> None:
        self.sweeps += 1

    async def verify(self, job: mq.Job) -> mq.Outcome:
        result = asyncio.get_running_loop().create_future()
        self.jobs.put_nowait((job, result))
        try:
            return await result
        finally:
            self.cleaned.append(job.entry_id)


async def configure(db: Database, value: dict[str, Any], *, image: bool = True) -> None:
    async with db.write() as tx:
        if image:
            await tx.conn.execute(
                "INSERT OR IGNORE INTO runtime_builds (project, build_key, host_id,"
                " run_as, recipe_digest, state, recipe, base_ref, base_id, platform,"
                " image_ref, image_id, created_at, updated_at, finished_at)"
                " VALUES ('demo', 'k', 'host', '1000:1000', ?, 'ready', '{}', 'b',"
                " 'b', 'linux/amd64', 'i', 'sha256:1', 'now', 'now', 'now')",
                (recipe_digest(resolve("demo", RuntimeSpec())),),
            )
        await tx.conn.execute(
            "UPDATE projects SET repository_url = 'https://github.com/o/r'"
            " WHERE slug = 'demo'"
        )
        await settings_svc.put_setting(
            tx, Path(), "demo", settings_svc.MERGE_QUEUE_KEY, value, "admin:test"
        )


async def entries(db: Database) -> list[tuple[int, str, str, str | None]]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT pr_number, head_sha, state, verdict FROM merge_queue_entries"
            " ORDER BY id"
        ) as cur,
    ):
        return [tuple(r) for r in await cur.fetchall()]


def queue(db: Database, forge: Forge, verifier: Verifier | None = None, **kw: Any):
    return mq.MergeQueue(db, forge, verifier, **kw)  # ty: ignore[invalid-argument-type]


async def give(
    q: mq.MergeQueue, verifier: Verifier, outcome: mq.Outcome | Exception
) -> mq.Job:
    """Start the next entry, answer it and wait until the answer is stored."""
    await q.start_next()
    job, result = await verifier.jobs.get()
    assert q._running
    if isinstance(outcome, Exception):
        result.set_exception(outcome)
    else:
        result.set_result(outcome)
    await q._running[1]
    return job


async def test_only_eligible_prs_enter_once_and_oldest_first(db: Database) -> None:
    await configure(db, SHADOW)
    forge = Forge(
        pr(9),
        pr(3),
        pr(4, draft=True),
        pr(5, fork=True),
        pr(6, base_ref="release"),
    )
    q = queue(db, forge)
    await q.poll()
    await q.poll()
    # Without a verifier nothing starts and nothing gets a verdict.
    await q.start_next()
    assert await entries(db) == [
        (3, A, "waiting", None),
        (9, A, "waiting", None),
    ]


async def test_an_unread_list_changes_nothing_and_a_read_one_cancels(
    db: Database,
) -> None:
    await configure(db, SHADOW)
    forge = Forge(pr(1), pr(2))
    q = queue(db, forge)
    await q.poll()
    forge.prs = None
    await q.poll()
    assert [e[2] for e in await entries(db)] == ["waiting", "waiting"]
    forge.prs = [pr(2, head=B)]
    await q.poll()
    assert await entries(db) == [
        (1, A, "done", "cancelled"),
        (2, A, "done", "cancelled"),
        (2, B, "waiting", None),
    ]
    # A head that was cancelled may come back.
    forge.prs = [pr(1), pr(2, head=B)]
    await q.poll()
    assert (await entries(db))[-1] == (1, A, "waiting", None)


async def test_one_runs_at_a_time_in_order_and_a_verdict_is_final(
    db: Database,
) -> None:
    await configure(db, SHADOW)
    verifier = Verifier()
    q = queue(db, Forge(pr(1), pr(2)), verifier)
    await q.poll()
    await q.start_next()
    await q.start_next()
    job, result = await verifier.jobs.get()
    assert (job.ref.number, job.head_sha, job.setting.base) == (1, A, "main")
    assert verifier.jobs.empty()
    result.set_result(PASSED)
    assert q._running
    await q._running[1]
    assert (await give(q, verifier, mq.Outcome(mq.Verdict.FAILED))).ref.number == 2
    await q.poll()  # both PRs are still open at the same heads
    await q.start_next()
    assert verifier.jobs.empty()
    assert [e[3] for e in await entries(db)] == ["passed", "failed"]


@pytest.mark.parametrize("outcome", [INFRA, RuntimeError("docker")])
async def test_infra_error_is_retried_once_in_place(
    db: Database, outcome: mq.Outcome | Exception
) -> None:
    await configure(db, SHADOW)
    verifier = Verifier()
    q = queue(db, Forge(pr(1), pr(2)), verifier)
    await q.poll()
    # The retry keeps the entry ahead of PR 2.
    for _ in range(2):
        assert (await give(q, verifier, outcome)).ref.number == 1
    assert await entries(db) == [
        (1, A, "done", "infra_error"),
        (2, A, "waiting", None),
    ]


async def test_restarts_do_not_use_the_retry_and_stop_after_three_in_a_row(
    db: Database,
) -> None:
    await configure(db, SHADOW)
    forge = Forge(pr(1))
    verifier = Verifier()

    async def crash() -> None:
        q = queue(db, forge, verifier)
        await q.poll()
        await q.start_next()
        await verifier.jobs.get()
        await q.stop()
        assert [e[2] for e in await entries(db)] == ["running"]

    for _ in range(3):
        await crash()
    # An answer, even an infra_error, ends the row of restarts and is still retried.
    q = queue(db, forge, verifier)
    await q.poll()
    await give(q, verifier, INFRA)
    assert [e[2] for e in await entries(db)] == ["waiting"]
    for _ in range(4):
        await crash()
    await queue(db, forge, verifier).poll()
    assert await entries(db) == [(1, A, "done", "infra_error")]


@pytest.mark.parametrize("change", ["new_head", "off"])
async def test_a_running_entry_that_is_no_longer_wanted_is_stopped(
    db: Database, change: str
) -> None:
    await configure(db, SHADOW)
    forge = Forge(pr(1))
    verifier = Verifier()
    q = queue(db, forge, verifier)
    await q.poll()
    await q.start_next()
    job, _ = await verifier.jobs.get()
    if change == "off":
        await configure(db, {**SHADOW, "mode": "off"})
    else:
        forge.prs = [pr(1, head=B)]
    await q.poll()
    assert verifier.cleaned == [job.entry_id]
    assert (await entries(db))[0] == (1, A, "done", "cancelled")
    # A result that raced the cancellation does not overwrite it.
    async with db.write() as tx:
        await mq.finish(tx, job.entry_id, PASSED)
    assert (await entries(db))[0][3] == "cancelled"


LATER, EARLIER = datetime(2100, 1, 1, tzinfo=UTC), datetime(2000, 1, 1, tzinfo=UTC)
MERGED = ForgeSnapshot(PrState.MERGED, LATER, head_sha=A, base_ref="main")


@pytest.mark.parametrize(
    ("closed", "kept"),
    [
        (MERGED, True),
        (ForgeSnapshot(PrState.UNKNOWN, None), True),
        (replace(MERGED, merged_at=EARLIER), False),
        (replace(MERGED, head_sha=B), False),
        (replace(MERGED, base_ref="release"), False),
        (replace(MERGED, pr_state=PrState.CLOSED, merged_at=None), False),
    ],
)
async def test_a_pr_merged_while_it_runs_still_gets_its_verdict(
    db: Database, closed: ForgeSnapshot, kept: bool
) -> None:
    await configure(db, SHADOW)
    forge = Forge(pr(1), pr(2))
    verifier = Verifier()
    q = queue(db, forge, verifier)
    await q.poll()
    await q.start_next()
    _, result = await verifier.jobs.get()
    # Both are gone from the list; PR 2 only waited, so it is cancelled.
    forge.prs, forge.closed = [], closed
    await q.poll()
    assert (await entries(db))[1] == (2, A, "done", "cancelled")
    if not kept:
        assert (await entries(db))[0] == (1, A, "done", "cancelled")
        return
    assert q._running
    result.set_result(PASSED)
    await q._running[1]
    await q.poll()
    assert await entries(db) == [
        (1, A, "done", "passed"),
        (2, A, "done", "cancelled"),
    ]


@pytest.mark.parametrize("lost", ["repository", "setting"])
async def test_a_project_that_lost_its_repository_or_setting_is_closed_alone(
    db: Database, lost: str
) -> None:
    await configure(db, SHADOW)
    await insert_project(db, "other")
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE projects SET repository_url = 'https://github.com/o/r'"
            " WHERE slug = 'other'"
        )
        await settings_svc.put_setting(
            tx, Path(), "other", settings_svc.MERGE_QUEUE_KEY, SHADOW, "admin:test"
        )
    q = queue(db, Forge(pr(1)))
    await q.poll()
    assert [e[2] for e in await entries(db)] == ["waiting", "waiting"]
    async with db.write() as tx:
        if lost == "repository":
            await tx.conn.execute(
                "UPDATE projects SET repository_url = NULL WHERE slug = 'demo'"
            )
        else:  # written by a version that knows more modes
            await tx.conn.execute(
                "UPDATE settings SET value = json_set(value, '$.mode', 'land')"
                " WHERE scope = 'demo' AND key = 'delivery.merge_queue'"
            )
    await q.poll()
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT project, state FROM merge_queue_entries ORDER BY project"
        ) as cur,
    ):
        assert [tuple(r) for r in await cur.fetchall()] == [
            ("demo", "done"),
            ("other", "waiting"),
        ]


async def test_nothing_starts_while_the_disk_guard_refuses(db: Database) -> None:
    await configure(db, SHADOW)
    q = queue(db, Forge(pr(1)), Verifier(), disk_admits=lambda: False)
    await q.poll()
    await q.start_next()
    assert await entries(db) == [(1, A, "waiting", None)]


@pytest.mark.parametrize("built", [False, True])
async def test_an_entry_waits_for_the_projects_runtime_image(
    db: Database, built: bool
) -> None:
    """Never built, or recorded as ready but removed from the daemon since."""
    await configure(db, SHADOW, image=built)
    verifier = Verifier()
    verifier.image_gone = built
    q = queue(db, Forge(pr(1)), verifier)
    await q.poll()
    await q.start_next()
    assert await entries(db) == [(1, A, "waiting", None)]
    async with (
        db.read() as conn,
        conn.execute("SELECT reason FROM merge_queue_entries") as cur,
    ):
        assert tuple(await cur.fetchone() or ()) == (mq.NO_IMAGE,)
    await configure(db, SHADOW)
    verifier.image_gone = False
    await q.start_next()
    job, _ = await verifier.jobs.get()
    async with (
        db.read() as conn,
        conn.execute("SELECT reason, infra_retries FROM merge_queue_entries") as cur,
    ):
        assert tuple(await cur.fetchone() or ()) == (None, 0)  # no longer waiting
    await q.stop()
    assert (job.image.image_id, job.image.run_as) == ("sha256:1", "1000:1000")


async def act(db: Database, entry_id: int, do: Any, *args: Any) -> Any:
    async with db.write() as tx:
        return await do(tx, await view._row(tx.conn, "demo", entry_id), *args)


async def page(
    db: Database, limit: int = 25, cursor: str | None = None
) -> view.MergeQueuePage:
    async with db.read() as conn:
        return await view.queue_page(conn, "demo", limit, cursor)


async def proof(db: Database) -> view.MergeQueueEvidence:
    found = (await page(db)).evidence
    assert found is not None
    return found


async def test_an_operators_cancel_holds_until_a_retry(db: Database) -> None:
    await configure(db, SHADOW)
    verifier = Verifier()
    q = queue(db, Forge(pr(1), pr(2)), verifier)
    await q.poll()
    await q.start_next()
    await verifier.jobs.get()
    for entry_id in (1, 2):  # running, waiting
        await act(db, entry_id, mq.cancel, "admin:op")
    await q.poll()
    assert verifier.cleaned == [1]  # the running one was stopped
    await q.poll()
    assert await entries(db) == [(n, A, "done", "cancelled") for n in (1, 2)]
    assert await act(db, 1, mq.retry, "admin:op") == 3
    await q.poll()
    assert (await entries(db))[2:] == [(1, A, "waiting", None)]
    with pytest.raises(ConflictError):  # already retried
        await act(db, 1, mq.retry, "admin:op")
    with pytest.raises(ConflictError):  # already finished
        await act(db, 2, mq.cancel, "admin:op")


async def test_a_retry_keeps_the_old_verdict_and_needs_the_newest_entry(
    db: Database,
) -> None:
    await configure(db, SHADOW)
    forge, verifier = Forge(pr(1)), Verifier()
    q = queue(db, forge, verifier)
    await q.poll()
    await give(q, verifier, FAILED)
    await act(db, 1, mq.set_cause, "flaky_test", "slept", "a")
    await act(db, 1, mq.retry, "a")
    await give(q, verifier, PASSED)
    with pytest.raises(ConflictError):  # a passed entry has no cause
        await act(db, 2, mq.set_cause, "verifier", None, "a")
    seen = await page(db)
    assert [(e.id, e.verdict, e.cause, e.retried, e.can_retry) for e in seen.items] == [
        (2, "passed", None, False, True),
        (1, "failed", "flaky_test", True, False),
    ]
    forge.prs = [pr(1, B)]
    await q.poll()
    assert not (await page(db)).items[0].can_retry
    with pytest.raises(ConflictError):  # head B is in the queue now
        await act(db, 2, mq.retry, "a")
    forge.prs = []
    await q.poll()
    with pytest.raises(ConflictError):  # closed: the queue cancelled it, not a person
        await act(db, 3, mq.retry, "a")


async def test_evidence_counts_the_current_checks_and_every_cause(
    db: Database,
) -> None:
    await configure(db, SHADOW)
    verifier, forge = Verifier(), Forge(pr(1), pr(2))
    q = queue(db, forge, verifier)
    await q.poll()
    await give(q, verifier, FAILED)
    await give(q, verifier, PASSED)
    seen = await proof(db)
    assert (seen.verified, seen.rejected, seen.without_cause) == (2, 1, 1)
    await act(db, 1, mq.set_cause, "verifier", None, "a")
    seen = await proof(db)
    assert (seen.without_cause, seen.caused_by_verifier) == (0, 1)
    await act(db, 1, mq.set_cause, None, None, "a")
    assert (await proof(db)).without_cause == 1

    # Other checks: the count starts again, the infra_error share does not.
    checks = [{"name": "python", "command": "make all", "timeout_s": 60}]
    await configure(db, {**SHADOW, "checks": checks})
    forge.prs = [pr(n) for n in range(1, 23)]
    await q.poll()
    for _ in range(19):
        await give(q, verifier, PASSED)
    seen = await proof(db)
    assert (seen.verified, seen.met) == (19, False)
    await give(q, verifier, PASSED)
    seen = await proof(db)
    assert (seen.verified, seen.infra_window, seen.met) == (20, 22, True)
    async with db.write() as tx:  # 2 of 22 is over 5%
        await tx.conn.execute(
            "UPDATE merge_queue_entries SET verdict = 'infra_error' WHERE id < 3"
        )
    seen = await proof(db)
    assert (seen.infra_errors, seen.met) == (2, False)

    first = await page(db, 20)
    rest = await page(db, 20, first.next_cursor)
    assert [e.id for e in (*first.items, *rest.items)] == list(range(22, 0, -1))
    assert (first.total, rest.has_more) == (22, False)


def test_passed_needs_the_tree_it_tested() -> None:
    with pytest.raises(ValueError, match="tree"):
        mq.Outcome(mq.Verdict.PASSED, base_sha=B)


async def test_the_loop_survives_a_failed_poll_and_cleans_up_on_shutdown(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await configure(db, SHADOW)
    verifier = Verifier()
    q = queue(db, Forge(pr(1)), verifier)
    stats = ops.LoopStats("merge_queue", 0)
    poll, calls = q.poll, []

    async def flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("forge")
        await poll()

    monkeypatch.setattr(q, "poll", flaky)
    loop = asyncio.create_task(q.run(0, stats))
    job, _ = await verifier.jobs.get()
    assert stats.errors_total == 1
    assert verifier.sweeps == 0  # nothing was running before
    loop.cancel()
    await asyncio.wait({loop})
    assert verifier.cleaned == [job.entry_id]
    again = Verifier()
    loop = asyncio.create_task(queue(db, Forge(pr(1)), again).run(0))
    await again.jobs.get()
    assert again.sweeps == 1  # the shutdown left the entry running
    loop.cancel()
    await asyncio.wait({loop})
