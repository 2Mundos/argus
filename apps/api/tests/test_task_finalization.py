"""Execution versus follow-up of an attempt (task-finalization.spec.md)."""

import hashlib
import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from api_support import run_on_app
from argus_api.main import app
from argus_api.secrets import MemorySecretStore
from argus_api.tasks.delivery import ForgeSnapshot
from argus_api.tasks.finalization import (
    CHECKPOINT_STALE_S,
    CheckpointResolutionRecord,
    derive,
    workspace_facts,
)
from argus_core.agents import LOST_AFTER_S
from argus_core.delivery import PrState
from fastapi.testclient import TestClient
from test_task_delivery import HEAD, HOST, OWNER, REPO, URL, setup_repository

ADMIN_TOKEN = "test-admin-token-" + "x" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app, headers=ADMIN) as c:
        app.state.secrets = MemorySecretStore()
        yield c


def register(client: TestClient, role: str = "worker") -> dict[str, str]:
    boot = client.post("/api/agents/bootstrap-tokens", json={"role": role}).json()
    res = client.post("/api/agents/register", json={"bootstrap_token": boot["token"]})
    assert res.status_code == 201
    return {"Authorization": f"Bearer {res.json()['token']}"}


def claim(client: TestClient, worker: dict[str, str], **fields: object) -> dict:
    client.post("/api/tasks", json={"project": "demo", "title": "t", **fields})
    res = client.post("/api/tasks/claim", json={}, headers=worker)
    assert res.status_code == 200, res.text
    return res.json()


def report(client, worker, task, attempt, state, detail=None):
    return client.post(
        f"/api/tasks/{task['id']}/attempts/{attempt}/checkpoint",
        json={"state": state, "detail": detail},
        headers=worker,
    )


def fin(client: TestClient, task: dict) -> dict | None:
    return client.get(f"/api/tasks/{task['id']}").json()["finalization"]


async def reopen(task_id: str) -> None:
    # Stands in for review rework, which sends a succeeded task back to `ready`.
    async with app.state.db.write() as tx:
        await tx.conn.execute(
            "UPDATE tasks SET state = 'ready' WHERE id = ?", (task_id,)
        )


def test_execution_then_failed_follow_up_is_not_success(client: TestClient) -> None:
    worker = register(client)
    task = claim(client, worker)
    assert fin(client, task)["step"] == "executing"
    # The claim is still open: a follow-up cannot have started.
    assert report(client, worker, task, 1, "running").status_code == 409

    done = client.post(
        f"/api/tasks/{task['id']}/complete",
        json={"attempt": 1, "result": {"summary": "ok"}},
        headers=worker,
    )
    assert done.status_code == 200, done.text
    f = fin(client, task)
    assert (f["step"], f["claim_end_action"], f["checkpoint"]) == (
        "finished",
        "complete",
        None,
    )
    assert f["execution_s"] is not None

    assert report(client, worker, task, 1, "saved").status_code == 409  # not started
    assert report(client, worker, task, 1, "running").status_code == 204
    assert report(client, worker, task, 1, "running").status_code == 204  # repeat
    f = fin(client, task)
    assert (f["step"], f["checkpoint"]["state"]) == ("finalizing_checkpoint", "running")
    assert f["checkpoint"]["duration_s"] is None

    assert (
        report(client, worker, task, 1, "failed", "env_checkpoint_limit").status_code
        == 204
    )
    f = fin(client, task)
    assert (f["step"], f["checkpoint"]["state"]) == ("finished", "failed")
    assert f["checkpoint"]["detail"] == "env_checkpoint_limit"
    assert f["checkpoint"]["duration_s"] is not None
    # Terminal and fixed: the same report repeats, a different one is refused.
    assert (
        report(client, worker, task, 1, "failed", "env_checkpoint_limit").status_code
        == 204
    )
    assert report(client, worker, task, 1, "saved").status_code == 409
    # The completed attempt's failed step is an audit note, flagged for the next claim.
    events = client.get("/api/events", params={"subject_id": task["id"]}).json()
    noted = [
        e for e in events if e["kind"] == "task.checkpoint_failed_after_completion"
    ]
    assert len(noted) == 1
    assert noted[0]["data"]["attempt"] == 1
    assert noted[0]["data"]["detail"] == "env_checkpoint_limit"
    # The outcome of the attempt is untouched by the follow-up.
    assert client.get(f"/api/tasks/{task['id']}").json()["state"] == "succeeded"
    # An operator retry's claim sees the completed attempt flagged, so its failed step cannot fence.
    run_on_app(client, reopen(task["id"]))
    again = client.post("/api/tasks/claim", json={}, headers=register(client)).json()
    assert [
        (p["checkpoint_state"], p["completed"]) for p in again["prior_workspaces"]
    ] == [("failed", True)]


def test_report_is_fenced_to_the_attempt_and_its_holder(client: TestClient) -> None:
    first = register(client)
    other = register(client)
    task = claim(client, first)
    client.post(f"/api/tasks/{task['id']}/release", json={"reason": "x"})
    assert (
        report(client, other, task, 1, "running").status_code == 409
    )  # not the holder
    assert (
        report(client, first, task, 2, "running").status_code == 404
    )  # no such attempt

    # A newer attempt (another worker) is claimed; the stale report only touches attempt 1.
    second = client.post("/api/tasks/claim", json={}, headers=other)
    assert second.status_code == 200, second.text
    assert second.json()["attempt"] == 2
    assert report(client, first, task, 1, "running").status_code == 204
    assert fin(client, task)["step"] == "executing"  # attempt 2 unaffected
    assert fin(client, task)["checkpoint"] is None


def test_expiry_and_release_give_no_execution_duration(client: TestClient) -> None:
    worker = register(client)
    task = claim(client, worker)
    client.post(f"/api/tasks/{task['id']}/release", json={"reason": "x"})
    f = fin(client, task)
    assert (f["step"], f["claim_end_action"], f["execution_s"]) == (
        "finished",
        "release",
        None,
    )


def test_silent_running_follow_up_is_unknown_not_a_result() -> None:
    now = datetime(2026, 11, 1, tzinfo=UTC)
    started = now - timedelta(seconds=CHECKPOINT_STALE_S)
    row = {
        "attempt": 1,
        "claimed_at": (started - timedelta(hours=1)).isoformat(),
        "claim_ended_at": started.isoformat(),
        "claim_end_action": "fail",
        "checkpoint_state": "running",
        "completed": False,
        "checkpoint_started_at": started.isoformat(),
        "checkpoint_ended_at": None,
        "checkpoint_detail": None,
    }
    assert derive(row, "ready", now).step == "finalizing_checkpoint"
    late = derive(row, "ready", now + timedelta(seconds=1))
    assert (late.step, late.checkpoint.state, late.checkpoint.duration_s) == (
        "unknown",
        "unknown",
        None,
    )
    # An attempt from before the migration has nothing recorded.
    legacy = {**row, "claim_ended_at": None, "checkpoint_state": None}
    assert derive(legacy, "succeeded", now) is None


def test_workspace_owner_and_checkpoint_status(client: TestClient) -> None:
    worker = register(client)
    agent_id = client.get("/api/agents").json()[0]["id"]
    ref = "checkpoint:abc123:" + "f" * 40
    task = claim(client, worker)

    def workspace(headers: dict[str, str] | None = None) -> dict:
        res = client.get(f"/api/tasks/{task['id']}", headers=headers or ADMIN)
        assert res.status_code == 200, res.text
        return res.json()["workspace"]

    assert workspace() == {
        "owner_agent_id": agent_id,
        "owner_node_id": None,
        "owner_status": "live",
        "checkpoint": "unknown",
    }
    client.post(
        f"/api/tasks/{task['id']}/complete",
        json={"attempt": 1, "result": {"summary": "ok"}},
        headers=worker,
    )
    assert workspace()["checkpoint"] == "unknown"  # no checkpoint step recorded
    report(client, worker, task, 1, "running")
    assert workspace()["checkpoint"] == "unknown"
    report(client, worker, task, 1, "saved", ref)
    assert workspace()["checkpoint"] == "available"
    # The worker's own read shows no reference, detail or path-like value.
    body = client.get(f"/api/tasks/{task['id']}", headers=worker).json()["workspace"]
    assert body == {
        "owner_agent_id": agent_id,
        "owner_node_id": None,
        "owner_status": "live",
        "checkpoint": "available",
    }
    assert "checkpoint:" not in str(body) and "/" not in str(body)


def test_workspace_is_null_without_an_attempt(client: TestClient) -> None:
    task = client.post("/api/tasks", json={"project": "demo", "title": "t"}).json()
    assert client.get(f"/api/tasks/{task['id']}").json()["workspace"] is None


NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _attempt_row(**overrides: object) -> dict[str, object]:
    """A newest-attempt row as the join returns it, with a live owner by default."""
    row: dict[str, object] = {
        "agent_id": "agt_1",
        "checkpoint_state": None,
        "owner_state": "active",
        "owner_last_heartbeat_at": NOW.isoformat(),
        "owner_runtime": None,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    ("state", "status"),
    [
        ("saved", "available"),
        ("failed", "unavailable"),
        ("nothing_to_save", "unavailable"),
        ("running", "unknown"),
        (None, "unknown"),
        ("from_a_newer_version", "unknown"),
    ],
)
def test_workspace_facts_maps_checkpoint_state(state: str | None, status: str) -> None:
    facts = workspace_facts(_attempt_row(checkpoint_state=state), NOW)
    assert facts is not None
    assert (facts.owner_agent_id, facts.checkpoint) == ("agt_1", status)
    assert workspace_facts(None, NOW) is None


@pytest.mark.parametrize(
    ("state", "heartbeat", "status"),
    [
        ("active", NOW.isoformat(), "live"),
        ("draining", NOW.isoformat(), "live"),
        ("active", (NOW - timedelta(seconds=LOST_AFTER_S + 1)).isoformat(), "stale"),
        ("active", None, "stale"),
        ("gone", NOW.isoformat(), "ended"),
        ("lost", NOW.isoformat(), "ended"),
        (None, NOW.isoformat(), "unknown"),
        ("from_a_newer_version", NOW.isoformat(), "unknown"),
    ],
)
def test_workspace_facts_maps_owner_status(
    state: str | None, heartbeat: str | None, status: str
) -> None:
    facts = workspace_facts(
        _attempt_row(owner_state=state, owner_last_heartbeat_at=heartbeat), NOW
    )
    assert facts is not None
    assert facts.owner_status == status


def test_workspace_facts_maps_owner_node_id() -> None:
    reported = workspace_facts(
        _attempt_row(owner_runtime=json.dumps({"node_id": "host-a"})), NOW
    )
    assert reported is not None and reported.owner_node_id == "host-a"
    for runtime in (None, "", "not json", json.dumps({}), json.dumps({"node_id": ""})):
        facts = workspace_facts(_attempt_row(owner_runtime=runtime), NOW)
        assert facts is not None and facts.owner_node_id is None


def test_claim_offers_every_earlier_attempts_workspace_owner(
    client: TestClient,
) -> None:
    first = register(client)
    second = register(client)
    task = claim(client, first)
    assert task["prior_workspaces"] == []  # a first attempt has no earlier work
    first_id = client.get(f"/api/tasks/{task['id']}").json()["workspace"][
        "owner_agent_id"
    ]
    assert report(client, first, task, 1, "running").status_code == 409  # still open
    client.post(f"/api/tasks/{task['id']}/release", json={"reason": "x"})
    assert report(client, first, task, 1, "running").status_code == 204
    retry = client.post("/api/tasks/claim", json={}, headers=second).json()
    assert retry["attempt"] == 2
    # Attempt 1's follow-up never finished: the claim says so, not "nothing to save".
    assert retry["prior_workspaces"] == [
        {
            "attempt": 1,
            "owner_agent_id": first_id,
            "owner_node_id": None,
            "owner_status": "live",
            "checkpoint_state": "running",
            "completed": False,
        }
    ]
    assert report(client, first, task, 1, "nothing_to_save").status_code == 204
    # The report that landed after the claim shows on a re-read, for the same attempt.
    reread = client.get(
        f"/api/tasks/{task['id']}/prior-workspaces", params={"attempt": 2}
    )
    assert [p["checkpoint_state"] for p in reread.json()] == ["nothing_to_save"]
    client.post(f"/api/tasks/{task['id']}/release", json={"reason": "x"})
    third = client.post("/api/tasks/claim", json={}, headers=first).json()
    assert third["attempt"] == 3
    assert [
        (p["attempt"], p["checkpoint_state"]) for p in third["prior_workspaces"]
    ] == [(1, "nothing_to_save"), (2, None)]

    # Operator retry resets attempt to 1, but earlier generations stay in prior_workspaces.
    gen1 = claim(client, first, max_attempts=1)
    assert gen1["attempt"] == 1
    assert gen1["prior_workspaces"] == []
    failed = client.post(
        f"/api/tasks/{gen1['id']}/fail",
        json={"attempt": 1, "error": "boom"},
        headers=first,
    )
    assert failed.status_code == 200 and failed.json()["state"] == "failed"
    assert report(client, first, gen1, 1, "running").status_code == 204
    assert (
        report(client, first, gen1, 1, "failed", "env_checkpoint_limit").status_code
        == 204
    )
    retried = client.post(f"/api/tasks/{gen1['id']}/retry")
    assert retried.status_code == 200 and retried.json()["attempt"] == 0

    gen2 = client.post("/api/tasks/claim", json={}, headers=second).json()
    assert gen2["id"] == gen1["id"]
    assert gen2["attempt"] == 1
    assert gen2["prior_workspaces"] == [
        {
            "attempt": 1,
            "owner_agent_id": first_id,
            "owner_node_id": None,
            "owner_status": "live",
            "checkpoint_state": "failed",
            "completed": False,
        }
    ]

    # A second retry generation keeps every earlier attempt-1 row in claim order.
    second_id = client.get(f"/api/tasks/{gen1['id']}").json()["workspace"][
        "owner_agent_id"
    ]
    assert (
        client.post(
            f"/api/tasks/{gen1['id']}/fail",
            json={"attempt": 1, "error": "boom2"},
            headers=second,
        ).status_code
        == 200
    )
    assert report(client, second, gen2, 1, "running").status_code == 204
    assert report(client, second, gen2, 1, "nothing_to_save").status_code == 204
    assert client.post(f"/api/tasks/{gen1['id']}/retry").status_code == 200
    gen3 = client.post("/api/tasks/claim", json={}, headers=first).json()
    assert gen3["attempt"] == 1
    assert [
        (p["attempt"], p["owner_agent_id"], p["checkpoint_state"])
        for p in gen3["prior_workspaces"]
    ] == [(1, first_id, "failed"), (1, second_id, "nothing_to_save")]


def attest(
    client: TestClient,
    task_id: str,
    attempt: int,
    reason: str,
    *,
    headers: dict[str, str] | None = None,
    owner_agent_id: str | None = None,
    override_failed: bool = False,
):
    body: dict[str, object] = {"reason": reason}
    if override_failed:
        body["override_failed"] = True
    if owner_agent_id is not None:
        body["owner_agent_id"] = owner_agent_id
    return client.post(
        f"/api/tasks/{task_id}/attempts/{attempt}/checkpoint/attest",
        json=body,
        headers=headers or ADMIN,
    )


def test_admin_attestation_sets_nothing_to_save_and_audits_and_refuses_unsafe_cases(
    client: TestClient,
) -> None:
    first = register(client)
    second = register(client)
    orchestrator = register(client, "orchestrator")
    task = claim(client, first, max_attempts=3)
    task_id = task["id"]
    first_id = client.get(f"/api/tasks/{task_id}").json()["workspace"]["owner_agent_id"]

    # Refused while claim is open.
    open_res = attest(client, task_id, 1, "legacy ended attempt")
    assert open_res.status_code == 409
    assert open_res.json()["detail"]["code"] == "claim_open"

    # End the claim without any checkpoint report; owner is still live -> refused.
    released = client.post(f"/api/tasks/{task_id}/release", json={"reason": "requeue"})
    assert released.status_code == 200
    assert attest(client, task_id, 1, "x", override_failed=True).status_code == 409
    live_res = attest(client, task_id, 1, "owner still running")
    assert live_res.status_code == 409
    assert live_res.json()["detail"]["code"] == "owner_live"

    # End the owner agent (simulating instance replacement before the fix).
    assert client.post("/api/agents/me/leave", headers=first).status_code == 200

    # Refused for non-admin callers (worker and orchestrator tokens) and blank reason.
    assert attest(client, task_id, 1, "not admin", headers=second).status_code == 403
    assert (
        attest(client, task_id, 1, "not admin", headers=orchestrator).status_code == 403
    )
    assert attest(client, task_id, 1, "   ").status_code == 422

    # Admin attestation succeeds, records actor and reason in audit events, and unblocks rework.
    reason = "verified PR #42 merged and ephemeral instance replaced"
    ok = attest(client, task_id, 1, reason)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["task_id"] == task_id
    assert body["attempt"] == 1
    assert body["owner_agent_id"] == first_id
    assert body["owner_status"] == "ended"
    assert body["checkpoint_state"] == "nothing_to_save"
    assert body["actor"] == "admin:preset"
    assert body["reason"] == reason

    task_read = client.get(f"/api/tasks/{task_id}").json()
    assert task_read["state"] == "ready"
    assert task_read["finalization"]["checkpoint"]["state"] == "nothing_to_save"
    assert "admin:preset" in task_read["finalization"]["checkpoint"]["detail"]

    ev = [
        e
        for e in client.get("/api/events", params={"subject_id": task_id}).json()
        if e["kind"] == "task.checkpoint_attested"
    ]
    assert len(ev) == 1
    assert ev[0]["actor"] == "admin:preset"
    assert ev[0]["data"]["reason"] == reason
    assert ev[0]["data"]["attempt"] == 1
    assert ev[0]["data"]["owner_agent_id"] == first_id
    assert ev[0]["data"]["checkpoint_state"] == "nothing_to_save"

    # Already-recorded state (nothing_to_save) is refused on repeat.
    again = attest(client, task_id, 1, "repeat")
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "checkpoint_already_recorded"

    # Next cross-instance claim sees attempt 1 proven as nothing_to_save.
    rework = client.post("/api/tasks/claim", json={}, headers=second).json()
    assert rework["attempt"] == 2
    assert rework["prior_workspaces"] == [
        {
            "attempt": 1,
            "owner_agent_id": first_id,
            "owner_node_id": None,
            "owner_status": "ended",
            "checkpoint_state": "nothing_to_save",
            "completed": False,
        }
    ]

    # Refused when a prior checkpoint state (running / saved / failed) is already recorded.
    assert (
        client.post(
            f"/api/tasks/{task_id}/fail",
            json={"attempt": 2, "error": "boom"},
            headers=second,
        ).status_code
        == 200
    )
    assert report(client, second, task, 2, "running").status_code == 204
    assert (
        report(
            client, second, task, 2, "failed", "env_checkpoint_store_missing"
        ).status_code
        == 204
    )
    assert client.post("/api/agents/me/leave", headers=second).status_code == 200
    recorded = attest(client, task_id, 2, "cannot override failed")
    assert recorded.status_code == 409
    assert recorded.json()["detail"]["code"] == "checkpoint_already_recorded"

    # `failed` alone is superseded only with the explicit flag; the audit keeps what it replaced.
    done = attest(
        client, task_id, 2, "unpublished commit is on the forge", override_failed=True
    )
    assert done.status_code == 200
    assert done.json()["previous_state"] == "failed"
    audit = [
        e
        for e in client.get(
            "/api/events", params={"subject_id": task_id}, headers=ADMIN
        ).json()
        if e["kind"] == "task.checkpoint_attested" and e["data"]["attempt"] == 2
    ]
    assert audit[0]["data"]["previous_state"] == "failed"
    assert audit[0]["data"]["previous_detail"] == "env_checkpoint_store_missing"
    # A superseded state is nothing_to_save, which the flag does not replace.
    again = attest(client, task_id, 2, "twice", override_failed=True)
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "checkpoint_already_recorded"


RESOLVED_REF = "checkpoint:20261129010203-0123456789ab:" + "a" * 64
MERGE = "b" * 40


def saved_task(client: TestClient, *, pr: bool = True) -> str:
    """An ended attempt whose `saved` checkpoint is recorded, on a task with a PR."""
    setup_repository(client)
    first = register(client)
    task = claim(client, first, max_attempts=3)
    if pr:
        res = client.post(
            f"/api/tasks/{task['id']}/progress",
            json={
                "attempt": 1,
                "message": "PR up",
                "kind": "pr_opened",
                "data": {"number": 12, "url": URL},
            },
            headers=first,
        )
        assert res.status_code in (200, 201), res.text
    fail = client.post(
        f"/api/tasks/{task['id']}/fail",
        json={"attempt": 1, "error": "boom"},
        headers=first,
    )
    assert fail.status_code == 200
    assert report(client, first, task, 1, "running").status_code == 204
    assert report(client, first, task, 1, "saved", RESOLVED_REF).status_code == 204
    beat = client.post(
        "/api/agents/me/heartbeat",
        json={"runtime": {"node_id": "node-1"}},
        headers=first,
    )
    assert beat.status_code == 200, beat.text
    assert client.post("/api/agents/me/leave", headers=first).status_code == 200
    return task["id"]


def observe(
    client: TestClient, snap: ForgeSnapshot, contained: bool | None = True
) -> None:
    """What the forge reports for the task's PR, and whether its head is in the merge."""

    async def snapshot(conn, ref):
        return snap

    async def head_in_merge(conn, ref, head, merge):
        return contained

    checker = client.app.state.pr_checker
    checker.snapshot = snapshot  # ty: ignore[unresolved-attribute]
    checker.head_in_merge = head_in_merge  # ty: ignore[unresolved-attribute]


def merged(**extra: object) -> ForgeSnapshot:
    fields: dict[str, object] = {
        "pr_state": PrState.MERGED,
        "merged_at": datetime(2026, 11, 29, 12, tzinfo=UTC),
        "head_sha": HEAD,
        "merge_sha": MERGE,
        **extra,
    }
    return ForgeSnapshot(**fields)  # ty: ignore[invalid-argument-type]


def record(tid: str, **extra: str) -> dict[str, str]:
    return {
        "checkpoint_id": RESOLVED_REF.split(":")[1],
        "manifest_sha256": RESOLVED_REF.split(":")[2],
        "published_sha": MERGE,
        "node_id": "node-1",
        "task_id": tid,
        "repository_url": f"https://{HOST}/{OWNER}/{REPO}",
        **extra,
    }


def digest_of(rec: dict[str, str]) -> str:
    return hashlib.sha256(
        json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def resolve(client: TestClient, task_id: str, **extra: object):
    return client.post(
        f"/api/tasks/{task_id}/attempts/1/checkpoint/attest",
        json={"reason": "work merged", **extra},
        headers=ADMIN,
    )


def full(tid: str, **record_extra: str) -> dict[str, object]:
    rec = record(tid, **record_extra)
    return {
        "resolved_checkpoint": RESOLVED_REF,
        "published_sha": MERGE,
        "resolution": rec,
        "resolution_digest": digest_of(rec),
    }


def test_resolution_digest_is_the_canonical_json_sha256_the_node_computes() -> None:
    # The same literal is pinned in argus-checkpoint.test.ts (resolutionEvidence).
    rec = CheckpointResolutionRecord(
        checkpoint_id="20261129010203-0123456789ab",
        manifest_sha256="a" * 64,
        published_sha="b" * 40,
        node_id="n",
        task_id="t",
        repository_url="https://h/o/r",
    )
    assert (
        rec.digest()
        == "bb1228e42c913d6bbd34411ceea500b825d0556604a8d5cf414ab980338e779a"
    )


def state_of(client: TestClient, task: dict) -> str:
    finalization = fin(client, task)
    assert finalization is not None and finalization["checkpoint"] is not None
    return finalization["checkpoint"]["state"]


def refusal(res) -> str:
    assert res.status_code == 409, res.text
    return res.json()["detail"]["code"]


def test_saved_checkpoint_is_resolved_only_by_forge_and_node_evidence(
    client: TestClient,
) -> None:
    task_id = saved_task(client)
    observe(client, merged())
    task = {"id": task_id}
    good = full(task_id)

    # A reason or flag alone never replaces a saved state.
    assert refusal(resolve(client, task_id)) == "checkpoint_already_recorded"
    assert (
        refusal(resolve(client, task_id, override_failed=True))
        == "checkpoint_already_recorded"
    )
    # Pieces of a resolution are refused, never defaulted.
    for part in ("resolution", "resolution_digest", "published_sha"):
        partial = {k: v for k, v in good.items() if k != part}
        assert refusal(resolve(client, task_id, **partial)) == "resolution_incomplete"
    assert (
        refusal(resolve(client, task_id, published_sha=MERGE))
        == "resolution_incomplete"
    )
    other = "checkpoint:20261129010203-0123456789ab:" + "c" * 64
    assert (
        refusal(resolve(client, task_id, **{**good, "resolved_checkpoint": other}))
        == "checkpoint_ref_mismatch"
    )
    assert (
        resolve(client, task_id, **{**good, "resolved_checkpoint": "garbage"})
    ).status_code == 422
    # The node record must name this checkpoint, commit and task, and its digest hold.
    for wrong in (
        record(task_id, manifest_sha256="d" * 64),
        record(task_id, published_sha="e" * 40),
        record(task_id, task_id="other"),
    ):
        bad = {**good, "resolution": wrong, "resolution_digest": digest_of(wrong)}
        assert refusal(resolve(client, task_id, **bad)) == "resolution_record_mismatch"
    elsewhere = record(task_id, repository_url="https://example.com/o/r")
    bad = {**good, "resolution": elsewhere, "resolution_digest": digest_of(elsewhere)}
    assert refusal(resolve(client, task_id, **bad)) == "resolution_record_mismatch"
    assert (
        refusal(resolve(client, task_id, **{**good, "resolution_digest": "0" * 64}))
        == "resolution_digest_mismatch"
    )
    assert state_of(client, task) == "saved"

    ok = resolve(client, task_id, **good)
    assert ok.status_code == 200, ok.text
    assert ok.json()["checkpoint_state"] == "nothing_to_save"
    assert ok.json()["previous_state"] == "saved"
    assert ok.json()["published_sha"] == MERGE
    [event] = [
        e
        for e in client.get(
            "/api/events", params={"subject_id": task_id}, headers=ADMIN
        ).json()
        if e["kind"] == "task.checkpoint_resolved"
    ]
    assert event["actor"] == "admin:preset"
    data = event["data"]
    assert data["reason"] == "work merged"
    assert data["previous_state"] == "saved"
    assert data["previous_detail"] == RESOLVED_REF
    assert data["resolved_checkpoint"] == RESOLVED_REF
    assert data["evidence_source"] == "forge_snapshot"
    assert data["forge_merge_sha"] == MERGE
    assert data["forge_merged_at"].startswith("2026-11-29T12:00:00")
    assert data["resolution_digest"] == good["resolution_digest"]
    # A resolution is not replaced, by the same or a different published commit.
    assert refusal(resolve(client, task_id, **good)) == "checkpoint_not_saved"
    again = full(task_id, published_sha="e" * 40)
    assert (
        refusal(resolve(client, task_id, **{**again, "published_sha": "e" * 40}))
        == "checkpoint_not_saved"
    )
    assert state_of(client, task) == "nothing_to_save"


@pytest.mark.parametrize(
    ("contained", "want"),
    [(False, "head_not_in_publication"), (None, "head_not_in_publication")],
)
def test_resolution_needs_the_forge_to_confirm_the_head_is_in_the_merge(
    client: TestClient, contained: bool | None, want: str
) -> None:
    task_id = saved_task(client)
    observe(client, merged(), contained)
    assert refusal(resolve(client, task_id, **full(task_id))) == want
    assert state_of(client, {"id": task_id}) == "saved"
    observe(client, merged(), True)
    assert resolve(client, task_id, **full(task_id)).status_code == 200


def test_resolution_record_must_name_the_node_that_saved_the_checkpoint(
    client: TestClient,
) -> None:
    task_id = saved_task(client)
    observe(client, merged())
    # A record with its own consistent digest still names a node the owner never reported.
    assert (
        refusal(resolve(client, task_id, **full(task_id, node_id="node-2")))
        == "checkpoint_node_mismatch"
    )
    assert state_of(client, {"id": task_id}) == "saved"


def test_a_caller_flag_or_digest_alone_never_resolves(client: TestClient) -> None:
    task_id = saved_task(client)
    observe(client, merged())
    good = full(task_id)
    for body in (
        {"override_failed": True},
        {"resolution_digest": good["resolution_digest"]},
        {"resolved_checkpoint": RESOLVED_REF, "published_sha": MERGE},
        {"published_sha": MERGE, "resolution_digest": good["resolution_digest"]},
    ):
        assert refusal(resolve(client, task_id, **body)) in (
            "checkpoint_already_recorded",
            "resolution_incomplete",
        )
    assert state_of(client, {"id": task_id}) == "saved"


@pytest.mark.parametrize(
    ("body", "want"),
    [
        ({"status": "behind"}, True),
        ({"status": "identical"}, True),
        ({"status": "ahead"}, False),
        ({"status": "diverged"}, False),
        ({"total_commits": 0, "commits": []}, True),
        ({"total_commits": 2}, False),
        ({"status": "weird"}, None),
        ({}, None),
    ],
)
async def test_checker_reads_head_containment_from_the_forge_compare(
    body: dict, want: bool | None
) -> None:
    import httpx2 as httpx
    from argus_api.tasks.delivery import PrChecker, PrRef

    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json=body)

    class Secrets:
        def get(self, name):
            return {"token": "dummy-token", "version": 1}

    checker = PrChecker(Secrets(), httpx.MockTransport(handler))  # ty: ignore[invalid-argument-type]

    async def login(conn, ref):
        return ("bot", "dummy-token")

    checker.login = login  # ty: ignore[invalid-assignment]
    ref = PrRef(HOST, OWNER, REPO, 12)
    assert await checker.head_in_merge(None, ref, HEAD, MERGE) is want  # ty: ignore[invalid-argument-type]
    assert paths[0].endswith(f"/compare/{MERGE}...{HEAD}")


@pytest.mark.parametrize(
    ("snap", "want"),
    [
        (ForgeSnapshot(PrState.UNKNOWN, None), "publication_unproven"),
        (ForgeSnapshot(PrState.OPEN, None, head_sha=HEAD), "publication_unproven"),
        (merged(merge_sha=None), "publication_unproven"),
        (merged(merged_at=None), "publication_unproven"),
        (merged(merge_sha="f" * 40), "publication_mismatch"),
        (merged(head_sha=None), "head_not_recorded"),
    ],
)
def test_resolution_fails_closed_without_a_merged_forge_observation(
    client: TestClient, snap: ForgeSnapshot, want: str
) -> None:
    task_id = saved_task(client)
    observe(client, snap)
    assert refusal(resolve(client, task_id, **full(task_id))) == want
    assert state_of(client, {"id": task_id}) == "saved"


def test_resolution_without_a_task_pull_request_or_saved_state_is_refused(
    client: TestClient,
) -> None:
    no_pr = saved_task(client, pr=False)
    observe(client, merged())
    assert refusal(resolve(client, no_pr, **full(no_pr))) == "publication_unproven"
    assert state_of(client, {"id": no_pr}) == "saved"
    # Unpublished work: an attempt with no saved checkpoint has nothing to resolve.
    worker = register(client)
    task = claim(client, worker)
    client.post(
        f"/api/tasks/{task['id']}/progress",
        json={
            "attempt": 1,
            "message": "PR up",
            "kind": "pr_opened",
            "data": {"number": 12, "url": URL},
        },
        headers=worker,
    )
    assert (
        client.post(
            f"/api/tasks/{task['id']}/fail",
            json={"attempt": 1, "error": "x"},
            headers=worker,
        ).status_code
        == 200
    )
    assert client.post("/api/agents/me/leave", headers=worker).status_code == 200
    assert refusal(resolve(client, task["id"], **full(task["id"]))) == (
        "checkpoint_not_saved"
    )


@pytest.mark.parametrize(
    ("reason", "refused", "recorded"),
    [
        ("env_workspace_prior_unavailable", True, "nothing_to_save"),
        ("env_workspace_prior_unverified", True, "nothing_to_save"),
        ("env_workspace_prior_unavailable", False, None),
        ("env_workspace_invalid", True, None),
    ],
)
def test_block_records_a_fence_refusal_as_nothing_to_save(
    client: TestClient, reason: str, refused: bool, recorded: str | None
) -> None:
    worker = register(client)
    task = claim(client, worker)
    # A report while the claim is open is refused and records nothing: the 409 a worker
    # that reports before blocking logs is harmless, the block below is the record.
    early = report(client, worker, task, 1, "running")
    assert early.status_code == 409
    assert early.json()["detail"]["code"] == "claim_open"
    res = client.post(
        f"/api/tasks/{task['id']}/block",
        json={"attempt": 1, "reason": reason, "workspace_refused": refused},
        headers=worker,
    )
    assert res.status_code == 200, res.text
    checkpoint = fin(client, task)["checkpoint"]
    assert (checkpoint or {}).get("state") == recorded
    if recorded:
        assert checkpoint["detail"].startswith(reason)
        # A report that follows (an older worker's, or a retry) changes nothing.
        assert report(client, worker, task, 1, "running").status_code == 204
        assert report(client, worker, task, 1, "nothing_to_save").status_code == 204
        assert fin(client, task)["checkpoint"]["state"] == "nothing_to_save"
