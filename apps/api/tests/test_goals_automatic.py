# ruff: noqa: F811  (the `client` fixture is imported from test_mcp)
"""Automatic goal continuation, cycle fencing, single-dispatch enforcement,
restricted routes, restart recovery, budget exhaustion, repeated-failure
escalation, and shared orchestrator spend (goals spec 3.4, 3.6, 5)."""

from datetime import timedelta

import pytest
from argus_api.db import Database, ts
from argus_api.goals import cycles as goal_cycles
from argus_api.goals import routes as goal_routes
from argus_core.goals import GOAL_CYCLE_HEADER, MAX_DISPATCHES_PER_CYCLE
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_mcp import ADMIN_TOKEN, client, register, tool  # noqa: F401  (fixtures)

ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture(autouse=True)
def _allow_internal_orch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def allow(_db, _agent_id: str) -> None:
        return None

    monkeypatch.setattr(goal_routes, "_require_internal_orchestrator", allow)


def _db(client: TestClient) -> Database:
    assert isinstance(client.app, FastAPI)
    return client.app.state.db


def _run(client: TestClient, fn):
    assert client.portal is not None
    return client.portal.call(fn)


def _create_project(client: TestClient, slug: str = "demo") -> None:
    return  # "demo" is seeded by conftest


def _register_internal_orchestrator(client: TestClient) -> str:
    return register(client, "orchestrator")


def _create_active_auto_goal(client: TestClient, *, cycle_budget: int = 3) -> dict:
    _create_project(client, "demo")
    created = client.post(
        "/api/projects/demo/goals",
        headers=ADMIN,
        json={
            "title": "Auto Goal",
            "source": {"kind": "text", "objective": "Deliver automatically."},
            "criteria": [
                {
                    "outcome": "Feature works",
                    "evidence_requirement": "Verification log",
                }
            ],
            "mode": "automatic",
            "cycle_budget": cycle_budget,
            "confirm_criteria": True,
        },
    ).json()
    active = client.post(
        f"/api/goals/{created['id']}/activate",
        headers=ADMIN,
        json={"expected_version": created["version"]},
    )
    assert active.status_code == 200, active.text
    return active.json()


def test_coalescing_fencing_single_dispatch_and_restricted_routes(
    client: TestClient,
) -> None:
    orch_token = _register_internal_orchestrator(client)
    o_hdr = {"Authorization": f"Bearer {orch_token}"}
    goal = _create_active_auto_goal(client, cycle_budget=3)

    # Queue multiple duplicate events -> coalesced into one pending assessment
    async def _queue_events() -> None:
        async with _db(client).write() as tx:
            await goal_cycles.queue_assessment(tx, goal["id"], "task_succeeded:t1")
            await goal_cycles.queue_assessment(tx, goal["id"], "task_succeeded:t2")

    _run(client, _queue_events)

    claim_res = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr)
    assert claim_res.status_code == 200, claim_res.text
    claim = claim_res.json()
    cycle_id = claim["cycle_id"]
    assert "task_succeeded:t1" in claim["pending_reasons"]
    assert "task_succeeded:t2" in claim["pending_reasons"]

    # Second claim immediately returns None (coalesced into one cycle)
    second = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr)
    assert second.status_code == 200 and second.json() is None

    cycle_hdr = {**o_hdr, GOAL_CYCLE_HEADER: cycle_id}

    # Restricted routes return 403 goal_turn_restricted during a goal turn
    draft_res = client.post(
        "/api/task-drafts",
        headers=cycle_hdr,
        json={"project": "demo", "title": "Draft blocked"},
    )
    assert draft_res.status_code == 403
    assert draft_res.json()["detail"]["code"] == "goal_turn_restricted"

    # Multi-dispatch cap (5 per cycle): first create_task succeeds and auto-links
    # as launched_by_goal WITH target goal_criterion_ids
    crit_id = goal["criteria"][0]["id"]
    t1_payload = {
        "project": "demo",
        "title": "Goal step 1",
        "goal_criterion_ids": [crit_id],
    }
    t1 = client.post("/api/tasks", headers=cycle_hdr, json=t1_payload)
    assert t1.status_code == 201, t1.text
    t1_id = t1.json()["id"]

    # Exact duplicate create_task in same cycle deduplicates and returns the same task
    t1_dup = client.post("/api/tasks", headers=cycle_hdr, json=t1_payload)
    assert t1_dup.status_code == 201
    assert t1_dup.json()["id"] == t1_id

    # Up to MAX_DISPATCHES_PER_CYCLE distinct tasks succeed; the next is refused (409)
    for i in range(2, MAX_DISPATCHES_PER_CYCLE + 1):
        ti = client.post(
            "/api/tasks",
            headers=cycle_hdr,
            json={"project": "demo", "title": f"Goal step {i}"},
        )
        assert ti.status_code == 201, ti.text

    # Retrying an already-dispatched task still deduplicates even at the cap
    t1_dup_at_cap = client.post("/api/tasks", headers=cycle_hdr, json=t1_payload)
    assert t1_dup_at_cap.status_code == 201
    assert t1_dup_at_cap.json()["id"] == t1_id

    over_cap = client.post(
        "/api/tasks",
        headers=cycle_hdr,
        json={"project": "demo", "title": "Goal step over cap"},
    )
    assert over_cap.status_code == 409
    assert over_cap.json()["detail"]["code"] == "goal_dispatch_limit"

    # Verify auto-link provenance and criterion_ids
    g_detail = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    links = {t["task_id"]: t for t in g_detail["tasks"]}
    assert t1_id in links
    assert links[t1_id]["provenance"] == "launched_by_goal"
    assert links[t1_id]["criterion_ids"] == [crit_id]

    # Pausing the goal fences the live cycle: any further guarded call gets 409 stale_goal_cycle
    client.post(
        f"/api/goals/{goal['id']}/pause",
        headers=ADMIN,
        json={"reason": "Operator pause", "expected_version": g_detail["version"]},
    )
    stale = client.post(
        "/api/tasks",
        headers=cycle_hdr,
        json={"project": "demo", "title": "Stale dispatch"},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale_goal_cycle"


def test_retry_unblock_restricted_to_goal_linked_tasks(client: TestClient) -> None:
    orch_token = _register_internal_orchestrator(client)
    o_hdr = {"Authorization": f"Bearer {orch_token}"}
    _create_active_auto_goal(client)

    unlinked = client.post(
        "/api/tasks",
        headers=ADMIN,
        json={"project": "demo", "title": "Unrelated failed"},
    ).json()["id"]

    async def _fail_unlinked() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = 'failed' WHERE id = ?", (unlinked,)
            )

    _run(client, _fail_unlinked)

    claim = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    cycle_hdr = {**o_hdr, GOAL_CYCLE_HEADER: claim["cycle_id"]}

    # Retrying a task not linked to the goal is refused during a goal turn
    r = client.post(f"/api/tasks/{unlinked}/retry", headers=cycle_hdr)
    assert r.status_code == 403


def test_recovery_before_vs_after_spend_budget_exhaustion_and_shared_cost(
    client: TestClient,
) -> None:
    orch_token = _register_internal_orchestrator(client)
    o_hdr = {"Authorization": f"Bearer {orch_token}"}

    # 1) Abort / restart BEFORE model spend releases reservation without burning a cycle
    goal = _create_active_auto_goal(client, cycle_budget=2)
    claim1 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    assert claim1["cycle_number"] == 1

    async def _recover() -> None:
        async with _db(client).write() as tx:
            await goal_cycles.recover_interrupted_cycles(tx)

    _run(client, _recover)

    g1 = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert g1["state"] == "active"
    assert g1["cycles_used"] == 0  # released without burning!

    # 2) Claim again, record model usage -> counts in goal_usage & shared daily spend
    claim2 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    assert claim2["cycle_number"] == 1
    usage_res = client.post(
        f"/api/agents/me/goals/{goal['id']}/usage",
        headers=o_hdr,
        json={
            "cycle_id": claim2["cycle_id"],
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 500,
                "model": "claude-sonnet-4-5",
            },
        },
    )
    assert usage_res.status_code == 200, usage_res.text

    # Restart AFTER model spend keeps cycle consumed and pauses the goal
    _run(client, _recover)

    g2 = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert g2["state"] == "paused"
    assert g2["cycles_used"] == 1

    # 3) Resume with budget=1 remaining -> use cycle 2 -> next claim exhausts budget and auto-pauses
    resumed = client.post(
        f"/api/goals/{goal['id']}/resume",
        headers=ADMIN,
        json={"expected_version": g2["version"]},
    ).json()
    assert resumed["state"] == "active"

    claim3 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    assert claim3["cycle_number"] == 2
    fin = client.post(
        f"/api/agents/me/goals/{goal['id']}/cycles/{claim3['cycle_id']}/finish",
        headers=o_hdr,
        json={
            "outcome": "dispatched",
            "summary": "Dispatched work",
            "had_model_spend": True,
        },
    )
    assert fin.status_code == 204

    # Queue another assessment -> budget (2/2) is exhausted -> auto-pauses on claim attempt
    async def _requeue() -> None:
        async with _db(client).write() as tx:
            await goal_cycles.queue_assessment(tx, goal["id"], "task_succeeded:tx")

    _run(client, _requeue)
    empty = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr)
    assert empty.status_code == 200 and empty.json() is None

    g3 = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert g3["state"] == "paused"
    assert "budget" in (g3["pause_reason"] or "").lower()
    # The finished cycle's summary no longer describes what happens next.
    assert g3["next_action"] == g3["pause_reason"]


def test_two_consecutive_unchanged_failures_escalate_to_inbox(
    client: TestClient,
) -> None:
    orch_token = _register_internal_orchestrator(client)
    o_hdr = {"Authorization": f"Bearer {orch_token}"}
    goal = _create_active_auto_goal(client, cycle_budget=5)
    crit_id = goal["criteria"][0]["id"]

    # First failure on same criterion & failure_class
    c1 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    f1 = client.post(
        f"/api/agents/me/goals/{goal['id']}/cycles/{c1['cycle_id']}/finish",
        headers=o_hdr,
        json={
            "outcome": "completed",
            "summary": "Failed test",
            "had_model_spend": True,
            "failure_criterion_id": crit_id,
            "failure_class": "pytest_assertion",
        },
    )
    assert f1.status_code == 204, f1.text

    # Queue & run second unchanged failure -> opens human decision in Inbox
    async def _requeue() -> None:
        async with _db(client).write() as tx:
            await goal_cycles.queue_assessment(tx, goal["id"], "retry_failed")

    _run(client, _requeue)
    c2 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    assert c2 is not None
    f2 = client.post(
        f"/api/agents/me/goals/{goal['id']}/cycles/{c2['cycle_id']}/finish",
        headers=o_hdr,
        json={
            "outcome": "completed",
            "summary": "Failed test again",
            "had_model_spend": True,
            "failure_criterion_id": crit_id,
            "failure_class": "pytest_assertion",
        },
    )
    assert f2.status_code == 204, f2.text

    detail = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert len(detail["open_decisions"]) == 1
    assert detail["idle_reason"] == "blocked"


def test_waiting_on_in_flight_work_does_not_auto_pause_as_no_progress(
    client: TestClient,
) -> None:
    orch_token = _register_internal_orchestrator(client)
    o_hdr = {"Authorization": f"Bearer {orch_token}"}
    goal = _create_active_auto_goal(client, cycle_budget=5)

    # Cycle 1 dispatches an in-flight task
    c1 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    t1 = client.post(
        "/api/tasks",
        headers={**o_hdr, GOAL_CYCLE_HEADER: c1["cycle_id"]},
        json={"project": "demo", "title": "Running work"},
    )
    assert t1.status_code == 201
    assert (
        client.post(
            f"/api/goals/{goal['id']}/cycles/{c1['cycle_id']}/finish",
            headers=o_hdr,
        ).status_code
        == 404
    )  # sanity: finish lives under /agents/me/goals
    assert (
        client.post(
            f"/api/agents/me/goals/{goal['id']}/cycles/{c1['cycle_id']}/finish",
            headers=o_hdr,
            json={
                "outcome": "dispatched",
                "summary": "Started t1",
                "had_model_spend": True,
            },
        ).status_code
        == 204
    )

    # Requeue while t1 is still non-terminal (`ready`); cycle 2 finishes with no_progress=True
    async def _requeue() -> None:
        async with _db(client).write() as tx:
            await goal_cycles.queue_assessment(tx, goal["id"], "manual_check")

    _run(client, _requeue)
    c2 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    assert c2 is not None
    fin2 = client.post(
        f"/api/agents/me/goals/{goal['id']}/cycles/{c2['cycle_id']}/finish",
        headers=o_hdr,
        json={
            "outcome": "completed",
            "summary": "Waiting on Running work",
            "no_progress": True,
            "had_model_spend": True,
        },
    )
    assert fin2.status_code == 204

    g_waiting = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert g_waiting["state"] == "active"
    assert g_waiting["idle_reason"] == "waiting"
    assert g_waiting["last_cycle_outcome"] == "waiting"

    # Once all linked tasks are terminal, a genuinely empty cycle DOES pause
    async def _cancel_task_and_requeue() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = 'cancelled' WHERE id = ?", (t1.json()["id"],)
            )
            await goal_cycles.queue_assessment(tx, goal["id"], "task_cancelled")

    _run(client, _cancel_task_and_requeue)
    c3 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    assert c3 is not None
    fin3 = client.post(
        f"/api/agents/me/goals/{goal['id']}/cycles/{c3['cycle_id']}/finish",
        headers=o_hdr,
        json={
            "outcome": "completed",
            "summary": "Nothing left to do",
            "no_progress": True,
            "had_model_spend": True,
        },
    )
    assert fin3.status_code == 204
    g_paused = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert g_paused["state"] == "paused"
    assert "no new evidence" in (g_paused["pause_reason"] or "").lower()


def test_pre_spend_abort_requeues_with_backoff_and_caps_retries(
    client: TestClient,
) -> None:
    orch_token = _register_internal_orchestrator(client)
    o_hdr = {"Authorization": f"Bearer {orch_token}"}
    goal = _create_active_auto_goal(client, cycle_budget=3)

    # First 3 pre-spend aborts release the cycle and requeue with not_before backoff
    for attempt in range(1, goal_cycles.MAX_PRE_SPEND_RETRIES + 1):
        claim = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
        assert claim is not None, f"expected claim on attempt {attempt}"
        fin = client.post(
            f"/api/agents/me/goals/{goal['id']}/cycles/{claim['cycle_id']}/finish",
            headers=o_hdr,
            json={
                "outcome": "aborted",
                "summary": "transient_503",
                "had_model_spend": False,
            },
        )
        assert fin.status_code == 204
        g = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
        assert g["state"] == "active"
        assert g["cycles_used"] == 0
        assert g["pending_assessment"] is True
        assert g["pending_retry_at"] is not None

        # Immediately before backoff elapses, claim returns None
        assert (
            client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
            is None
        )

        # Advance past not_before by clearing it in DB (no sleeps)
        async def _make_due() -> None:
            async with _db(client).write() as tx:
                await tx.conn.execute(
                    "UPDATE goal_pending_assessments SET not_before = ? WHERE goal_id = ?",
                    (ts(tx.now - timedelta(seconds=1)), goal["id"]),
                )

        _run(client, _make_due)

    # 4th consecutive pre-spend abort exceeds retry cap -> auto-pauses instead of looping
    c4 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    assert c4 is not None
    fin4 = client.post(
        f"/api/agents/me/goals/{goal['id']}/cycles/{c4['cycle_id']}/finish",
        headers=o_hdr,
        json={
            "outcome": "aborted",
            "summary": "transient_503",
            "had_model_spend": False,
        },
    )
    assert fin4.status_code == 204
    g_final = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert g_final["state"] == "paused"
    assert g_final["cycles_used"] == 0
    assert "failed cycle starts" in (g_final["pause_reason"] or "").lower()


def test_external_orchestrator_discovers_wakes_and_completes_automatic_goal(
    client: TestClient,
) -> None:
    orch_token = register(client, "orchestrator")
    worker_token = register(client, "worker")
    w_hdr = {"Authorization": f"Bearer {worker_token}"}

    # Worker agent is refused on /agents/me/goals/claim (403)
    assert (
        client.get("/api/agents/me/goals/claim?wait_s=0", headers=w_hdr).status_code
        == 403
    )

    # Record event cursor before goal activation
    before = tool(client, orch_token, "wait_for_events", wait_s=0, inbox=True)
    cursor = before["next_cursor"]

    # Create a Track only goal (should NOT appear in needs_attention) and an Automatic goal
    track = client.post(
        "/api/projects/demo/goals",
        headers=ADMIN,
        json={
            "title": "Passive track goal",
            "source": {"kind": "text", "objective": "Manual tracking"},
            "criteria": [{"outcome": "Manual", "evidence_requirement": "Check"}],
            "mode": "track_only",
        },
    ).json()
    client.post(
        f"/api/goals/{track['id']}/activate",
        headers=ADMIN,
        json={"expected_version": track["version"]},
    )

    auto = _create_active_auto_goal(client, cycle_budget=5)
    crit_id = auto["criteria"][0]["id"]

    # wait_for_events(inbox=True) wakes on goal.assessment_queued
    woke = tool(
        client,
        orch_token,
        "wait_for_events",
        after=cursor,
        wait_s=0,
        inbox=True,
    )
    assert any(
        e["subject_type"] == "goal"
        and e["subject_id"] == auto["id"]
        and e["kind"] == "goal.assessment_queued"
        for e in woke["events"]
    )

    # Cross-project list_goals(needs_attention=True) returns only the Automatic goal
    attention = tool(client, orch_token, "list_goals", needs_attention=True)
    ids = [g["id"] for g in attention["items"]]
    assert auto["id"] in ids
    assert track["id"] not in ids

    # External orchestrator creates a task atomically linked to goal + criterion
    created_task = tool(
        client,
        orch_token,
        "create_task",
        project="demo",
        title="External orch task",
        goal_id=auto["id"],
        goal_criterion_ids=[crit_id],
    )
    task_id = created_task["id"]

    # Creating the task cleared the stale pending assessment and linked criterion_ids
    detail_mid = tool(client, orch_token, "get_goal", goal_id=auto["id"])
    assert detail_mid["pending_assessment"] is False
    assert detail_mid["idle_reason"] == "waiting"
    assert detail_mid["tasks"][0]["criterion_ids"] == [crit_id]

    # Mark task succeeded & attach artifact, then use explicit typed args on review_goal_criterion
    async def _succeed_with_artifact() -> str:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = 'succeeded' WHERE id = ?", (task_id,)
            )
            art_id = "art-ext-1"
            await tx.conn.execute(
                "INSERT INTO artifacts (id, task_id, attempt, name, media_type,"
                " size, sha256, role, created_by, created_at)"
                " VALUES (?, ?, 1, 'report.txt', 'text/plain', 2, 'aa', 'report', 'worker:1', ?)",
                (art_id, task_id, ts(tx.now)),
            )
            return art_id

    art_id = _run(client, _succeed_with_artifact)

    ev = tool(
        client,
        orch_token,
        "review_goal_criterion",
        goal_id=auto["id"],
        action="submit_evidence",
        payload={
            "kind": "task_artifact",
            "criterion_ids": [crit_id],
            "task_id": task_id,
            "artifact_id": art_id,
            "summary": "Verified report artifact",
        },
    )
    verified = tool(
        client,
        orch_token,
        "review_goal_criterion",
        goal_id=auto["id"],
        action="verify",
        criterion_id=crit_id,
        payload={
            "evidence_id": ev["id"],
            "rationale": "Artifact proves requirement",
        },
    )
    completed = tool(
        client,
        orch_token,
        "manage_goal",
        goal_id=auto["id"],
        action="complete",
        payload={"expected_version": verified["version"]},
    )
    assert completed["state"] == "completed"


def test_blocked_task_with_orchestrator_decision_does_not_race_goal_cycle(
    client: TestClient,
) -> None:
    orch_token = _register_internal_orchestrator(client)
    o_hdr = {"Authorization": f"Bearer {orch_token}"}
    goal = _create_active_auto_goal(client, cycle_budget=5)

    # Claim initial activation cycle and dispatch a task
    c1 = client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json()
    task_id = client.post(
        "/api/tasks",
        headers={**o_hdr, GOAL_CYCLE_HEADER: c1["cycle_id"]},
        json={"project": "demo", "title": "Ask worker task"},
    ).json()["id"]
    client.post(
        f"/api/agents/me/goals/{goal['id']}/cycles/{c1['cycle_id']}/finish",
        headers=o_hdr,
        json={
            "outcome": "dispatched",
            "summary": "Dispatched",
            "had_model_spend": True,
        },
    )

    # Worker claims and asks an orchestrator-audience question -> task blocks
    w_token = register(client, "worker")
    w_hdr = {"Authorization": f"Bearer {w_token}"}
    claimed = client.post("/api/tasks/claim", headers=w_hdr, json={}).json()
    assert claimed["id"] == task_id
    ask_res = client.post(
        f"/api/tasks/{task_id}/ask",
        headers=w_hdr,
        json={
            "attempt": claimed["attempt"],
            "question": "Which port?",
            "audience": "orchestrator",
        },
    )
    assert ask_res.status_code in (200, 201), ask_res.text

    # Pending assessment should NOT be queued while an orchestrator decision owns it
    assert (
        client.get("/api/agents/me/goals/claim?wait_s=0", headers=o_hdr).json() is None
    )


def _headers(client: TestClient, role: str = "orchestrator") -> dict[str, str]:
    return {"Authorization": f"Bearer {register(client, role)}"}


def _claim(client: TestClient, headers: dict[str, str]) -> dict | None:
    res = client.get("/api/agents/me/goals/claim?wait_s=0", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def _finish(
    client: TestClient, headers: dict[str, str], goal_id: str, cycle_id: str, **body
):
    return client.post(
        f"/api/agents/me/goals/{goal_id}/cycles/{cycle_id}/finish",
        headers=headers,
        json=body,
    )


def _goal(client: TestClient, goal_id: str) -> dict:
    return client.get(f"/api/goals/{goal_id}", headers=ADMIN).json()


def _sql(client: TestClient, statement: str, *params) -> None:
    async def run() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(statement, params)

    _run(client, run)


def _queue(client: TestClient, goal_id: str, reason: str) -> None:
    async def run() -> None:
        async with _db(client).write() as tx:
            await goal_cycles.queue_assessment(tx, goal_id, reason)

    _run(client, run)


def _age_cycle(client: TestClient, cycle_id: str) -> None:
    """Put a cycle past `GOAL_CYCLE_TIMEOUT`."""

    async def run() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "UPDATE goal_cycles SET reserved_at = ? WHERE id = ?",
                (ts(tx.now - goal_cycles.GOAL_CYCLE_TIMEOUT * 2), cycle_id),
            )

    _run(client, run)


def _create_task(client: TestClient, headers: dict[str, str], **body) -> str:
    res = client.post(
        "/api/tasks", headers=headers, json={"project": "demo", "title": "t", **body}
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def test_only_the_reserving_agent_may_finish_a_cycle(client: TestClient) -> None:
    owner, other = _headers(client), _headers(client)
    goal = _create_active_auto_goal(client)
    claim = _claim(client, owner)
    assert claim is not None
    abort = {"outcome": "aborted", "pause_reason": "not yours"}

    refused = _finish(client, other, goal["id"], claim["cycle_id"], **abort)
    assert refused.status_code == 403
    assert _goal(client, goal["id"])["state"] == "active"
    assert (
        _finish(client, owner, goal["id"], claim["cycle_id"], **abort).status_code
        == 204
    )


@pytest.mark.parametrize("ending", ["abort", "timeout"])
def test_a_cycle_that_dispatched_work_is_never_refunded(
    client: TestClient, ending: str
) -> None:
    orch = _headers(client)
    goal = _create_active_auto_goal(client)
    claim = _claim(client, orch)
    assert claim is not None
    _create_task(client, {**orch, GOAL_CYCLE_HEADER: claim["cycle_id"]})

    if ending == "abort":
        _finish(client, orch, goal["id"], claim["cycle_id"], outcome="aborted")
    else:
        _age_cycle(client, claim["cycle_id"])
        assert _claim(client, orch) is None
    after = _goal(client, goal["id"])
    assert (after["cycles_used"], after["state"]) == (1, "paused")


def test_a_timed_out_cycle_without_work_is_requeued_with_backoff(
    client: TestClient,
) -> None:
    orch = _headers(client)
    goal = _create_active_auto_goal(client)
    claim = _claim(client, orch)
    assert claim is not None
    _age_cycle(client, claim["cycle_id"])

    # The only goal: the poll itself must notice the stale cycle.
    assert _claim(client, orch) is None
    after = _goal(client, goal["id"])
    assert (after["state"], after["cycles_used"]) == ("active", 0)
    assert after["pending_assessment"] is True
    assert after["pending_retry_at"] is not None


def test_an_abort_does_not_delay_an_event_queued_during_the_cycle(
    client: TestClient,
) -> None:
    orch = _headers(client)
    goal = _create_active_auto_goal(client)
    claim = _claim(client, orch)
    assert claim is not None
    _queue(client, goal["id"], "task:x:succeeded")
    _finish(client, orch, goal["id"], claim["cycle_id"], outcome="aborted")

    again = _claim(client, orch)
    assert again is not None
    assert "task:x:succeeded" in again["pending_reasons"]


def test_external_cycles_do_not_use_up_other_orchestrators_turns(
    client: TestClient,
) -> None:
    external, other = _headers(client), _headers(client)
    for _ in range(3):
        _create_active_auto_goal(client)
    assert _claim(client, external) is not None
    assert _claim(client, external) is not None
    assert _claim(client, external) is None  # its own limit (default 2)
    assert _claim(client, other) is not None

    async def builtin_cycles() -> int:
        db = _db(client)
        async with db.read() as conn:
            return await goal_cycles.live_goal_cycle_count(conn, db.now())

    assert _run(client, builtin_cycles) == 0  # what the chat limit subtracts


@pytest.mark.parametrize("busy", ["live_cycle", "backoff", "open_decision"])
def test_needs_attention_skips_goals_nobody_should_pick_up(
    client: TestClient, busy: str
) -> None:
    orch = _headers(client)
    goal = _create_active_auto_goal(client)

    def attention() -> list[str]:
        res = client.get("/api/goals?needs_attention=true", headers=orch)
        assert res.status_code == 200, res.text
        return [g["id"] for g in res.json()["items"]]

    assert attention() == [goal["id"]]
    if busy == "open_decision":
        client.post(
            f"/api/goals/{goal['id']}/escalate", headers=ADMIN, json={"question": "Ok?"}
        )
        _queue(client, goal["id"], "event")
    else:
        claim = _claim(client, orch)
        assert claim is not None
        if busy == "backoff":
            _finish(client, orch, goal["id"], claim["cycle_id"], outcome="aborted")
    assert attention() == []


@pytest.mark.parametrize(
    ("by", "state", "pending"),
    [
        ("admin", "ready", True),  # says nothing about the queued reasons
        ("orchestrator", "succeeded", True),  # nothing left to wake the goal
        ("orchestrator", "ready", False),
    ],
)
def test_linking_a_task_keeps_an_assessment_nothing_else_would_replace(
    client: TestClient, by: str, state: str, pending: bool
) -> None:
    orch = _headers(client)
    goal = _create_active_auto_goal(client)
    task_id = _create_task(client, ADMIN)
    _sql(client, "UPDATE tasks SET state = ? WHERE id = ?", state, task_id)

    linked = client.post(
        f"/api/goals/{goal['id']}/tasks",
        headers=ADMIN if by == "admin" else orch,
        json={"task_id": task_id},
    )
    assert linked.status_code in (200, 201), linked.text
    assert _goal(client, goal["id"])["pending_assessment"] is pending


@pytest.mark.parametrize("outcome", ["paused", "aborted"])
def test_an_explicit_pause_wins_over_waiting_on_work(
    client: TestClient, outcome: str
) -> None:
    orch = _headers(client)
    goal = _create_active_auto_goal(client)
    claim = _claim(client, orch)
    assert claim is not None
    _create_task(client, {**orch, GOAL_CYCLE_HEADER: claim["cycle_id"]})
    _finish(
        client,
        orch,
        goal["id"],
        claim["cycle_id"],
        outcome=outcome,
        no_progress=True,
        pause_reason="Stop here",
    )
    after = _goal(client, goal["id"])
    assert (after["state"], after["pause_reason"]) == ("paused", "Stop here")


@pytest.mark.parametrize("linked", [True, False])
def test_only_a_linked_tasks_answer_counts_as_progress(
    client: TestClient, linked: bool
) -> None:
    orch, worker = _headers(client), _headers(client, "worker")
    goal = _create_active_auto_goal(client)
    link = {"goal_id": goal["id"]} if linked else {}
    task_id = _create_task(client, ADMIN, **link)
    held = client.post("/api/tasks/claim", headers=worker, json={}).json()
    asked = client.post(
        f"/api/tasks/{task_id}/ask",
        headers=worker,
        json={
            "attempt": held["attempt"],
            "question": "Which port?",
            "audience": "orchestrator",
        },
    )
    assert asked.status_code == 201, asked.text
    _queue(client, goal["id"], "check")
    claim = _claim(client, orch)
    assert claim is not None
    answered = client.post(
        f"/api/decisions/{asked.json()['id']}/answer",
        headers=orch,
        json={"text": "8080"},
    )
    assert answered.status_code == 200, answered.text
    # The answered task ended meanwhile, so no in-flight work hides the check.
    _sql(client, "UPDATE tasks SET state = 'cancelled' WHERE id = ?", task_id)
    _finish(
        client,
        orch,
        goal["id"],
        claim["cycle_id"],
        outcome="completed",
        no_progress=True,
        had_model_spend=True,
    )
    assert _goal(client, goal["id"])["state"] == ("active" if linked else "paused")


def test_replaying_a_create_leaves_the_goal_alone(client: TestClient) -> None:
    orch = _headers(client)
    goal = _create_active_auto_goal(client)
    keyed = {**orch, "Idempotency-Key": "k1"}
    task_id = _create_task(client, keyed, goal_id=goal["id"])
    _queue(client, goal["id"], f"task:{task_id}:succeeded")
    before = _goal(client, goal["id"])

    assert _create_task(client, keyed, goal_id=goal["id"]) == task_id
    after = _goal(client, goal["id"])
    assert after["version"] == before["version"]
    assert after["pending_assessment"] is True

    _sql(client, "UPDATE goals SET state = 'completed' WHERE id = ?", goal["id"])
    assert _create_task(client, keyed, goal_id=goal["id"]) == task_id


def test_publishing_a_draft_links_its_goal(client: TestClient) -> None:
    orch = _headers(client)
    goal = _create_active_auto_goal(client)
    crit_id = goal["criteria"][0]["id"]

    def publish(key: str, **link) -> dict:
        draft = client.post(
            "/api/task-drafts",
            headers=orch,
            json={
                "project": "demo",
                "title": "Drafted",
                "spec": "do it",
                "acceptance": ["done"],
                **link,
            },
        ).json()
        res = client.post(
            "/api/task-drafts/publish",
            headers=orch,
            json={
                "idempotency_key": key,
                "mode": "partial",
                "drafts": [
                    {"draft_id": draft["id"], "expected_version": draft["version"]}
                ],
            },
        )
        assert res.status_code == 200, res.text
        return res.json()["items"][0]

    done = publish("k1", goal_id=goal["id"], goal_criterion_ids=[crit_id])
    assert done["outcome"] == "published", done
    links = _goal(client, goal["id"])["tasks"]
    assert [(t["task_id"], t["criterion_ids"]) for t in links] == [
        (done["task_id"], [crit_id])
    ]
    assert publish("k2", goal_id="missing")["outcome"] == "rejected"
    assert publish("k3", goal_criterion_ids=[crit_id])["outcome"] == "rejected"
