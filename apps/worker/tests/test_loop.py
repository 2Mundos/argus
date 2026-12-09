"""The supervisor loop against a scripted API, stub Docker and scripted sessions."""

import asyncio
from typing import Any

import pytest
from argus_core.tasks import TaskResult
from argus_worker.sessions.base import Call, Directive, ScriptedSession, Wait
from worker_support import (
    AGENT_TOKEN,
    BOOTSTRAP,
    FakeArgus,
    StubDocker,
    err,
    make_worker,
    steer_once,
    task_json,
)

CLAIM = "POST /tasks/claim"
COMPLETE = "POST /tasks/{id}/complete"
FAIL = "POST /tasks/{id}/fail"
BLOCK = "POST /tasks/{id}/block"
ASK = "POST /tasks/{id}/ask"
HEARTBEAT = "POST /agents/me/heartbeat"
LEAVE = "POST /agents/me/leave"
LEASE = "POST /accounts/lease"


def fake_with_task(**over: Any) -> FakeArgus:
    fake = FakeArgus()
    fake.on(CLAIM, task_json(**over))
    return fake


def done(summary: str = "ok") -> Directive:
    return Directive("complete", result=TaskResult(summary=summary))


async def test_complete_lifecycle_registers_claims_completes_and_leaves() -> None:
    fake = fake_with_task()
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])

    await worker.run()

    keys = fake.seen()
    assert keys[0] == "POST /agents/register"
    assert fake.bodies("POST /agents/register")[0]["bootstrap_token"] == BOOTSTRAP
    assert keys.index(CLAIM) < keys.index(COMPLETE) < keys.index(LEAVE)
    assert fake.bodies(COMPLETE)[0]["attempt"] == 1
    assert fake.bodies(COMPLETE)[0]["result"]["summary"] == "ok"
    # both engine leases are released, and nothing follows the leave
    assert "POST /accounts/release" in keys
    assert keys[-1] == LEAVE
    beat = fake.bodies(HEARTBEAT)[0]["runtime"]
    assert beat["node_id"] == "node-1"
    assert beat["worker_version"]
    assert "steer" in beat["features"]
    assert session.stopped == 1
    assert docker.verbs()[0] == "ps"  # orphan sweep runs before anything starts
    assert "run" in docker.verbs()


@pytest.mark.parametrize("claim_busy", [False, True])
async def test_heartbeat_after_leave_is_not_sent(claim_busy: bool) -> None:
    fake = FakeArgus()
    worker, _, _ = make_worker(fake, [])
    await worker.run()
    count = len(fake.bodies(HEARTBEAT))
    await worker.beat()
    assert len(fake.bodies(HEARTBEAT)) == count
    assert fake.seen()[-1] == LEAVE


async def test_fail_and_block_directives_report_with_the_attempt() -> None:
    for directive, key in (
        (Directive("fail", "boom", reason="verification_failed"), FAIL),
        (Directive("block", "no repo", reason="env_repository_unconfigured"), BLOCK),
    ):
        fake = fake_with_task(attempt=2)
        worker, _, _ = make_worker(fake, [ScriptedSession([directive])])
        await worker.run()
        body = fake.bodies(key)[0]
        assert body["attempt"] == 2
        assert body["reason"] == directive.reason


async def test_container_gets_only_the_proxy_token_never_the_agent_token() -> None:
    fake = fake_with_task()
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    assert fake.bodies(LEASE)[0]["credential_delivery"] == "proxy"
    assert session.env["ARGUS_PROXY_TOKEN_ENGINE"] == "pt-engine"
    flat = " ".join(docker.run_args())
    assert "ARGUS_PROXY_TOKEN_ENGINE=pt-engine" in flat
    assert AGENT_TOKEN not in flat
    assert BOOTSTRAP not in flat
    assert "ARGUS_AGENT_TOKEN" not in flat


async def test_the_claims_inline_credential_is_replaced_by_a_proxy_lease() -> None:
    inline = {
        "lease_id": "l0",
        "account_id": "acct-engine",
        "name": "main",
        "provider": "anthropic",
        "kind": "api_key",
        "role": "engine",
        "credential": {"api_key": "sk-raw-key"},
    }
    fake = fake_with_task(engine_lease=inline)
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    assert "sk-raw-key" not in " ".join(docker.run_args())
    assert "sk-raw-key" not in str(session.env)
    assert session.started[0].engine_lease is None


async def test_proxy_disabled_fails_the_attempt_without_starting_a_container() -> None:
    fake = fake_with_task()
    fake.on(LEASE, err(409, "credential_proxy_disabled", "no proxy listener"))
    worker, docker, _ = make_worker(fake, [])
    await worker.run()

    assert "credential_proxy_disabled" in fake.bodies(FAIL)[0]["error"]
    assert "run" not in docker.verbs()


async def test_ask_pauses_in_place_and_delivers_the_answer_after_resume() -> None:
    fake = fake_with_task()
    session = ScriptedSession([Directive("ask", "which db?"), done()])
    worker, _, _ = make_worker(fake, [session])
    fake.on(HEARTBEAT, steer_once("t1", 1, "use sqlite"))
    fake.hooks[ASK] = lambda: asyncio.ensure_future(worker.beat())

    await worker.run()

    assert session.injected == ["use sqlite"]
    assert fake.seen().index(ASK) < fake.seen().index(COMPLETE)
    assert FAIL not in fake.seen()
    assert fake.bodies(ASK)[0]["question"] == "which db?"
    # the steer is acked on the following heartbeat
    assert any(b["steer_acks"] == ["s1"] for b in fake.bodies(HEARTBEAT))


async def test_repeated_ask_with_already_paused_stays_in_the_attempt() -> None:
    """Regression: a 409 already_paused on a repeated ask is not a lost claim. The
    attempt keeps its lease and still delivers the answer steer after resume."""
    fake = fake_with_task()
    fake.on(ASK, err(409, "already_paused", "paused (ask)"))
    session = ScriptedSession([Directive("ask", "again?"), done("finished")])
    worker, _, _ = make_worker(fake, [session])
    fake.on(HEARTBEAT, steer_once("t1", 1, "the answer"))
    fake.hooks[ASK] = lambda: asyncio.ensure_future(worker.beat())

    await worker.run()

    assert FAIL not in fake.seen()
    assert fake.bodies(COMPLETE)[0]["result"]["summary"] == "finished"
    assert session.injected == ["the answer"]


async def test_quota_pause_resumes_in_place_on_a_fresh_proxy_lease() -> None:
    fake = fake_with_task()
    session = ScriptedSession([Directive("quota", "rate limited"), done("after quota")])
    worker, _, _ = make_worker(fake, [session])
    fake.on(HEARTBEAT, steer_once("t1", 1, "quota is back"))
    fake.hooks["POST /accounts/acct-engine/exhausted"] = lambda: asyncio.ensure_future(
        worker.beat()
    )

    await worker.run()

    exhausted = fake.bodies("POST /accounts/acct-engine/exhausted")[0]
    assert exhausted["task_id"] == "t1"
    assert exhausted["attempt"] == 1
    assert len(fake.bodies(LEASE)) == 2  # claim-time lease, then the re-lease
    assert [lease.proxy.token for lease in session.leases if lease.proxy] == [
        "pt-engine"
    ]
    assert session.injected == ["quota is back"]
    assert fake.bodies(COMPLETE)[0]["result"]["summary"] == "after quota"


@pytest.mark.parametrize("code", ["stale_attempt", "not_assignee", "not_claimed"])
async def test_a_lost_claim_ends_the_attempt_without_another_report(code: str) -> None:
    fake = fake_with_task()
    fake.on(COMPLETE, err(409, code))
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    assert FAIL not in fake.seen()
    assert len(fake.bodies(COMPLETE)) == 1
    assert session.stopped == 1
    assert "rm" in docker.verbs()


async def test_a_heartbeat_rejection_ends_the_attempt() -> None:
    fake = fake_with_task()
    rejection = {
        "state": "active",
        "renewed": [],
        "rejected": [
            {"task_id": "t1", "attempt": 1, "code": "stale_attempt", "message": "x"}
        ],
        "heartbeat_interval_s": 30,
        "steers": [],
    }
    never = asyncio.Event()
    holder: dict[str, Any] = {}
    session = ScriptedSession([Call(lambda: holder["w"].beat()), Wait(never), done()])
    worker, _, _ = make_worker(fake, [session])
    holder["w"] = worker
    # skip the startup beat (no lease held yet), reject the one with the lease
    fake.on(HEARTBEAT, {**rejection, "rejected": []}, rejection)

    await worker.run()

    assert COMPLETE not in fake.seen()
    assert FAIL not in fake.seen()


async def test_an_unknown_conflict_also_means_the_claim_is_gone() -> None:
    fake = fake_with_task()
    fake.on(COMPLETE, err(409, "task_not_claimed_anymore"))
    worker, _, _ = make_worker(fake, [ScriptedSession([done()])])
    await worker.run()
    assert FAIL not in fake.seen()


async def test_a_rejected_report_nudges_the_session_once_then_retries() -> None:
    fake = fake_with_task()
    fake.on(COMPLETE, err(422, "validation_failed", "bad", ["checklist missing"]))
    session = ScriptedSession([done("first"), done("second")])
    worker, _, _ = make_worker(fake, [session])
    await worker.run()

    assert "checklist missing" in session.injected[0]
    assert [b["result"]["summary"] for b in fake.bodies(COMPLETE)] == [
        "first",
        "second",
    ]


async def test_a_permanent_rejection_fails_the_task_as_channel_error() -> None:
    fake = fake_with_task()
    fake.on(COMPLETE, err(400, "bad_request", "malformed"))
    worker, _, _ = make_worker(fake, [ScriptedSession([done()])])
    await worker.run()

    assert fake.bodies(FAIL)[0]["reason"] == "channel_error"


async def test_a_session_that_ends_without_a_directive_is_session_lost() -> None:
    fake = fake_with_task()
    worker, _, _ = make_worker(fake, [ScriptedSession([None])])
    await worker.run()
    assert fake.bodies(FAIL)[0]["reason"] == "session_lost"


async def test_container_oom_exit_is_reported_as_an_oom_kill() -> None:
    fake = fake_with_task()
    docker = StubDocker()
    docker.exits["argus-inst-1-t1-1"] = (137, True)
    never = asyncio.Event()
    session = ScriptedSession([Wait(never)])
    worker, _, _ = make_worker(fake, [session], docker)
    await worker.run()

    body = fake.bodies(FAIL)[0]
    assert body["oom_kill"] is True
    assert "137" in body["error"]


async def test_sigterm_stops_the_container_flushes_and_leaves() -> None:
    fake = fake_with_task()
    never = asyncio.Event()
    holder: dict[str, Any] = {}
    session = ScriptedSession([Call(lambda: holder["w"].request_stop()), Wait(never)])
    worker, docker, _ = make_worker(fake, [session])
    holder["w"] = worker
    await worker.run()

    kills = [c for c in docker.calls if c[0] == "kill"]
    assert kills[0][1:3] == ("--signal", "SIGTERM")
    assert docker.verbs()[-1] == "rm"
    assert session.flushed == 1
    assert session.stopped == 1
    assert fake.seen()[-1] == LEAVE
    assert fake.seen().count(LEAVE) == 1
    assert worker.current is None


async def test_drain_claims_nothing_and_leaves() -> None:
    fake = FakeArgus()
    worker, _, _ = make_worker(fake, [])
    worker.request_drain()
    await worker.run()
    assert CLAIM not in fake.seen()
    assert fake.seen()[-1] == LEAVE


async def test_without_keep_alive_the_worker_leaves_after_one_task() -> None:
    fake = fake_with_task()
    fake.on(CLAIM, task_json("t2"))
    sessions = [ScriptedSession([done()]), ScriptedSession([done()])]
    worker, _, factory = make_worker(fake, sessions, ARGUS_KEEP_ALIVE="0")
    await worker.run()
    assert factory.created == 1
    assert worker.tasks_run == 1


async def test_a_second_task_runs_after_the_first_when_kept_alive() -> None:
    fake = fake_with_task()
    fake.on(CLAIM, task_json("t2", attempt=3))
    sessions = [ScriptedSession([done()]), ScriptedSession([done()])]
    worker, _, _ = make_worker(fake, sessions)
    await worker.run()
    assert [b["attempt"] for b in fake.bodies(COMPLETE)] == [1, 3]
