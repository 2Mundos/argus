"""Session continuity: ask/quota pauses hold the claimed attempt (session-continuity.spec.md)."""

from datetime import datetime, timedelta

import pytest
from api_support import FakeClock, insert_agent
from argus_api.accounts import service as accounts
from argus_api.auth import Identity
from argus_api.db import Database, ts
from argus_api.decisions import service as decisions
from argus_api.decisions import store as decision_store
from argus_api.errors import ConflictError
from argus_api.reaper import reap
from argus_api.tasks import pause as task_pause
from argus_api.tasks import quota_resume, steers
from argus_api.tasks import service as tasks
from argus_api.tasks.routes import BlockRequest
from argus_core.accounts import NativeSessionReport
from argus_core.auth import Scope
from argus_core.decisions import Ask, Audience, DecisionAnswer, DecisionKind
from argus_core.tasks import ANSWER_PENDING, TaskCreate

A = "agent-a"
ADMIN = Identity("t-admin", Scope.ADMIN, None, "test")


async def create(db: Database, **kw):
    async with db.write() as tx:
        return await tasks.create_task(
            tx, TaskCreate(project="demo", title="t", **kw), "admin:test"
        )


async def claim(db: Database, agent: str = A):
    async with db.write() as tx:
        task = await tasks.claim(tx, agent, [])
    assert task is not None
    return task


async def allow_steer(db: Database, agent: str = A) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE agents SET runtime = ? WHERE id = ?",
            ('{"features": ["steer"]}', agent),
        )


async def row(db: Database, task_id: str):
    async with (
        db.read() as conn,
        conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)) as cur,
    ):
        return await cur.fetchone()


@pytest.fixture
async def claimed(db: Database):
    await insert_agent(db, A)
    await create(db, max_attempts=6, timeout_s=3600)
    task = await claim(db)
    await allow_steer(db)
    return task


async def test_ask_pauses_steer_worker_in_place(db: Database, claimed) -> None:
    async with db.write() as tx:
        result = await decisions.ask(
            tx,
            A,
            claimed.id,
            Ask(attempt=claimed.attempt, question="Ship it?"),
        )
    assert result.paused is True and result.pause_reason == "ask"
    after = await row(db, claimed.id)
    assert after["state"] == "claimed"
    assert after["pause_reason"] == "ask"
    assert after["attempt"] == claimed.attempt
    assert after["assignee_agent_id"] == A


async def test_ask_blocks_non_steer_worker(db: Database) -> None:
    await insert_agent(db, A)
    await create(db)
    task = await claim(db)
    async with db.write() as tx:
        result = await decisions.ask(
            tx, A, task.id, Ask(attempt=task.attempt, question="Ship it?")
        )
    assert result.paused is False
    after = await row(db, task.id)
    assert after["state"] == "blocked"
    assert after["pause_reason"] is None


async def test_answer_clears_ask_pause_delivers_internal_steer(
    db: Database, claimed
) -> None:
    async with db.write() as tx:
        asked = await decisions.ask(
            tx, A, claimed.id, Ask(attempt=claimed.attempt, question="Ship it?")
        )
        # Ten pending manager steers: the resume path must bypass the cap.
        for i in range(10):
            await steers.create_internal(
                tx, claimed.id, f"manager steer {i}", resumes="ask", actor="admin:test"
            )
        await decisions.answer(
            tx,
            asked.id,
            DecisionAnswer(text="yes"),
            ADMIN,
        )
    async with db.read() as conn:
        page = await steers.list_steers(conn, claimed.id, claimed.attempt)
    assert any("Answer to your question" in s.message for s in page.items)
    after = await row(db, claimed.id)
    assert after["pause_reason"] is None and after["state"] == "claimed"


async def test_release_while_ask_paused_moves_to_blocked(db: Database, claimed) -> None:
    async with db.write() as tx:
        asked = await decisions.ask(
            tx, A, claimed.id, Ask(attempt=claimed.attempt, question="Ship it?")
        )
        await tasks.release(tx, claimed.id, "admin:test", "operator")
    after = await row(db, claimed.id)
    assert after["state"] == "blocked"
    assert after["pause_reason"] is None
    assert after["block_reason"] == f"waiting for decision {asked.id}"
    # Event `to` is blocked (not ready); the QUESTION stays open (not moot).
    async with db.read() as conn:
        open_ids = await decision_store.open_ids(
            conn, "task", claimed.id, (DecisionKind.QUESTION,)
        )
        assert asked.id in open_ids
        async with conn.execute(
            "SELECT data FROM events WHERE subject_id = ? AND kind LIKE 'task.%'"
            " ORDER BY id DESC LIMIT 5",
            (claimed.id,),
        ) as cur:
            payloads = [__import__("json").loads(r[0]) for r in await cur.fetchall()]
    assert any(
        p.get("from") == "claimed" and p.get("to") == "blocked" for p in payloads
    )


async def test_a_worker_gives_an_unanswered_claim_back_without_spending_an_attempt(
    db: Database, claimed
) -> None:
    async with db.write() as tx:
        asked = await decisions.ask(
            tx, A, claimed.id, Ask(attempt=claimed.attempt, question="Which color?")
        )
        body = BlockRequest(attempt=claimed.attempt, reason=ANSWER_PENDING)
        blocked = await tasks.block(tx, A, claimed.id, body.attempt, body.reason)
    assert blocked.state == "blocked"
    assert blocked.block_reason == f"waiting for decision {asked.id}"
    after = await row(db, claimed.id)
    assert (after["failures"], after["error"], after["pause_reason"]) == (0, None, None)

    async with db.write() as tx:
        await decisions.answer(tx, asked.id, DecisionAnswer(text="blue"), ADMIN)
    after = await row(db, claimed.id)
    assert after["state"] == "ready" and "blue" in after["spec"]


async def test_an_answered_claim_is_not_given_back(db: Database, claimed) -> None:
    """The answer and the worker's release race: the claim just resumed stays."""
    async with db.write() as tx:
        asked = await decisions.ask(
            tx, A, claimed.id, Ask(attempt=claimed.attempt, question="Which color?")
        )
        await decisions.answer(tx, asked.id, DecisionAnswer(text="blue"), ADMIN)
        with pytest.raises(ConflictError) as refused:
            await tasks.block(tx, A, claimed.id, claimed.attempt, ANSWER_PENDING)
    assert refused.value.code == "not_paused"
    assert (await row(db, claimed.id))["state"] == "claimed"


async def test_paused_claim_skips_quiet_stall_timeout_and_shifts_on_resume(
    db: Database, claimed
) -> None:
    async with db.write() as tx:
        await decisions.ask(
            tx, A, claimed.id, Ask(attempt=claimed.attempt, question="Ship it?")
        )
        before = await tasks.task_row(tx.conn, claimed.id)
        # Age silence and the pause clock; leave timeout_at as claimed so resume
        # shifts it by the hold.
        past = ts(tx.now - timedelta(hours=5))
        await tx.conn.execute(
            "UPDATE tasks SET quiet_at = ?, activity_at = ?, paused_at = ? WHERE id = ?",
            (past, past, past, claimed.id),
        )
        # Make wall-clock timeout look overdue without clearing the pause skip.
        await tx.conn.execute(
            "UPDATE tasks SET timeout_at = ? WHERE id = ?",
            (ts(tx.now - timedelta(minutes=1)), claimed.id),
        )
        result = await reap(tx, quiet_claim_s=60, stall_fail_s=120)
    assert claimed.id not in result.expired_tasks
    assert claimed.id not in result.quieted_tasks
    still = await row(db, claimed.id)
    assert still["state"] == "claimed" and still["pause_reason"] == "ask"

    async with db.write() as tx:
        # Restore the pre-pause timeout so the shift is measurable, then clear.
        await tx.conn.execute(
            "UPDATE tasks SET timeout_at = ?, paused_at = ? WHERE id = ?",
            (before["timeout_at"], past, claimed.id),
        )
        await task_pause.clear_pause(
            tx, claimed.id, cleared_by="test", steer_message="continue"
        )
    resumed = await row(db, claimed.id)
    assert resumed["pause_reason"] is None
    assert resumed["timeout_at"] is not None
    assert datetime.fromisoformat(resumed["timeout_at"]) > datetime.fromisoformat(
        before["timeout_at"]
    )


async def test_quota_pause_keeps_lease_and_wakes_on_recover(
    db: Database, clock: FakeClock, claimed
) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO accounts (id, name, provider, kind, secret_ref, state,"
            " created_at, updated_at) VALUES ('acc-1', 'claude-1', 'anthropic',"
            " 'subscription', 'ref', 'available', ?, ?)",
            (ts(tx.now), ts(tx.now)),
        )
        await tx.conn.execute(
            "INSERT INTO account_leases (id, account_id, agent_id, providers,"
            " leased_at, role) VALUES ('l-1', 'acc-1', ?, '[]', ?, 'engine')",
            (A, ts(tx.now)),
        )
        paused = await task_pause.set_pause(
            tx, A, claimed.id, claimed.attempt, "quota", account_id="acc-1"
        )
    assert paused.pause_reason == "quota"
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE accounts SET state = 'exhausted',"
            " exhausted_until = ? WHERE id = 'acc-1'",
            (ts(tx.now - timedelta(seconds=1)),),
        )
        recovered = await accounts.recover(tx)
    assert "acc-1" in recovered
    after = await row(db, claimed.id)
    assert after["pause_reason"] is None and after["state"] == "claimed"
    async with db.read() as conn:
        page = await steers.list_steers(conn, claimed.id, claimed.attempt)
    assert any("quota" in s.message.lower() for s in page.items)
    clock.advance(1)
    async with db.write() as tx:
        await steers.create(tx, claimed.id, "be brief", "system")
        sent = await steers.pending_for(tx, [(claimed.id, claimed.attempt)])
    assert [s.resumes for s in sent] == ["quota", None]


async def test_agent_paused_since_on_quota_hold(db: Database, claimed) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO accounts (id, name, provider, kind, secret_ref, state,"
            " created_at, updated_at) VALUES ('acc-p', 'claude-p', 'anthropic',"
            " 'subscription', 'ref', 'available', ?, ?)",
            (ts(tx.now), ts(tx.now)),
        )
        await task_pause.set_pause(
            tx, A, claimed.id, claimed.attempt, "quota", account_id="acc-p"
        )
    from argus_api.agents import service as agents

    async with db.read() as conn:
        agent = await agents.get_agent(conn, A)
    assert agent.paused_since is not None
    assert agent.claimed_tasks == 1


async def test_second_ask_while_paused_conflicts(db: Database, claimed) -> None:
    async with db.write() as tx:
        await decisions.ask(
            tx, A, claimed.id, Ask(attempt=claimed.attempt, question="One?")
        )
        with pytest.raises(ConflictError) as exc:
            await decisions.ask(
                tx, A, claimed.id, Ask(attempt=claimed.attempt, question="Two?")
            )
    assert exc.value.code == "already_paused"


async def test_set_pause_quota_is_idempotent_for_same_account(
    db: Database, claimed
) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO accounts (id, name, provider, kind, secret_ref, state,"
            " created_at, updated_at) VALUES ('acc-i', 'claude-i', 'anthropic',"
            " 'subscription', 'ref', 'available', ?, ?)",
            (ts(tx.now), ts(tx.now)),
        )
        first = await task_pause.set_pause(
            tx, A, claimed.id, claimed.attempt, "quota", account_id="acc-i"
        )
        again = await task_pause.set_pause(
            tx, A, claimed.id, claimed.attempt, "quota", account_id="acc-i"
        )
    assert first.pause_reason == again.pause_reason == "quota"
    with pytest.raises(ConflictError) as exc:
        async with db.write() as tx:
            await tx.conn.execute(
                "INSERT INTO accounts (id, name, provider, kind, secret_ref, state,"
                " created_at, updated_at) VALUES ('acc-j', 'claude-j', 'anthropic',"
                " 'subscription', 'ref', 'available', ?, ?)",
                (ts(tx.now), ts(tx.now)),
            )
            await task_pause.set_pause(
                tx, A, claimed.id, claimed.attempt, "quota", account_id="acc-j"
            )
    assert exc.value.code == "already_paused"


async def test_answer_clears_ask_pause_only_for_pausing_decision(
    db: Database, claimed
) -> None:
    async with db.write() as tx:
        paused = await decisions.ask(
            tx, A, claimed.id, Ask(attempt=claimed.attempt, question="Ship it?")
        )
        # A second open QUESTION (e.g. left from an earlier blocked attempt) must
        # not clear the pause when answered.
        other_id = await decision_store.open_decision(
            tx,
            subject_type="task",
            subject_id=claimed.id,
            kind=DecisionKind.QUESTION,
            question="Unrelated?",
            options=None,
            audience=Audience.HUMAN,
            requested_by="admin:test",
        )
        await decisions.answer(
            tx,
            other_id,
            DecisionAnswer(text="Later."),
            ADMIN,
        )
    mid = await row(db, claimed.id)
    assert mid["state"] == "claimed" and mid["pause_reason"] == "ask"
    assert mid["pause_decision_id"] == paused.id

    async with db.write() as tx:
        await decisions.answer(
            tx,
            paused.id,
            DecisionAnswer(text="Yes."),
            ADMIN,
        )
    after = await row(db, claimed.id)
    assert after["pause_reason"] is None and after["pause_decision_id"] is None
    assert after["state"] == "claimed"


async def test_heartbeat_native_session_without_cause_is_not_offered(
    db: Database, claimed
) -> None:
    import json

    async with db.write() as tx:
        # Heartbeat-style write: session identity, no ending cause yet.
        await quota_resume.record_session(
            tx,
            A,
            claimed.id,
            claimed.attempt,
            NativeSessionReport(
                session_id="5b1c0f3e-aaaa-bbbb-cccc-0123456789ab",
                engine="anthropic",
            ),
            cause=None,
        )
        await tasks.release(tx, claimed.id, "admin:test", "operator")
        # Drop the release cause so the row looks like a heartbeat-only store
        # after an ineligible ending (worker_fail / stall / timeout / OOM).
        await tx.conn.execute(
            "UPDATE task_attempts SET native_session = ? WHERE task_id = ? AND attempt = ?",
            (
                json.dumps(
                    {
                        "session_id": "5b1c0f3e-aaaa-bbbb-cccc-0123456789ab",
                        "engine": "anthropic",
                        "node": A,
                    }
                ),
                claimed.id,
                claimed.attempt,
            ),
        )
        again = await tasks.claim(tx, A, [])
    assert again is not None
    async with db.read() as conn:
        offered = await quota_resume.offered(conn, claimed.id, again.attempt)
    assert offered is None


async def test_reaper_renews_paused_lease_before_expiry(db: Database, claimed) -> None:
    """renew_paused runs before expire_leases so a still-valid pause is kept."""
    async with db.write() as tx:
        await decisions.ask(
            tx, A, claimed.id, Ask(attempt=claimed.attempt, question="Ship it?")
        )
        # Lease still valid but about to lapse; renew must extend it first.
        soon = ts(tx.now + timedelta(seconds=5))
        await tx.conn.execute(
            "UPDATE tasks SET lease_expires_at = ? WHERE id = ?",
            (soon, claimed.id),
        )
        await reap(tx, quiet_claim_s=3600, stall_fail_s=3600)
    after = await row(db, claimed.id)
    assert after["state"] == "claimed" and after["pause_reason"] == "ask"
    assert datetime.fromisoformat(after["lease_expires_at"]) > datetime.fromisoformat(
        soon
    )
