"""Automatic account failover on quota exhaustion (account selection 3.6)."""

import asyncio
import json
import logging
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path

import pytest
from api_support import FakeClock, insert_agent
from argus_api.accounts import routes as account_routes
from argus_api.accounts import service as accounts
from argus_api.accounts import usage
from argus_api.accounts.service import NoAccountError
from argus_api.accounts.service._store import note_attempt_account
from argus_api.db import Database
from argus_api.errors import ConflictError, LeaseConflictError
from argus_api.main import app
from argus_api.modeltrace import service as modeltrace
from argus_api.reaper import reap
from argus_api.secrets import MemorySecretStore
from argus_api.tasks import quota_resume
from argus_api.tasks import service as tasks
from argus_api.tasks.quota_resume import QuotaResumeTaken
from argus_core.accounts import AccountCreate, ExhaustedReport, NativeSessionReport
from argus_core.model_trace import ExecutionReport
from argus_core.tasks import TaskCreate, TaskResult
from argus_core.tasks import TaskState as S
from fastapi.testclient import TestClient

A, B = "agent-a", "agent-b"
QUOTA = "Rate limit [five_hour] (resets 2026-01-01T05:00:00Z)"
GENERIC = "The agent run failed. Check the logs for details."


@pytest.fixture
def store() -> MemorySecretStore:
    return MemorySecretStore()


@pytest.fixture(autouse=True)
async def agents(db: Database) -> None:
    await insert_agent(db, A)
    await insert_agent(db, B)


async def add(db: Database, store: MemorySecretStore, name: str, **kw) -> str:
    await store.put(name, {"api_key": f"key-{name}"})
    async with db.write() as tx:
        account = await accounts.create_account(
            tx,
            name,
            AccountCreate(
                name=name,
                provider=kw.pop("provider", "anthropic"),
                secret_ref=f"sops:{name}",
                **kw,
            ),
            f"sops:{name}",
            "admin:test",
            store,
        )
    return account.id


async def lease(db: Database, store, agent=A, *, task=None):
    """Lease for `agent`. Pass `task` to reuse one claim; otherwise create one."""
    if task is None:
        task = await new_task(db, agent)
    async with db.write() as tx:
        return await accounts.lease(
            tx,
            agent,
            ["anthropic", "openai", "cursor"],
            store,
            task_id=task.id,
            attempt=task.attempt,
        )


async def new_task(db: Database, agent=A, **kw):
    """Create a task and claim it as `agent`."""
    async with db.write() as tx:
        await tasks.create_task(
            tx, TaskCreate(project="demo", title="t", **kw), "admin:test"
        )
        task = await tasks.claim(tx, agent, [])
    assert task is not None
    return task


async def fail(
    db: Database, store, task, error=QUOTA, agent=A, reason="provider_failure"
):
    async with db.write() as tx:
        return await accounts.fail_task(
            tx, agent, task.id, task.attempt, error, reason, store, timedelta(hours=1)
        )


async def get(db: Database, task_id: str):
    async with db.read() as conn:
        return await tasks.get_task(conn, task_id)


async def events(db: Database, kind: str) -> list[dict]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT subject_id, actor, data FROM events WHERE kind = ? ORDER BY id",
            (kind,),
        ) as cur,
    ):
        return [
            {"subject": r[0], "actor": r[1], **json.loads(r[2])}
            for r in await cur.fetchall()
        ]


# -- quota resume (quota-resume spec) ---------------------------------------------------

SESSION = NativeSessionReport(
    session_id="5b1c0f3e-aaaa-bbbb-cccc-0123456789ab", engine="anthropic"
)


async def offered(db: Database, task_id: str, attempt: int):
    async with db.read() as conn:
        return await quota_resume.offered(conn, task_id, attempt)


async def take(db: Database, agent: str, task, outcome="resumed", reason=None) -> bool:
    async with db.write() as tx:
        return await quota_resume.take(
            tx,
            agent,
            task.id,
            QuotaResumeTaken(attempt=task.attempt, outcome=outcome, reason=reason),
        )


async def test_quota_pause_keeps_the_native_session_and_the_counters_match(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    await lease(db, store)
    task = await new_task(db)
    async with db.write() as tx:
        after = await accounts.fail_task(
            tx, A, task.id, task.attempt, QUOTA, "provider_failure", store,
            timedelta(hours=1), native_session=SESSION,
        )  # fmt: skip
    # Same state, attempt and failures as without a session reference.
    assert (after.state, after.attempt, after.failures) == (S.READY, 1, 0)

    async with db.write() as tx:
        again = await tasks.claim(tx, B, [])  # another agent: offered with its node
    assert again is not None and (again.attempt, again.failures) == (2, 0)
    offer = await offered(db, task.id, again.attempt)
    assert offer is not None
    assert (offer.session_id, offer.engine, offer.node, offer.from_attempt) == (
        SESSION.session_id, "anthropic", A, 1,
    )  # fmt: skip
    assert offer.cause == "quota"
    assert (
        await offered(db, task.id, task.attempt) is None
    )  # attempt 1 has no earlier one


async def test_a_confirmed_session_exit_keeps_a_session(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a")
    await lease(db, store)
    task = await new_task(db)
    async with db.write() as tx:
        await accounts.fail_task(
            tx, A, task.id, task.attempt, GENERIC, "provider_failure", store,
            timedelta(hours=1), native_session=SESSION,
        )  # fmt: skip
        await tx.conn.execute("UPDATE tasks SET retry_at = NULL")  # skip the backoff
        again = await tasks.claim(tx, A, [])
    assert again is not None
    assert await offered(db, task.id, again.attempt) is None  # a failure, not a pause
    async with db.write() as tx:
        await accounts.fail_task(
            tx, A, task.id, again.attempt, "gone", "session_lost", store,
            timedelta(hours=1), native_session=SESSION,
        )  # fmt: skip
        await tx.conn.execute("UPDATE tasks SET retry_at = NULL")
        third = await tasks.claim(tx, A, [])
    assert third is not None
    resume = await offered(db, task.id, third.attempt)
    assert resume is not None
    assert (resume.session_id, resume.cause) == (SESSION.session_id, "session_lost")


async def test_a_stall_or_agent_ended_keeps_no_session(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a")
    await lease(db, store)
    task = await new_task(db)
    for reason in ("stalled", "agent_ended"):
        async with db.write() as tx:
            await accounts.fail_task(
                tx, A, task.id, task.attempt, "gone", reason, store,
                timedelta(hours=1), native_session=SESSION,
            )  # fmt: skip
            await tx.conn.execute("UPDATE tasks SET retry_at = NULL")
            again = await tasks.claim(tx, A, [])
        assert again is not None
        assert await offered(db, task.id, again.attempt) is None
        task = again


async def test_awaiting_quota_pause_keeps_the_session_too(
    db: Database, store: MemorySecretStore
) -> None:
    a = await add(db, store, "acct-a")
    task = await new_task(db)
    await lease(db, store, task=task)
    async with db.write() as tx:
        result = await accounts.exhausted(
            tx, A, a,
            ExhaustedReport(
                until=None, runtime_providers=["anthropic"], task_id=task.id,
                attempt=task.attempt, native_session=SESSION,
            ),
            store,
        )  # fmt: skip
    assert result.task_blocked
    await add(db, store, "acct-b")  # a usable account wakes the task
    async with db.write() as tx:
        again = await tasks.claim(tx, A, [])
    assert again is not None and (again.attempt, again.failures) == (2, 0)
    resume = await offered(db, task.id, again.attempt)
    assert resume is not None
    assert resume.session_id == SESSION.session_id


async def test_exhausted_with_a_next_account_ends_the_attempt(
    db: Database, store: MemorySecretStore
) -> None:
    """Session continuity 3.5: no mid-attempt credential swap; the next account
    is taken on the next claim, and the native session is kept for resume."""
    a = await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    task = await new_task(db)
    await lease(db, store, task=task)
    async with db.write() as tx:
        result = await accounts.exhausted(
            tx, A, a,
            ExhaustedReport(
                until=None, runtime_providers=["anthropic"], task_id=task.id,
                attempt=task.attempt, native_session=SESSION,
            ),
            store,
        )  # fmt: skip
    assert result.next_account_id is not None and not result.task_blocked
    now = await get(db, task.id)
    assert (now.state, now.attempt, now.failures) == (S.READY, 1, 0)
    async with db.write() as tx:
        again = await tasks.claim(tx, A, [])
    assert again is not None and again.attempt == 2
    resume = await offered(db, task.id, again.attempt)
    assert resume is not None and resume.session_id == SESSION.session_id
    assert resume.cause == "quota"


async def test_the_session_is_taken_once_and_a_retry_does_not_send_again(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    await lease(db, store)
    task = await new_task(db)
    async with db.write() as tx:
        await accounts.fail_task(
            tx, A, task.id, task.attempt, QUOTA, "provider_failure", store,
            timedelta(hours=1), native_session=SESSION,
        )  # fmt: skip
        again = await tasks.claim(tx, A, [])
    assert again is not None
    assert await take(db, A, again) is True
    assert await take(db, A, again) is False  # a retry: send nothing
    assert await offered(db, task.id, again.attempt) is None
    [event] = await events(db, "task.quota_resume")
    assert (event["attempt"], event["outcome"]) == (2, "resumed")
    with pytest.raises(LeaseConflictError):
        await take(db, B, again)  # fenced like every worker write
    with pytest.raises(LeaseConflictError):
        await take(db, A, task)  # the paused attempt's lease is stale


async def test_a_fallback_also_consumes_the_session(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    await lease(db, store)
    task = await new_task(db)
    async with db.write() as tx:
        await accounts.fail_task(
            tx, A, task.id, task.attempt, QUOTA, "provider_failure", store,
            timedelta(hours=1), native_session=SESSION,
        )  # fmt: skip
        again = await tasks.claim(tx, A, [])
    assert again is not None
    assert await take(db, A, again, "fallback", "unreadable") is True
    [event] = await events(db, "task.quota_resume")
    assert (event["outcome"], event["reason"]) == ("fallback", "unreadable")
    assert await offered(db, task.id, again.attempt) is None


# -- ranking ----------------------------------------------------------------------------


async def test_exhausted_top_account_is_skipped_and_costs_no_attempt(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    a = await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    held = await lease(db, store)
    task = await new_task(db, A)
    async with db.write() as tx:
        await accounts.exhausted(
            tx,
            A,
            a,
            ExhaustedReport(
                until=clock.now + timedelta(hours=4),
                runtime_providers=["anthropic"],
                task_id=task.id,
                attempt=task.attempt,
            ),
            store,
        )
    assert held.name == "acct-a"
    # Next account ends the attempt without spending a failure (session continuity).
    after = await get(db, task.id)
    assert (after.state, after.failures) == (S.READY, 0)
    async with db.write() as tx:
        again = await tasks.claim(tx, B, [])
    assert again is not None and again.id == task.id
    assert (again.attempt, again.failures) == (2, 0)
    assert (await lease(db, store, B, task=again)).name == "acct-b"


async def test_stale_exhausted_mark_past_reset_does_not_demote(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    a = await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    await lease(db, store)
    task = await new_task(db, A)
    async with db.write() as tx:
        await accounts.exhausted(
            tx,
            A,
            a,
            ExhaustedReport(
                until=clock.now + timedelta(hours=1),
                runtime_providers=["anthropic"],
                task_id=task.id,
                attempt=task.attempt,
            ),
            store,
        )
    clock.advance(3601)  # reaper has not run: the mark is stale
    assert (await lease(db, store, B)).name == "acct-a"  # recovered on lease
    async with db.read() as conn:
        acct = await accounts.get_account(conn, a, clock.now)
    assert (acct.state, acct.exhausted_until) == ("available", None)


# -- the server-authoritative path -------------------------------------------------------


async def test_quota_fail_fails_over_without_consuming_an_attempt(
    db: Database,
    store: MemorySecretStore,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    a = await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    assert (await lease(db, store)).name == "acct-a"
    task = await new_task(db)
    async with db.write() as tx:  # the claim records the lease the agent holds
        await note_attempt_account(tx, task.id, task.attempt, A)
    serving = (await get(db, task.id)).serving_account
    assert serving is not None
    assert serving.name == "acct-a"

    with caplog.at_level(logging.INFO, logger="argus_api.accounts.service"):
        after = await fail(db, store, task)

    assert (after.state, after.attempt, after.failures) == (S.READY, 1, 0)
    assert after.error is None
    assert after.failover is not None
    assert (after.failover.from_account, after.failover.to_account) == (
        "acct-a",
        "acct-b",
    )
    assert "five_hour" in after.failover.reason
    async with db.read() as conn:
        acct = await accounts.get_account(conn, a, clock.now)
    assert acct.state == "exhausted"
    assert acct.exhausted_until is not None
    assert acct.exhausted_until.isoformat() == "2026-01-01T05:00:00+00:00"

    # The agent now serves from B; the next claim is a new attempt, still no failure.
    async with db.write() as tx:
        again = await tasks.claim(tx, A, [])
    assert again is not None and (again.attempt, again.failures) == (2, 0)
    assert again.serving_account is None  # nothing is leased before the new claim does
    assert (await lease(db, store, task=again)).name == "acct-b"
    serving = (await get(db, task.id)).serving_account
    assert serving is not None
    assert serving.name == "acct-b"

    [event] = await events(db, "account.failover")
    assert event["actor"] == f"agent:{A}" and event["subject"] == task.id
    assert (event["from"], event["to"], event["attempt"]) == ("acct-a", "acct-b", 1)
    [record] = [
        r for r in caplog.records if r.getMessage().startswith("account_failover")
    ]
    logged = json.loads(record.getMessage().split(" ", 1)[1])
    assert (
        logged.items()
        >= {
            "event": "account_failover",
            "from": "acct-a",
            "to": "acct-b",
            "reason": QUOTA,
            "task_id": task.id,
            "attempt": 1,
            "outcome": "switched",
            "apply": "pending",
            "reason_code": "quota_exhausted",
        }.items()
    )
    assert "key-acct" not in json.dumps(event) + caplog.text


async def records(db: Database, task_id: str) -> list[dict]:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT * FROM attempt_accounts WHERE task_id = ? ORDER BY id", (task_id,)
        ) as cur,
    ):
        return [dict(r) for r in await cur.fetchall()]


async def pin(db: Database, task_id: str) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET harness_model = ? WHERE id = ?",
            ('{"engine": "claude", "model": "m-1"}', task_id),
        )


async def test_claim_records_the_selected_account_and_it_outlives_the_lease(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    task = await new_task(db)
    await pin(db, task.id)
    # Claim took no lease (account selection runs on the lease call): unknown, not None-by-accident.
    assert (await get(db, task.id)).serving_account is None
    assert (await lease(db, store, task=task)).name == "acct-a"

    live = (await get(db, task.id)).serving_account
    assert live is not None
    assert (live.name, live.source, live.attempt, live.evidence) == (
        "acct-a",
        "lease",
        1,
        "leased",
    )
    [first] = await records(db, task.id)
    assert (first["account_name"], first["configured_model"], first["role"]) == (
        "acct-a",
        "m-1",
        "engine",
    )
    assert first["released_at"] is None

    async with db.write() as tx:
        await tasks.complete(tx, A, task.id, 1, TaskResult(summary="done"))
        await accounts.release(tx, A, "task_done")
    done = await get(db, task.id)
    assert done.state is S.SUCCEEDED
    kept = done.serving_account
    assert kept is not None
    assert (kept.name, kept.source, kept.attempt, kept.model) == (
        "acct-a",
        "attempt",
        1,
        "m-1",
    )
    assert kept.released_at is not None and kept.release_reason == "task_done"
    # Release closed the record; it did not rewrite what was selected.
    [after] = await records(db, task.id)
    assert {k: v for k, v in after.items() if not k.startswith("releas")} == {
        k: v for k, v in first.items() if not k.startswith("releas")
    }
    # Nothing provider-reported yet: explicit, never inferred from the selection.
    assert (kept.observed_model, kept.observed_evidence) == (None, "not_reported")


async def test_failed_attempt_and_failover_keep_each_attempts_own_record(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    task = await new_task(db)
    await lease(db, store, task=task)
    after = await fail(db, store, task)
    assert after.state is S.READY
    # Ready again: the record of the attempt that ended still names its account.
    ended = after.serving_account
    assert ended is not None and (ended.name, ended.source) == ("acct-a", "attempt")

    async with db.write() as tx:
        again = await tasks.claim(tx, A, [])
    assert again is not None and again.attempt == 2
    # The new attempt has no lease yet: unknown, not the previous attempt's account.
    assert again.serving_account is None
    await lease(db, store, task=again)
    first, second = await records(db, task.id)
    assert (first["attempt"], first["account_name"]) == (1, "acct-a")
    assert (second["attempt"], second["account_name"]) == (2, "acct-b")
    assert first["released_at"] is not None  # closed by the failover, not rewritten
    assert second["released_at"] is None
    assert first["lease_id"] != second["lease_id"]


async def test_a_second_lease_in_one_attempt_appends_a_record(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    task = await new_task(db)
    await lease(db, store, task=task)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE accounts SET state = 'exhausted', exhausted_until = ?"
            " WHERE name = 'acct-a'",
            ((tx.now + timedelta(hours=1)).isoformat(),),
        )
    await lease(db, store, task=task)
    first, second = await records(db, task.id)
    assert (first["account_name"], second["account_name"]) == ("acct-a", "acct-b")
    assert first["released_at"] is not None and first["release_reason"] == "replaced"
    latest = (await get(db, task.id)).serving_account
    assert latest is not None and latest.name == "acct-b"


async def test_no_lease_and_pre_record_attempts_read_as_unknown(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a")
    task = await new_task(db)
    assert (await get(db, task.id)).serving_account is None
    # A later lease by the agent for another task never names itself on this one.
    other = await new_task(db, B)
    await lease(db, store, B, task=other)
    assert (await get(db, task.id)).serving_account is None
    # An attempt claimed before the record existed: usage and the live lease of the
    # same agent do not fill it in.
    await lease(db, store, task=task)
    async with db.write() as tx:
        await tx.conn.execute(
            "DELETE FROM attempt_accounts WHERE task_id = ?", (task.id,)
        )
        await tasks.complete(tx, A, task.id, 1, TaskResult(summary="done"))
        await accounts.release(tx, A, "task_done")
    assert (await get(db, task.id)).serving_account is None


async def test_usage_and_observed_model_never_overwrite_the_selection(
    db: Database, store: MemorySecretStore
) -> None:
    acct = await add(db, store, "acct-a")
    task = await new_task(db)
    await pin(db, task.id)
    await lease(db, store, task=task)
    async with db.write() as tx:
        await usage.insert_usage(
            tx, acct, A, task.id, attempt=1, model="substituted-model"
        )
        await modeltrace.record_execution(
            tx,
            A,
            task.id,
            1,
            ExecutionReport(
                key="h1",
                layer="harness",
                state="running",
                observed_model="served-model",
                evidence="provider_response",
                account_id=acct,
            ),
        )
        await accounts.release(tx, A, "task_done")
    serving = (await get(db, task.id)).serving_account
    assert serving is not None
    assert serving.model == "m-1"  # configuration, not usage
    assert (serving.observed_model, serving.observed_evidence) == (
        "served-model",
        "provider_response",
    )
    assert serving.evidence == "leased"


async def test_quota_never_reaches_failed_however_often_it_repeats(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    await add(db, store, "acct-c", priority=80)
    await lease(db, store)
    task = await new_task(db, max_attempts=2)
    for _ in range(2):
        task = await fail(db, store, task)
        assert (task.state, task.failures) == (S.READY, 0)
        async with db.write() as tx:
            claimed = await tasks.claim(tx, A, [])
            assert claimed is not None
            task = claimed
        await lease(db, store, task=task)
    assert (await get(db, task.id)).state is S.CLAIMED


async def test_generic_provider_failure_still_counts(
    db: Database, store: MemorySecretStore
) -> None:
    a = await add(db, store, "acct-a")
    await lease(db, store)
    task = await new_task(db)
    after = await fail(db, store, task, GENERIC)
    assert (after.state, after.failures) == (S.READY, 1)
    async with (
        db.read() as conn,
        conn.execute("SELECT state FROM accounts WHERE id = ?", (a,)) as cur,
    ):
        row = await cur.fetchone()
        assert row is not None
        assert row[0] == "available"
    assert await events(db, "account.failover") == []


async def test_claude_session_limit_line_resets_at_the_next_utc_clock_time(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    a = await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    await lease(db, store)
    clock.advance(22 * 3600 + 6 * 60)  # 22:06Z, the incident's hour
    task = await new_task(db)
    line = "You\u2019ve hit your session limit \u00b7 resets 2am (UTC)"
    after = await fail(db, store, task, line)
    assert (after.state, after.failures) == (S.READY, 0)
    async with db.read() as conn:
        acct = await accounts.get_account(conn, a, clock.now)
    assert acct.exhausted_until is not None
    assert acct.exhausted_until.isoformat() == "2026-01-02T02:00:00+00:00"


async def test_model_text_about_limits_still_counts_as_a_failure(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a")
    await lease(db, store)
    task = await new_task(db)
    text = "I think you've hit your session limit \u00b7 resets 2am (UTC)"
    assert (await fail(db, store, task, text)).failures == 1


async def test_other_providers_quota_text_does_not_exhaust_the_engine_account(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a")  # anthropic
    await lease(db, store)
    task = await new_task(db)
    after = await fail(db, store, task, "usage_limit_reached")  # an openai notice
    assert after.failures == 1


async def test_repeated_report_and_stale_attempt_change_nothing(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    await lease(db, store)
    task = await new_task(db)

    stale = task.model_copy(update={"attempt": task.attempt + 1})
    with pytest.raises(LeaseConflictError) as err:
        await fail(db, store, stale)
    assert err.value.code == "stale_attempt"
    assert await events(db, "account.failover") == []
    assert (await events(db, "account.exhausted")) == []

    await fail(db, store, task)
    with pytest.raises(LeaseConflictError):  # the repeat: task is no longer claimed
        await fail(db, store, task)
    assert len(await events(db, "account.failover")) == 1
    assert len(await events(db, "account.exhausted")) == 1
    assert (await get(db, task.id)).failures == 0


async def test_exhausted_report_is_fenced_and_repeat_is_refused(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    a = await add(db, store, "acct-a", priority=100)
    await add(db, store, "acct-b", priority=90)
    await lease(db, store)
    task = await new_task(db)
    report = ExhaustedReport(
        task_id=task.id,
        attempt=task.attempt + 1,
        reason=QUOTA,
        runtime_providers=["anthropic"],
    )
    async with db.write() as tx:
        with pytest.raises(LeaseConflictError):
            await accounts.exhausted(tx, A, a, report, store)
    async with db.read() as conn:
        assert (await accounts.get_account(conn, a, clock.now)).state == "available"

    report = ExhaustedReport(
        task_id=task.id,
        attempt=task.attempt,
        reason=QUOTA,
        runtime_providers=["anthropic"],
    )
    async with db.write() as tx:
        result = await accounts.exhausted(tx, A, a, report, store)
    assert result.lease is None and result.next_account_name == "acct-b"
    async with db.write() as tx:
        with pytest.raises(ConflictError) as repeat:
            await accounts.exhausted(tx, A, a, report, store)
    assert repeat.value.code == "not_leased"
    [event] = await events(db, "account.failover")
    assert (event["from"], event["to"]) == ("acct-a", "acct-b")
    got = await get(db, task.id)
    # Next account ends the attempt (session continuity 3.3 / 3.5).
    assert (got.state, got.attempt, got.failures) == (S.READY, 1, 0)


# -- awaiting quota ----------------------------------------------------------------------


async def test_all_exhausted_awaits_quota_then_returns_to_ready(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    b = await add(db, store, "acct-b", priority=90)
    soon = clock.now + timedelta(hours=2)
    task_b = await new_task(db, B)
    await lease(db, store, B, task=task_b)
    async with db.write() as tx:
        await accounts.exhausted(
            tx,
            B,
            b,
            ExhaustedReport(
                until=soon,
                runtime_providers=["anthropic"],
                task_id=task_b.id,
                attempt=task_b.attempt,
            ),
            store,
        )
    # Adding acct-a would unblock task_b into ready; cancel the fence so the
    # subsequent claim is a fresh attempt-1 task, not a reclaim of task_b.
    async with db.write() as tx:
        await tasks.cancel(tx, task_b.id, "admin:test")
    await add(db, store, "acct-a", priority=100)
    task = await new_task(db)
    await lease(db, store, task=task)

    after = await fail(db, store, task)  # A's reset is 05:00 (QUOTA)
    assert (after.state, after.block_reason) == (S.BLOCKED, "awaiting_quota")
    assert (after.attempt, after.failures) == (1, 0)
    assert after.refill_at == soon  # min(exhausted_until): B resets first
    assert after.failover is not None
    assert after.failover.to_account is None

    clock.advance(2 * 3600 + 1)
    async with db.write() as tx:
        result = await reap(tx)
    assert result.recovered_accounts == [b]
    ready = await get(db, task.id)
    assert (ready.state, ready.failures, ready.refill_at) == (S.READY, 0, None)


async def test_exhausted_endpoint_path_also_awaits_quota_with_refill(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    a = await add(db, store, "acct-a")
    await lease(db, store)
    task = await new_task(db)
    reset = clock.now + timedelta(minutes=30)
    async with db.write() as tx:
        result = await accounts.exhausted(
            tx,
            A,
            a,
            ExhaustedReport(
                until=reset,
                reason=QUOTA,
                task_id=task.id,
                attempt=task.attempt,
                runtime_providers=["anthropic"],
            ),
            store,
        )
    assert result.lease is None and result.task_blocked
    got = await get(db, task.id)
    assert (got.block_reason, got.refill_at, got.attempt) == (
        "awaiting_quota",
        reset,
        1,
    )
    assert got.failover is not None
    assert got.failover.to_account is None


async def test_exhausted_report_accepts_an_expired_lease_like_fail(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    a = await add(db, store, "acct-a")
    task = await new_task(db)
    await lease(db, store, task=task)
    clock.advance(task.lease_ttl_s + 1)  # quota seen, report lands after the deadline
    report = ExhaustedReport(
        reason=QUOTA,
        task_id=task.id,
        attempt=task.attempt,
        runtime_providers=["anthropic"],
    )
    async with db.write() as tx:
        result = await accounts.exhausted(tx, A, a, report, store)
    assert result.task_blocked
    got = await get(db, task.id)
    assert (got.state, got.block_reason) == (S.BLOCKED, "awaiting_quota")
    assert (got.attempt, got.failures) == (task.attempt, 0)
    async with db.read() as conn:
        assert (await accounts.get_account(conn, a, clock.now)).state == "exhausted"


async def test_legacy_no_account_rows_are_still_read_and_released(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    a = await add(db, store, "acct-a")
    await lease(db, store)
    task = await new_task(db)
    async with db.write() as tx:
        await accounts.exhausted(
            tx,
            A,
            a,
            ExhaustedReport(
                until=clock.now + timedelta(minutes=5),
                runtime_providers=["anthropic"],
                task_id=task.id,
                attempt=task.attempt,
            ),
            store,
        )
        await tx.conn.execute(
            "UPDATE tasks SET block_reason = 'no_account' WHERE id = ?", (task.id,)
        )
    old = await get(db, task.id)
    assert old.refill_at == clock.now + timedelta(minutes=5)
    clock.advance(301)
    async with db.write() as tx:
        await reap(tx)
    assert (await get(db, task.id)).state is S.READY


async def test_unclaimed_ready_task_is_parked_when_no_account_is_leasable(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    a = await add(db, store, "acct-a")
    await lease(db, store, B)
    reset = clock.now + timedelta(hours=1)
    task_b = await new_task(db, B)
    async with db.write() as tx:
        await accounts.exhausted(
            tx,
            B,
            a,
            ExhaustedReport(
                until=reset,
                runtime_providers=["anthropic"],
                task_id=task_b.id,
                attempt=task_b.attempt,
            ),
            store,
        )
    async with db.write() as tx:
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "admin:test")
        other = await tasks.create_task(
            tx,
            TaskCreate(project="demo", title="u", required_capabilities=["gpu"]),
            "admin:test",
        )
    async with db.write() as tx:
        ids = await accounts.mark_awaiting_quota(
            tx, A, [], ["anthropic", "openai", "cursor"]
        )
    assert len(ids) == 1 and ids[0] != other.id  # only what the agent could claim
    parked = await get(db, ids[0])
    assert (parked.state, parked.block_reason, parked.attempt, parked.failures) == (
        S.BLOCKED,
        "awaiting_quota",
        0,
        0,
    )
    assert parked.refill_at == reset
    clock.advance(3601)
    async with db.write() as tx:
        await reap(tx)
    assert (await get(db, ids[0])).state is S.READY


async def test_parking_is_refused_while_an_account_is_usable(
    db: Database, store: MemorySecretStore
) -> None:
    await add(db, store, "acct-a")
    async with db.write() as tx:
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "admin:test")
    async with db.write() as tx:
        with pytest.raises(ConflictError) as err:
            await accounts.mark_awaiting_quota(
                tx, A, [], ["anthropic", "openai", "cursor"]
            )
    assert err.value.code == "account_available"


async def test_new_account_releases_waiting_tasks(
    db: Database, store: MemorySecretStore, clock: FakeClock
) -> None:
    await add(db, store, "acct-a")
    await lease(db, store)
    task = await new_task(db)
    await fail(db, store, task)
    assert (await get(db, task.id)).state is S.BLOCKED
    await add(db, store, "acct-new")
    assert (await get(db, task.id)).state is S.READY


# -- exclusivity -------------------------------------------------------------------------


@pytest.mark.parametrize("limit", [1, 2])
async def test_concurrent_leases_never_exceed_max_leases(
    db: Database, store: MemorySecretStore, limit: int
) -> None:
    solo = await add(db, store, "solo", max_leases=limit)
    ids = [f"w{i}" for i in range(8)]
    for i in ids:
        await insert_agent(db, i)
    results = await asyncio.gather(
        *(lease(db, store, i) for i in ids), return_exceptions=True
    )
    won = [r for r in results if not isinstance(r, BaseException)]
    assert len(won) == limit
    assert all(isinstance(r, NoAccountError) for r in results if r not in won)
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT count(*) FROM account_leases WHERE account_id = ? AND released_at IS NULL",
            (solo,),
        ) as cur,
    ):
        row = await cur.fetchone()
        assert row is not None
        assert row[0] == limit


async def test_two_agents_never_hold_the_same_task(
    db: Database, store: MemorySecretStore
) -> None:
    async with db.write() as tx:
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "admin:test")

    async def claim(agent: str):
        async with db.write() as tx:
            return await tasks.claim(tx, agent, [])

    got = await asyncio.gather(claim(A), claim(B))
    assert sum(t is not None for t in got) == 1


# -- over HTTP ---------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", "test-admin-token-" + "x" * 32)
    with TestClient(
        app, headers={"Authorization": "Bearer test-admin-token-" + "x" * 32}
    ) as c:
        app.state.secrets = MemorySecretStore()
        yield c


def register(client: TestClient) -> dict[str, str]:
    boot = client.post("/api/agents/bootstrap-tokens", json={"role": "worker"}).json()
    res = client.post("/api/agents/register", json={"bootstrap_token": boot["token"]})
    return {"Authorization": f"Bearer {res.json()['token']}"}


def test_failover_over_http(client: TestClient) -> None:
    worker = register(client)
    for name, priority in (("acct-a", 100), ("acct-b", 90)):
        res = client.post(
            "/api/accounts",
            json={
                "name": name,
                "provider": "anthropic",
                "priority": priority,
                "credential": {"api_key": f"sk-ant-api03-{name}"},
            },
        )
        assert res.status_code == 201
    client.post("/api/tasks", json={"project": "demo", "title": "x"})
    task = client.post("/api/tasks/claim", json={}, headers=worker).json()
    assert client.post(
        "/api/accounts/lease",
        json={
            "runtime_providers": ["anthropic"],
            "task_id": task["id"],
            "attempt": task["attempt"],
        },
        headers=worker,
    ).json()["name"] == ("acct-a")

    res = client.post(
        f"/api/tasks/{task['id']}/fail",
        json={"attempt": task["attempt"], "error": QUOTA, "reason": "provider_failure"},
        headers=worker,
    )
    assert res.status_code == 200
    body = res.json()
    assert (body["state"], body["failures"], body["attempt"]) == ("ready", 0, 1)
    assert body["failover"]["from_account"] == "acct-a"
    assert body["failover"]["to_account"] == "acct-b"
    assert "sk-ant" not in res.text
    # The repeat is refused without effect.
    again = client.post(
        f"/api/tasks/{task['id']}/fail",
        json={"attempt": task["attempt"], "error": QUOTA, "reason": "provider_failure"},
        headers=worker,
    )
    assert again.status_code == 409


def test_awaiting_quota_endpoint_over_http(client: TestClient) -> None:
    worker = register(client)
    account = client.post(
        "/api/accounts",
        json={
            "name": "solo",
            "provider": "anthropic",
            "credential": {"api_key": "sk-ant-api03-solo"},
        },
    ).json()
    task = client.post("/api/tasks", json={"project": "demo", "title": "x"}).json()
    parked = client.post(
        "/api/accounts/awaiting-quota",
        json={"runtime_providers": ["anthropic"]},
        headers=worker,
    )
    assert parked.status_code == 409 and parked.json()["detail"]["code"] == (
        "account_available"
    )
    task = client.post("/api/tasks/claim", json={}, headers=worker).json()
    client.post(
        "/api/accounts/lease",
        json={
            "runtime_providers": ["anthropic"],
            "task_id": task["id"],
            "attempt": task["attempt"],
        },
        headers=worker,
    )
    waiting = client.post(
        "/api/tasks", json={"project": "demo", "title": "waiting"}
    ).json()
    reset = "2099-01-01T00:00:00Z"
    client.post(
        f"/api/accounts/{account['id']}/exhausted",
        json={
            "until": reset,
            "runtime_providers": ["anthropic"],
            "task_id": task["id"],
            "attempt": task["attempt"],
        },
        headers=worker,
    )
    parked = client.post(
        "/api/accounts/awaiting-quota",
        json={"runtime_providers": ["anthropic"]},
        headers=worker,
    )
    assert parked.status_code == 200
    assert parked.json()["task_ids"] == [waiting["id"]]
    assert parked.json()["refill_at"].startswith("2099-01-01T00:00:00")
    got = client.get(f"/api/tasks/{task['id']}").json()
    assert (got["state"], got["block_reason"]) == ("blocked", "awaiting_quota")
    assert got["refill_at"].startswith("2099-01-01T00:00:00")


def test_exhausted_returns_metadata_only_and_honors_runtime_provider_filter(
    client: TestClient,
) -> None:
    worker = register(client)
    first = client.post(
        "/api/accounts",
        json={
            "name": "first",
            "provider": "anthropic",
            "priority": 10,
            "credential": {"api_key": "sk-ant-api03-first"},
        },
    ).json()
    client.post(
        "/api/accounts",
        json={
            "name": "other-provider",
            "provider": "openai",
            "credential": {"api_key": "opaque-openai"},
        },
    )
    client.post(
        "/api/accounts",
        json={
            "name": "anthropic-fallback",
            "provider": "anthropic",
            "credential": {"api_key": "sk-ant-api03-next"},
        },
    )
    client.post("/api/tasks", json={"project": "demo", "title": "quota"})
    task = client.post("/api/tasks/claim", json={}, headers=worker).json()
    leased = client.post(
        "/api/accounts/lease",
        json={
            "runtime_providers": ["anthropic"],
            "task_id": task["id"],
            "attempt": task["attempt"],
        },
        headers=worker,
    ).json()
    assert leased["account_id"] == first["id"]
    no_claim = client.post(
        f"/api/accounts/{first['id']}/exhausted",
        json={"runtime_providers": ["anthropic"]},
        headers=worker,
    )
    assert no_claim.status_code == 422 and "credential" not in no_claim.text
    undeclared = client.post(
        f"/api/accounts/{first['id']}/exhausted",
        json={
            "runtime_providers": ["openai"],
            "task_id": task["id"],
            "attempt": task["attempt"],
        },
        headers=worker,
    )
    assert undeclared.status_code == 409
    admin = {"Authorization": "Bearer test-admin-token-" + "x" * 32}
    assert (
        client.get(f"/api/accounts/{first['id']}", headers=admin).json()["state"]
        == "available"
    )
    result = client.post(
        f"/api/accounts/{first['id']}/exhausted",
        json={
            "runtime_providers": ["anthropic"],
            "task_id": task["id"],
            "attempt": task["attempt"],
            "reason": "limit",
        },
        headers=worker,
    )
    assert result.status_code == 200
    body = result.json()
    assert body["next_provider"] == "anthropic"
    assert body["next_account_name"] == "anthropic-fallback"
    assert "credential" not in body and body["lease"] is None
    assert "sk-ant-api03-next" not in result.text and "opaque-openai" not in result.text


def test_only_the_internal_orchestrator_leases_without_a_task(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """internal-orchestrator.spec.md 3.1: it leases like any agent, with no task."""
    agent = register(client)
    client.post(
        "/api/accounts",
        json={
            "name": "solo",
            "provider": "anthropic",
            "credential": {"api_key": "sk-ant-api03-solo"},
        },
    )
    bare = {"runtime_providers": ["anthropic"]}
    refused = client.post("/api/accounts/lease", json=bare, headers=agent)
    assert refused.status_code == 422, refused.text
    half = client.post(
        "/api/accounts/lease", json={**bare, "task_id": "t"}, headers=agent
    )
    assert half.status_code == 422

    async def system_pool(_conn: object, _agent_id: str | None) -> str:
        return "orchestrator"

    monkeypatch.setattr(account_routes, "agent_system_pool", system_pool)
    leased = client.post("/api/accounts/lease", json=bare, headers=agent)
    assert leased.status_code == 200, leased.text
    assert leased.json()["name"] == "solo"
    executor = client.post(
        "/api/accounts/lease", json={**bare, "role": "executor"}, headers=agent
    )
    assert executor.status_code == 422


def _as_internal_orchestrator(monkeypatch: pytest.MonkeyPatch) -> None:
    async def system_pool(_conn: object, _agent_id: str | None) -> str:
        return "orchestrator"

    monkeypatch.setattr(account_routes, "agent_system_pool", system_pool)


def _account(client: TestClient, name: str, provider: str, priority: int) -> dict:
    credential = (
        {"api_key": f"sk-ant-api03-{name}"}
        if provider == "anthropic"
        else {"auth_mode": "apikey", "OPENAI_API_KEY": f"sk-proj-{name}"}
    )
    res = client.post(
        "/api/accounts",
        json={
            "name": name,
            "provider": provider,
            "priority": priority,
            "credential": credential,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


BOTH = {"runtime_providers": ["anthropic", "openai"]}


def test_the_internal_orchestrator_fails_over_without_a_task(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """internal-orchestrator.spec.md 3.1: a limit moves it to the next account."""
    agent = register(client)
    first = _account(client, "first", "anthropic", 100)
    _account(client, "second", "anthropic", 90)
    report = {"reason": QUOTA, **BOTH}
    refused = client.post(
        f"/api/accounts/{first['id']}/exhausted", json=report, headers=agent
    )
    assert refused.status_code == 422  # a worker must name its claim

    _as_internal_orchestrator(monkeypatch)
    assert (
        client.post("/api/accounts/lease", json=BOTH, headers=agent).json()["name"]
        == "first"
    )
    res = client.post(
        f"/api/accounts/{first['id']}/exhausted", json=report, headers=agent
    )
    assert res.status_code == 200, res.text
    assert res.json()["next_account_name"] == "second"
    assert res.json()["task_blocked"] is False
    assert (
        client.post("/api/accounts/lease", json=BOTH, headers=agent).json()["name"]
        == "second"
    )
    events = client.get("/api/events", params={"kind": "account.failover"}).json()
    failover = next(e for e in events if e["kind"] == "account.failover")
    assert failover["subject_type"] == "agent"
    assert failover["data"]["task_id"] is None

    # Nothing left: the earliest reset, and no task to block.
    accounts = client.get("/api/accounts").json()
    second_id = next(a["id"] for a in accounts if a["name"] == "second")
    last = client.post(
        f"/api/accounts/{second_id}/exhausted", json=report, headers=agent
    ).json()
    assert last["next_account_id"] is None and last["task_blocked"] is False
    rejected = client.post(
        f"/api/accounts/{second_id}/auth-rejected", json={}, headers=agent
    )
    assert rejected.status_code == 409  # released by the exhaustion: not held


def test_the_internal_orchestrator_prefers_its_model(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """internal-orchestrator.spec.md 3.1: `orchestrator.model` is a preference."""
    agent = register(client)
    _as_internal_orchestrator(monkeypatch)
    _account(client, "claude-main", "anthropic", 100)
    codex = _account(client, "codex-main", "openai", 10)

    def lease() -> dict:
        res = client.post("/api/accounts/lease", json=BOTH, headers=agent)
        assert res.status_code == 200, res.text
        return res.json()

    assert (lease()["name"], lease()["model"]) == ("claude-main", None)
    put = client.put(
        "/api/settings/orchestrator.model", json={"value": "codex/gpt-5.5-codex"}
    )
    assert put.status_code == 200, put.text
    preferred = lease()
    assert (preferred["name"], preferred["model"]) == ("codex-main", "gpt-5.5-codex")
    # The preferred provider cannot serve: the plain ranking, and no model.
    client.post(
        f"/api/accounts/{codex['id']}/exhausted",
        json={"reason": QUOTA, **BOTH},
        headers=agent,
    )
    assert (lease()["name"], lease()["model"]) == ("claude-main", None)
    # A value that names no harness engine is no preference.
    client.put("/api/settings/orchestrator.model", json={"value": "gemini/pro"})
    assert lease()["name"] == "claude-main"


def test_the_internal_orchestrator_prefers_a_local_model(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """internal-orchestrator.spec.md 3.1: `local[/<model>]` prefers the local
    provider and puts the model on the lease, never on the stored account."""
    agent = register(client)
    _as_internal_orchestrator(monkeypatch)
    _account(client, "claude-main", "anthropic", 100)
    created = client.post(
        "/api/accounts",
        json={
            "name": "box",
            "provider": "local",
            "priority": 1,
            "credential": {"base_url": "http://127.0.0.1:11434", "model": "qwen3"},
        },
    )
    assert created.status_code in (200, 201), created.text
    body = {"runtime_providers": ["anthropic", "local"]}

    def lease() -> tuple[str, str | None, str | None, str | None]:
        res = client.post("/api/accounts/lease", json=body, headers=agent)
        assert res.status_code == 200, res.text
        got = res.json()
        return (
            got["name"],
            got["model"],
            (got["settings"] or {}).get("model"),
            got["credential"].get("model"),
        )

    assert lease()[0] == "claude-main"
    client.put("/api/settings/orchestrator.model", json={"value": "local"})
    assert lease() == ("box", None, "qwen3", "qwen3")
    client.put("/api/settings/orchestrator.model", json={"value": "local/gemma4"})
    assert lease() == ("box", None, "gemma4", "gemma4")
    client.put("/api/settings/orchestrator.model", json={"value": None})
    assert lease()[0] == "claude-main"
    client.put("/api/settings/orchestrator.model", json={"value": "local"})
    assert lease() == ("box", None, "qwen3", "qwen3")  # the account kept its model


async def test_credential_kinds_narrow_without_reordering(
    db: Database, store: MemorySecretStore
) -> None:
    """The built-in orchestrator leases API keys only (builtin-orchestrator 3.4)."""
    await add(db, store, "sub", kind="subscription", priority=9)
    await add(db, store, "low", priority=1)
    await add(db, store, "high", priority=5)

    async def leased(kinds: list[str] | None) -> str:
        async with db.write() as tx:
            got = await accounts.lease(
                tx,
                A,
                ["anthropic"],
                store,
                task_id=None,
                attempt=None,
                credential_kinds=kinds,
            )
            await accounts.release(tx, A, "released", "engine")
        return got.name

    assert await leased(None) == "sub"
    assert await leased(["api_key"]) == "high"  # the same order without `sub`
    assert await leased(["api_key", "subscription"]) == "sub"


def test_serving_account_is_named_only_to_a_reader_of_the_task(
    client: TestClient,
) -> None:
    worker, stranger = register(client), register(client)
    client.post(
        "/api/accounts",
        json={
            "name": "acct-a",
            "provider": "anthropic",
            "priority": 100,
            "credential": {"api_key": "sk-ant-api03-secret-value"},
        },
    )
    client.post("/api/tasks", json={"project": "demo", "title": "x"})
    task = client.post("/api/tasks/claim", json={}, headers=worker).json()
    client.post(
        "/api/accounts/lease",
        json={
            "runtime_providers": ["anthropic"],
            "task_id": task["id"],
            "attempt": task["attempt"],
        },
        headers=worker,
    )
    client.post(
        f"/api/tasks/{task['id']}/complete",
        json={"attempt": task["attempt"], "result": {"summary": "done"}},
        headers=worker,
    )
    for headers in (worker, None):
        res = client.get(f"/api/tasks/{task['id']}", headers=headers or {})
        assert res.status_code == 200
        body = res.json()
        assert body["state"] == "succeeded"
        assert body["serving_account"]["name"] == "acct-a"
        assert body["serving_account"]["source"] == "attempt"
        assert body["serving_account"]["evidence"] == "leased"
        assert "sk-ant" not in res.text and "secret_ref" not in res.text
    denied = client.get(f"/api/tasks/{task['id']}", headers=stranger)
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "not_leased"
    assert "acct-a" not in denied.text
    anonymous = TestClient(app).get(f"/api/tasks/{task['id']}")
    assert anonymous.status_code in (401, 403)
    assert "acct-a" not in anonymous.text
