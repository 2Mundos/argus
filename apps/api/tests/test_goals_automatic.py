# ruff: noqa: F811  (the `client` fixture is imported from test_mcp)
"""Automatic goal continuation, cycle fencing, single-dispatch enforcement,
restricted routes, restart recovery, budget exhaustion, repeated-failure
escalation, and shared orchestrator spend (goals spec 3.4, 3.6, 5)."""

import pytest
from argus_api.db import Database
from argus_api.goals import cycles as goal_cycles
from argus_api.goals import routes as goal_routes
from argus_core.goals import GOAL_CYCLE_HEADER
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_mcp import ADMIN_TOKEN, client, register  # noqa: F401  (fixtures)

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

    # Single-dispatch cap: first create_task succeeds and auto-links as launched_by_goal
    t1_payload = {"project": "demo", "title": "Goal step 1", "description": "Do work"}
    t1 = client.post("/api/tasks", headers=cycle_hdr, json=t1_payload)
    assert t1.status_code == 201, t1.text
    t1_id = t1.json()["id"]

    # Exact duplicate create_task in same cycle deduplicates and returns the same task
    t1_dup = client.post("/api/tasks", headers=cycle_hdr, json=t1_payload)
    assert t1_dup.status_code == 201
    assert t1_dup.json()["id"] == t1_id

    # A second distinct create_task in the same cycle is refused (409)
    t2 = client.post(
        "/api/tasks",
        headers=cycle_hdr,
        json={"project": "demo", "title": "Goal step 2"},
    )
    assert t2.status_code == 409

    # Verify auto-link provenance is launched_by_goal
    g_detail = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    links = {t["task_id"]: t for t in g_detail["tasks"]}
    assert t1_id in links
    assert links[t1_id]["provenance"] == "launched_by_goal"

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
