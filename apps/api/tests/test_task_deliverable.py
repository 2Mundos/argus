"""Task deliverable (docs/specs/task-deliverable.spec.md): the creation rules, the
completion gate, the forge-read accept gate and editing. The forge is a mock transport."""

import asyncio
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx
import pytest
from argus_api import model_policy
from argus_api.db import Database
from argus_api.main import app
from argus_api.tasks import independent_review as indep
from argus_api.tasks import pr_binding, service
from argus_api.tasks.continuation import upsert_artifact
from argus_api.tasks.delivery import LIST_CAP, LIST_PAGES
from argus_core.continuation import (
    ArtifactKind,
    ArtifactState,
    ContinuationArtifact,
    ContinuationProvenance,
)
from argus_core.delivery import DeliveryReconciliation
from argus_core.settings import IndependentReviewSetting
from argus_core.tasks import CODE_DELIVERABLES, Deliverable, TaskCreate, TaskResult
from fastapi.testclient import TestClient
from test_mcp import ADMIN_TOKEN
from test_task_delivery import (
    BASE,
    HEAD,
    HOST,
    OWNER,
    REPO,
    SOON,
    URL,
    forge,
    full_forge,
    open_pr,
    setup_repository,
)

PROJECT_REPOSITORY_URL = f"https://{HOST}/{OWNER}/{REPO}"

CAPS = ["repository:write"]
LEVELS = [d.value for d in Deliverable]


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}) as c:
        setup_repository(c)
        yield c


def worker(client: TestClient) -> dict[str, str]:
    boot = client.post("/api/agents/bootstrap-tokens", json={"role": "worker"}).json()
    res = client.post(
        "/api/agents/register",
        json={"bootstrap_token": boot["token"], "capabilities": CAPS},
    )
    assert res.status_code == 201, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def create(client: TestClient, level: str, **extra):
    body = {
        "project": "demo",
        "title": f"deliver {level}",
        "deliverable": level,
        "required_capabilities": CAPS if level in CODE_DELIVERABLES else [],
        "review": "orchestrator" if level in ("pr_green", "pr_merged") else "none",
        **extra,
    }
    return client.post("/api/tasks", json=body)


def claim(client: TestClient, w: dict[str, str]) -> dict:
    res = client.post("/api/tasks/claim", json={"capabilities": CAPS}, headers=w)
    assert res.status_code == 200, res.text
    return res.json()


def complete(client: TestClient, w: dict[str, str], task: dict, **result):
    return client.post(
        f"/api/tasks/{task['id']}/complete",
        json={"attempt": task["attempt"], "result": {"summary": "done", **result}},
        headers=w,
    )


def code(res: httpx.Response) -> str:
    return res.json()["detail"]["code"]


def state(client: TestClient, task_id: str) -> str:
    return client.get(f"/api/tasks/{task_id}").json()["state"]


# -- the evidence each level asks for ----------------------------------------------


def pr_opened(client: TestClient, w: dict[str, str], t: dict) -> dict:
    res = client.post(
        f"/api/tasks/{t['id']}/progress",
        json={
            "attempt": t["attempt"],
            "message": "PR up",
            "kind": "pr_opened",
            "data": {"number": 12, "url": URL},
        },
        headers=w,
    )
    assert res.status_code in (200, 201), res.text
    # The report read the forge, which no test has mocked yet: do not keep that failure.
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    return {}


def branch(client: TestClient, w: dict[str, str], t: dict) -> dict:
    res = client.post(
        f"/api/tasks/{t['id']}/observations",
        json={
            "attempt": t["attempt"],
            "artifacts": [{"kind": "branch", "ref": "feat", "state": "open"}],
        },
        headers=w,
    )
    assert res.status_code == 200, res.text
    return {}


def knowledge(client: TestClient, w: dict[str, str], t: dict) -> dict:
    res = client.post(
        "/api/knowledge/pages",
        json={"project": "demo", "title": "Learned", "body": "b", "reason": "r"},
        headers=w,
    )
    assert res.status_code in (200, 201), res.text
    return {}


def subtask(client: TestClient, w: dict[str, str], t: dict) -> dict:
    res = client.post(
        "/api/tasks", json={"title": "part", "parent_id": t["id"]}, headers=w
    )
    assert res.status_code == 201, res.text
    return {}


def artifact(client: TestClient, w: dict[str, str], t: dict) -> dict:
    res = client.post(
        f"/api/tasks/{t['id']}/artifacts",
        params={"attempt": t["attempt"], "name": "report.md"},
        content=b"# hi",
        headers={**w, "Content-Type": "text/markdown"},
    )
    assert res.status_code == 201, res.text
    return {"artifacts": [res.json()["id"]]}


EVIDENCE: dict[str, Callable[[TestClient, dict[str, str], dict], dict]] = {
    "response": lambda c, w, t: {},
    "knowledge": knowledge,
    "artifact": artifact,
    "subtasks": subtask,
    "branch": branch,
    "pr_open": pr_opened,
    "pr_green": pr_opened,
    "pr_merged": pr_opened,
}


# -- creation -----------------------------------------------------------------------


@pytest.mark.parametrize("level", LEVELS)
def test_creation_asks_for_the_capabilities_the_level_implies(
    client: TestClient, level: str
) -> None:
    res = create(client, level, required_capabilities=[])
    if level not in CODE_DELIVERABLES:
        assert res.status_code == 201, res.text
        assert res.json()["deliverable"] == level
        return
    assert (res.status_code, code(res)) == (422, "deliverable_capability")
    client.put("/api/projects/bare", json={"name": "Bare", "description": "d"})
    res = create(client, level, project="bare")
    assert (res.status_code, code(res)) == (422, "deliverable_repository")
    res = create(client, level)
    assert res.status_code == 201, res.text
    assert res.json()["deliverable"] == level


def test_branch_deliverable_accepts_a_project_record_without_pool_map(
    client: TestClient,
) -> None:
    # `setup_repository` maps only `demo` on the pool; this project is proven by record.
    slug = "recordonly"
    assert (
        client.put(
            f"/api/projects/{slug}",
            json={"name": "Record only", "repository_url": PROJECT_REPOSITORY_URL},
        ).status_code
        == 200
    )
    res = create(client, "branch", project=slug)
    assert res.status_code == 201, res.text
    assert res.json()["project"] == slug
    assert res.json()["deliverable"] == "branch"


async def test_routine_templates_and_drafts_share_the_creation_rules(
    db: Database,
) -> None:
    async with db.read() as conn:
        with pytest.raises(service.ValidationFailedError) as err:
            await service.check_create(
                conn,
                TaskCreate(
                    project="demo",
                    title="t",
                    deliverable=Deliverable.PR_OPEN,
                    required_capabilities=CAPS,
                ),
            )
    assert err.value.code == "deliverable_repository"  # no pool names a repository


# -- completion ---------------------------------------------------------------------


@pytest.mark.parametrize("level", LEVELS)
def test_completion_needs_the_evidence_of_the_level(
    client: TestClient, level: str
) -> None:
    w = worker(client)
    task_id = create(client, level).json()["id"]
    claimed = claim(client, w)
    if level != "response":
        refused = complete(client, w, claimed)
        assert (refused.status_code, code(refused)) == (422, "deliverable_missing")
        # The claim survives: the worker fixes the gap in the same attempt.
        assert state(client, task_id) == "claimed"
    result = EVIDENCE[level](client, w, claimed)
    res = complete(client, w, claimed, **result)
    assert res.status_code == 200, res.text
    # A PR or branch with no structured checklist already waits in review; green or
    # merged is the forge's word, so those say why they wait.
    assert res.json()["state"] == (
        "in_review" if level in CODE_DELIVERABLES else "succeeded"
    )
    [done] = [
        e
        for e in client.get("/api/events", params={"subject_id": task_id}).json()
        if e["kind"] == "task.complete"
    ]
    assert ("deliverable_pending" in done["data"]) == (
        level in ("pr_green", "pr_merged")
    )


def test_a_knowledge_task_needs_the_workers_own_page_and_names_the_command(
    client: TestClient,
) -> None:
    w, other = worker(client), worker(client)
    create(client, "knowledge")
    claimed = claim(client, w)
    # A page by another agent is not this worker's evidence.
    knowledge(client, other, claimed)
    refused = complete(client, w, claimed)
    assert (refused.status_code, code(refused)) == (422, "deliverable_missing")
    assert "argus-task knowledge write" in refused.json()["detail"]["message"]
    knowledge(client, w, claimed)
    assert complete(client, w, claimed).status_code == 200


def test_an_earlier_attempts_artifact_counts_only_when_the_result_names_it(
    client: TestClient,
) -> None:
    w = worker(client)
    create(client, "artifact")
    first = claim(client, w)
    [earlier] = artifact(client, w, first)["artifacts"]
    res = client.post(
        f"/api/tasks/{first['id']}/fail",
        json={"attempt": first["attempt"], "error": "gone", "reason": "session_lost"},
        headers=w,
    )
    assert res.status_code == 200, res.text
    second = claim(client, w)
    assert (second["id"], second["attempt"]) == (first["id"], first["attempt"] + 1)

    refused = complete(client, w, second)
    assert (refused.status_code, code(refused)) == (422, "deliverable_missing")
    done = complete(client, w, second, artifacts=[earlier])
    assert done.status_code == 200, done.text
    assert done.json()["result"]["artifacts"] == [earlier]


def test_a_branch_task_is_not_met_by_a_closed_branch(client: TestClient) -> None:
    w = worker(client)
    create(client, "branch")
    claimed = claim(client, w)
    res = client.post(
        f"/api/tasks/{claimed['id']}/observations",
        json={
            "attempt": claimed["attempt"],
            "artifacts": [{"kind": "branch", "ref": "feat", "state": "closed"}],
        },
        headers=w,
    )
    assert res.status_code == 200, res.text
    assert code(complete(client, w, claimed)) == "deliverable_missing"


# -- accept -------------------------------------------------------------------------


def merged_pr() -> dict:
    """Merged after the task the test creates: `delivery.implausible` rejects a PR
    that predates its task, so the fixture cannot be a fixed past date."""
    return open_pr(merged=True, state="closed", created_at=SOON, merged_at=SOON)


CI_OK = [{"context": "ci", "status": "success"}]
CI_RED = [{"context": "ci", "status": "failure"}]
CLOSED = {
    "state": "closed",
    "merged": False,
    "head": {"sha": HEAD, "ref": "feat"},
    "base": {"sha": BASE, "ref": "main"},
}


def in_review(client: TestClient, level: str) -> tuple[str, str]:
    w = worker(client)
    task_id = create(client, level).json()["id"]
    claimed = claim(client, w)
    pr_opened(client, w, claimed)
    assert complete(client, w, claimed).json()["state"] == "in_review"
    [decision] = client.get("/api/decisions", params={"subject_id": task_id}).json()[
        "items"
    ]
    return task_id, decision["id"]


# (level, forge pull body, commit statuses, accept result)
ACCEPTS = [
    ("pr_green", open_pr(), CI_OK, "ok"),
    ("pr_green", merged_pr(), [], "ok"),
    ("pr_green", open_pr(), CI_RED, "deliverable_unmet"),
    ("pr_green", open_pr(), [], "deliverable_unverified"),
    ("pr_green", CLOSED, CI_OK, "deliverable_unmet"),
    ("pr_merged", merged_pr(), [], "ok"),
    ("pr_merged", open_pr(), CI_OK, "deliverable_unmet"),
    ("pr_merged", CLOSED, [], "deliverable_unmet"),
]


@pytest.mark.parametrize(("level", "pull", "statuses", "outcome"), ACCEPTS)
@pytest.mark.parametrize("batch", [False, True])
def test_accepting_reads_the_forge_and_fails_closed(
    client: TestClient,
    level: str,
    pull: dict,
    statuses: list,
    outcome: str,
    batch: bool,
) -> None:
    task_id, decision_id = in_review(client, level)
    forge(client, full_forge(pull, statuses=statuses))
    answer = {"choice": "accept", "text": ""}
    if batch:
        res = client.post(
            "/api/decisions/answers",
            json={"answers": [{"decision_id": decision_id, **answer}]},
        )
        assert res.status_code == 200, res.text
        [item] = res.json()["results"]
        got = "ok" if item["ok"] else item["error"]["code"]
    else:
        res = client.post(f"/api/decisions/{decision_id}/answer", json=answer)
        got = "ok" if res.status_code == 200 else code(res)
    assert got == outcome
    assert state(client, task_id) == ("succeeded" if outcome == "ok" else "in_review")


AUTO_MERGE = "/api/settings/delivery.auto_merge"


@pytest.mark.parametrize(
    ("pull", "outcome"),
    [
        (merged_pr(), "succeeded"),
        (open_pr(), "claimed"),
        (CLOSED, "claimed"),
        (None, "claimed"),  # the forge cannot be read
    ],
)
def test_auto_merge_succeeds_only_with_the_merged_pr(
    client: TestClient, pull: dict | None, outcome: str
) -> None:
    assert client.put(AUTO_MERGE, json={"value": True}).status_code == 200
    w = worker(client)
    task_id = create(
        client, "pr_merged", review="none", acceptance=["it is merged"]
    ).json()["id"]
    claimed = claim(client, w)
    assert claimed["auto_merge"] is True
    item = claimed["continuation"]["checklist"][0]["id"]
    pr_opened(client, w, claimed)
    forge(
        client,
        full_forge(pull, statuses=CI_OK)
        if pull is not None
        else (lambda request: httpx.Response(500)),
    )
    res = complete(
        client,
        w,
        claimed,
        checklist=[{"id": item, "status": "done", "evidence": "PR #12 merged"}],
    )
    if outcome == "succeeded":
        assert res.status_code == 200, res.text
        assert res.json()["state"] == "succeeded"
    else:
        # Refused, and the worker keeps its claim to merge and complete again.
        assert (res.status_code, code(res)) == (422, "deliverable_missing")
        advice = res.json()["detail"]["details"][0]
        assert ("merge the pull request" if pull else "could not confirm") in advice
    assert state(client, task_id) == outcome


def test_auto_merge_follows_the_project_override_and_off_keeps_the_review_path(
    client: TestClient,
) -> None:
    w = worker(client)
    create(client, "pr_merged")
    claimed = claim(client, w)
    assert claimed["auto_merge"] is False  # default off: unchanged behaviour
    assert claimed["acceptance_enabled"] is True  # review.acceptance default
    pr_opened(client, w, claimed)
    forge(client, full_forge(merged_pr(), statuses=[]))
    assert complete(client, w, claimed).json()["state"] == "in_review"

    assert client.put(AUTO_MERGE, json={"value": True}).status_code == 200
    off = f"/api/projects/demo/settings/{AUTO_MERGE.rsplit('/', 1)[1]}"
    assert client.put(off, json={"value": False}).status_code == 200
    create(client, "pr_merged")
    assert claim(client, w)["auto_merge"] is False  # project beats global
    assert client.delete(off).status_code == 200
    create(client, "pr_merged")
    assert claim(client, w)["auto_merge"] is True


ACCEPTANCE = "/api/settings/review.acceptance"


@pytest.mark.parametrize(
    ("level", "pull", "statuses", "outcome"),
    [
        ("pr_open", None, None, "succeeded"),
        ("pr_green", open_pr(), CI_OK, "succeeded"),
        ("pr_green", merged_pr(), [], "succeeded"),
        ("pr_green", open_pr(), CI_RED, "claimed"),
        ("pr_green", open_pr(), [], "claimed"),
        ("pr_merged", merged_pr(), [], "succeeded"),
        ("pr_merged", open_pr(), CI_OK, "claimed"),
    ],
)
def test_with_acceptance_off_no_task_waits_in_review(
    client: TestClient, level: str, pull: dict | None, statuses: list, outcome: str
) -> None:
    assert client.put(ACCEPTANCE, json={"value": False}).status_code == 200
    w = worker(client)
    # A review mode and an unstructured PR would hold it in review with acceptance on.
    task_id = create(client, level, review="human").json()["id"]
    claimed = claim(client, w)
    pr_opened(client, w, claimed)
    if pull is not None:
        forge(client, full_forge(pull, statuses=statuses))
    res = complete(client, w, claimed)
    if outcome == "claimed":
        assert (res.status_code, code(res)) == (422, "deliverable_missing")
    else:
        assert res.status_code == 200, res.text
    assert state(client, task_id) == outcome
    assert (
        client.get("/api/decisions", params={"subject_id": task_id}).json()["items"]
        == []
    )


def test_acceptance_follows_the_project_override(client: TestClient) -> None:
    w = worker(client)
    assert client.put(ACCEPTANCE, json={"value": False}).status_code == 200
    on = f"/api/projects/demo/settings/{ACCEPTANCE.rsplit('/', 1)[1]}"
    assert client.put(on, json={"value": True}).status_code == 200
    create(client, "pr_open")
    claimed = claim(client, w)
    pr_opened(client, w, claimed)
    assert complete(client, w, claimed).json()["state"] == "in_review"  # on for demo
    assert client.delete(on).status_code == 200
    create(client, "pr_open")
    claimed = claim(client, w)
    pr_opened(client, w, claimed)
    assert complete(client, w, claimed).json()["state"] == "succeeded"  # inherits off


def test_an_unreachable_forge_never_closes_the_task(client: TestClient) -> None:
    task_id, decision_id = in_review(client, "pr_merged")
    forge(client, lambda request: httpx.Response(500))
    res = client.post(
        f"/api/decisions/{decision_id}/answer", json={"choice": "accept", "text": ""}
    )
    assert (res.status_code, code(res)) == (409, "deliverable_unverified")
    assert state(client, task_id) == "in_review"


def test_rejecting_is_never_gated(client: TestClient) -> None:
    task_id, decision_id = in_review(client, "pr_merged")
    forge(client, lambda request: httpx.Response(500))
    res = client.post(
        f"/api/decisions/{decision_id}/answer", json={"choice": "reject", "text": "no"}
    )
    assert res.status_code == 200, res.text
    assert state(client, task_id) != "in_review"


async def test_an_independent_approval_does_not_close_a_forge_gated_task(
    db: Database,
) -> None:
    """The approval used to auto-accept a task with no review and no open items."""
    setting = IndependentReviewSetting(mode="different_model", max_rounds=3)
    policy = model_policy.validate(
        {"harness": {"claude": ["a"]}, "implementation": {"claude": ["a"]}}
    )
    states = {}
    for level in ("response", "pr_merged"):
        async with db.write() as tx:
            task = await service.create_task(
                tx, TaskCreate(project="demo", title=level), "human:test"
            )
            await tx.conn.execute(
                "UPDATE tasks SET state = 'in_review', deliverable = ? WHERE id = ?",
                (level, task.id),
            )
            child = {"id": "child", "parent_id": task.id, "input": "{}"}
            await indep.on_review_child_complete(
                tx,
                child,  # ty: ignore[invalid-argument-type]
                TaskResult(summary="ok", data={"verdict": "approve", "findings": []}),
                setting=setting,
                policy=policy,
                actor="agent:reviewer",
            )
        async with db.read() as conn:
            states[level] = (await service.get_task(conn, task.id)).state.value
    assert states == {"response": "succeeded", "pr_merged": "in_review"}


# -- editing ------------------------------------------------------------------------


def edit(client: TestClient, task_id: str, **changes) -> httpx.Response:
    task = client.get(f"/api/tasks/{task_id}").json()
    return client.patch(
        f"/api/tasks/{task_id}",
        json={"expected_version": task["version"], "changes": changes},
    )


def test_editing_keeps_the_creation_rules(client: TestClient) -> None:
    task_id = create(client, "pr_open").json()["id"]
    res = edit(client, task_id, required_capabilities=[])
    assert (res.status_code, code(res)) == (422, "deliverable_capability")
    res = edit(client, task_id, deliverable="response")
    assert res.status_code == 200, res.text
    assert res.json()["deliverable"] == "response"
    assert edit(client, task_id, required_capabilities=[]).status_code == 200
    res = edit(client, task_id, deliverable="pr_merged")
    assert (res.status_code, code(res)) == (422, "deliverable_capability")


def test_lowering_the_deliverable_in_review_unblocks_the_accept(
    client: TestClient,
) -> None:
    task_id, decision_id = in_review(client, "pr_green")
    forge(client, full_forge(open_pr(), statuses=[]))
    accept = {"choice": "accept", "text": ""}
    res = client.post(f"/api/decisions/{decision_id}/answer", json=accept)
    assert code(res) == "deliverable_unverified"
    assert edit(client, task_id, deliverable="pr_open").status_code == 200
    res = client.post(f"/api/decisions/{decision_id}/answer", json=accept)
    assert res.status_code == 200, res.text
    assert state(client, task_id) == "succeeded"


# -- binding an unreported pull request (3.7) ----------------------------------------

REPOSITORY = "https://git.example.test/team/argus"
OTHER = "c" * 40


def bind(client: TestClient, task_id: str, **body) -> httpx.Response:
    body = {
        "repository": REPOSITORY,
        "number": 12,
        "head_sha": HEAD,
        "reason": "worker opened #12 but never reported it",
        **body,
    }
    return client.post(f"/api/tasks/{task_id}/reconcile-pr", json=body)


def bindings(client: TestClient, task_id: str) -> list[dict]:
    events = client.get("/api/events", params={"subject_id": task_id}).json()
    return [e for e in events if e["kind"] == "task.pr_reconciled"]


def watched_forge(client: TestClient, pull: dict, statuses=None) -> list[str]:
    """Serve a fresh forge (no cached read) and record each read, failing if the
    write lock is held."""
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    reads: list[str] = []
    serve = full_forge(pull, statuses=statuses)
    db: Database = client.app.state.db  # ty: ignore[unresolved-attribute]

    def handler(request: httpx.Request) -> httpx.Response:
        assert not db.writing(), "forge read inside a write transaction"
        reads.append(request.url.path)
        return serve(request)

    forge(client, handler)
    return reads


def failed_for_missing_pr(client: TestClient) -> str:
    """The cdd08585 case: the PR exists but the attempt failed without reporting it."""
    w = worker(client)
    task_id = create(client, "pr_green", max_attempts=1).json()["id"]
    claimed = claim(client, w)
    assert code(complete(client, w, claimed)) == "deliverable_missing"
    res = client.post(
        f"/api/tasks/{task_id}/fail",
        json={"attempt": claimed["attempt"], "error": "deliverable_missing"},
        headers=w,
    )
    assert res.status_code == 200, res.text
    assert state(client, task_id) == "failed"
    return task_id


def test_binding_a_failed_task_records_evidence_and_keeps_it_failed(
    client: TestClient,
) -> None:
    task_id = failed_for_missing_pr(client)
    reads = watched_forge(client, open_pr(), statuses=CI_OK)
    res = bind(client, task_id)
    assert res.status_code == 200, res.text
    assert reads, "the binding reads the forge"
    task = res.json()
    assert (task["state"], task["failures"]) == ("failed", 1)
    [pr] = [a for a in task["continuation"]["artifacts"] if a["kind"] == "pr"]
    assert (pr["ref"], pr["url"], pr["head_sha"]) == ("12", URL, HEAD)
    assert (pr["state"], pr["provenance"]) == ("open", "orchestrator")
    [event] = bindings(client, task_id)
    assert event["actor"] == "admin:preset"
    assert event["data"] == {
        "reason": "worker opened #12 but never reported it",
        "repository": REPOSITORY,
        "number": 12,
        "url": URL,
        "head_sha": HEAD,
        "pr_state": "open",
        "task_state": "failed",
        "revision": task["continuation"]["revision"],
        "base_ref": "main",
        "follow_up_of": None,
        "previous_head_sha": None,
    }
    assert (
        client.get("/api/decisions", params={"subject_id": task_id}).json()["items"]
        == []
    )

    # The existing retry is the way on; the next attempt meets the gate without
    # reporting the PR again, and the accept still reads the forge.
    assert client.post(f"/api/tasks/{task_id}/retry").status_code == 200
    w = worker(client)
    claimed = claim(client, w)
    assert claimed["id"] == task_id
    assert complete(client, w, claimed).json()["state"] == "in_review"
    [decision] = client.get("/api/decisions", params={"subject_id": task_id}).json()[
        "items"
    ]
    accept = {"choice": "accept", "text": ""}
    watched_forge(client, open_pr(), statuses=[])
    res = client.post(f"/api/decisions/{decision['id']}/answer", json=accept)
    assert code(res) == "deliverable_unverified"
    watched_forge(client, open_pr(), statuses=CI_OK)
    res = client.post(f"/api/decisions/{decision['id']}/answer", json=accept)
    assert res.status_code == 200, res.text
    assert state(client, task_id) == "succeeded"


def test_binding_is_idempotent_and_refuses_another_head(client: TestClient) -> None:
    task_id = failed_for_missing_pr(client)
    watched_forge(client, open_pr())
    first = bind(client, task_id)
    assert first.status_code == 200, first.text
    reads = watched_forge(client, open_pr())
    again = bind(client, task_id, reason="replayed")
    assert again.status_code == 200, again.text
    assert again.json()["continuation"] == first.json()["continuation"]
    assert reads == [], "a replay does not read the forge"
    watched_forge(client, open_pr(head={"sha": OTHER, "ref": "feat"}))
    res = bind(client, task_id, head_sha=OTHER)
    assert (res.status_code, code(res)) == (409, "pr_already_bound")
    assert len(bindings(client, task_id)) == 1


@pytest.mark.parametrize(
    ("body", "pull", "outcome"),
    [
        ({"head_sha": OTHER}, open_pr(), (409, "pr_stale_head")),
        ({}, None, (409, "pr_unverified")),  # unreadable forge
        (
            {"repository": "https://git.example.test/team/other"},
            open_pr(),
            (422, "pr_wrong_repository"),
        ),
        (
            {"repository": "https://evil.example/team/argus"},
            open_pr(),
            (422, "pr_wrong_repository"),
        ),
    ],
)
def test_binding_fails_closed(
    client: TestClient, body: dict, pull: dict | None, outcome: tuple[int, str]
) -> None:
    task_id = failed_for_missing_pr(client)
    reads: list[str] = []
    if pull is None:
        forge(client, lambda request: httpx.Response(500))
    else:
        reads = watched_forge(client, pull)
    before = client.get(f"/api/tasks/{task_id}").json()
    res = bind(client, task_id, **body)
    assert (res.status_code, code(res)) == outcome
    if outcome[1] == "pr_wrong_repository":
        assert reads == [], "no credential goes to a repository from input"
    after = client.get(f"/api/tasks/{task_id}").json()
    assert after["continuation"] == before["continuation"]
    assert after["state"] == "failed"
    assert bindings(client, task_id) == []


def test_binding_a_pending_deliverable_keeps_the_closure_gate(
    client: TestClient,
) -> None:
    """A pr_green task with no review lands in_review as deliverable_pending; the
    binding neither decides nor waives the exact-head check."""
    w = worker(client)
    task_id = create(client, "pr_green", review="none").json()["id"]
    claimed = claim(client, w)
    pr_opened(client, w, claimed)
    assert complete(client, w, claimed).json()["state"] == "in_review"
    [decision] = client.get("/api/decisions", params={"subject_id": task_id}).json()[
        "items"
    ]
    watched_forge(client, open_pr(), statuses=[])
    res = bind(client, task_id)
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "in_review"
    assert bindings(client, task_id)[0]["data"]["task_state"] == "in_review"
    accept = {"choice": "accept", "text": ""}
    res = client.post(f"/api/decisions/{decision['id']}/answer", json=accept)
    assert code(res) == "deliverable_unverified"
    assert state(client, task_id) == "in_review"


@pytest.mark.parametrize("terminal", ["succeeded", "cancelled"])
def test_binding_never_resurrects_a_terminal_task(
    client: TestClient, terminal: str
) -> None:
    task_id = create(client, "pr_green").json()["id"]
    db: Database = client.app.state.db  # ty: ignore[unresolved-attribute]

    async def force() -> None:
        async with db.write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = ? WHERE id = ?", (terminal, task_id)
            )

    assert client.portal is not None
    client.portal.call(force)
    watched_forge(client, merged_pr())
    res = bind(client, task_id)
    assert res.status_code == 200, res.text
    assert res.json()["state"] == terminal
    assert bindings(client, task_id)[0]["data"]["pr_state"] == "merged"


def test_binding_needs_a_manager(client: TestClient) -> None:
    task_id = create(client, "pr_green").json()["id"]
    res = client.post(
        f"/api/tasks/{task_id}/reconcile-pr",
        json={"repository": REPOSITORY, "number": 12, "head_sha": HEAD, "reason": "r"},
        headers=worker(client),
    )
    assert res.status_code == 403


# -- a follow-up task updating an existing pull request (3.7) --------------------------

OLD = SOON  # created after the original task, before any follow-up
ADVANCED = "d" * 40


def delivered_original(client: TestClient) -> str:
    """An earlier task that owns PR #12, which then predates any task made after it."""
    original = failed_for_missing_pr(client)
    watched_forge(client, open_pr(created_at=OLD))
    assert bind(client, original).status_code == 200
    return original


def follow_up_task(client: TestClient) -> str:
    """A task created after the PR, as the forge's clock sees it."""
    task_id = create(client, "pr_green").json()["id"]
    db: Database = client.app.state.db  # ty: ignore[unresolved-attribute]

    async def later() -> None:
        async with db.write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET created_at = ? WHERE id = ?",
                ("2099-01-01T00:00:00+00:00", task_id),
            )

    assert client.portal is not None
    client.portal.call(later)
    return task_id


def delivery_of(client: TestClient, task_id: str) -> dict | None:
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    return client.get(f"/api/tasks/{task_id}/delivery").json()


def test_a_declared_follow_up_makes_the_older_pr_its_delivery(
    client: TestClient,
) -> None:
    original = delivered_original(client)
    task_id = follow_up_task(client)
    watched_forge(client, open_pr(created_at=OLD), statuses=CI_OK)
    # Bound without a declared follow-up, the PR still predates the task.
    assert bind(client, task_id).status_code == 200
    assert delivery_of(client, task_id) is None
    # Another task's binding is a different PR identity: the declaration is refused.
    unrelated = follow_up_task(client)
    res = bind(client, unrelated, follow_up_of=task_id)
    assert (res.status_code, code(res)) == (422, "follow_up_original")

    other = follow_up_task(client)
    res = bind(client, other, follow_up_of=original)
    assert res.status_code == 200, res.text
    seen = delivery_of(client, other)
    assert seen is not None and seen["pr"] == URL
    [event] = bindings(client, other)
    assert event["data"]["follow_up_of"] == original
    assert event["data"]["base_ref"] == "main"
    # The unrelated binding and the original stay as they were.
    assert delivery_of(client, task_id) is None
    assert delivery_of(client, unrelated) is None


def test_a_follow_up_head_advance_is_compare_and_set(client: TestClient) -> None:
    original = delivered_original(client)
    task_id = follow_up_task(client)
    watched_forge(client, open_pr(created_at=OLD))
    assert bind(client, task_id, follow_up_of=original).status_code == 200
    advanced = open_pr(created_at=OLD, head={"sha": ADVANCED, "ref": "feat"})
    watched_forge(client, advanced)
    move = {"head_sha": ADVANCED, "follow_up_of": original}
    # No expected head, or a stale one, or an unauthorized caller, moves nothing.
    res = bind(client, task_id, **move)
    assert (res.status_code, code(res)) == (409, "pr_already_bound")
    res = bind(client, task_id, **move, expected_head_sha=OTHER)
    assert (res.status_code, code(res)) == (409, "pr_stale_binding")
    res = client.post(
        f"/api/tasks/{task_id}/reconcile-pr",
        json={
            "repository": REPOSITORY,
            "number": 12,
            "reason": "r",
            **move,
            "expected_head_sha": HEAD,
        },
        headers=worker(client),
    )
    assert res.status_code == 403
    # The relationship cannot change while advancing.
    res = bind(client, task_id, head_sha=ADVANCED, expected_head_sha=HEAD)
    assert (res.status_code, code(res)) == (409, "pr_already_bound")
    assert len(bindings(client, task_id)) == 1
    # The forge must show the new head.
    watched_forge(client, open_pr(created_at=OLD))
    res = bind(client, task_id, **move, expected_head_sha=HEAD)
    assert (res.status_code, code(res)) == (409, "pr_stale_head")

    watched_forge(client, advanced)
    res = bind(client, task_id, **move, expected_head_sha=HEAD)
    assert res.status_code == 200, res.text
    by_head = {e["data"]["head_sha"]: e for e in bindings(client, task_id)}
    first, second = by_head[HEAD], by_head[ADVANCED]
    assert second["data"]["previous_head_sha"] == HEAD
    assert second["data"]["head_sha"] == ADVANCED
    assert first["data"]["head_sha"] == HEAD, "the history is kept"
    assert delivery_of(client, task_id)["head"]["sha"] == ADVANCED  # ty: ignore[not-subscriptable]
    # A replay changes nothing; a head moved on the forge since is not delivered.
    assert bind(client, task_id, **move, expected_head_sha=HEAD).status_code == 200
    assert len(bindings(client, task_id)) == 2
    watched_forge(client, open_pr(created_at=OLD, head={"sha": OTHER, "ref": "feat"}))
    assert delivery_of(client, task_id) is None


def test_a_follow_up_never_waives_a_merge_before_the_task(client: TestClient) -> None:
    original = delivered_original(client)
    task_id = follow_up_task(client)
    watched_forge(client, open_pr(created_at=OLD))
    assert bind(client, task_id, follow_up_of=original).status_code == 200
    merged = open_pr(state="closed", merged=True, created_at=OLD, merged_at=OLD)
    watched_forge(client, merged)
    assert delivery_of(client, task_id) is None


# -- a failed task whose bound PR merged goes to review (3.8) -------------------------
#
# Modelled on task 1a7c140b: its COMPLETE was refused `deliverable_missing` (the
# channel then failed the attempt as `channel_error`), while its PR #154 was open and
# later merged. Every value below is a fixture on a temporary database and a fake forge.

INCIDENT_PR = 154
INCIDENT_URL = "https://git.example.test/team/argus/pulls/154"
INCIDENT_HEAD = "632b610e18d3b6db6b060af595f67982df3da7e3"
INCIDENT_MERGE = "91f45bb40feaabe06f43739d0e8ff3700dd1fdcc"
INCIDENT_BRANCH = "argus/task-1a7c140b"
INCIDENT_AT = SOON
CHECKLIST = ["the repository preflight names its cause"]
REFUSED = (
    "The worker's reply could not be delivered (422 deliverable_missing): "
    "the deliverable pr_merged needs a pull request"
)


def pr_154(**extra) -> dict:
    return {
        "state": "closed",
        "merged": True,
        "created_at": INCIDENT_AT,
        "merged_at": INCIDENT_AT,
        "merge_commit_sha": INCIDENT_MERGE,
        "head": {"sha": INCIDENT_HEAD, "ref": INCIDENT_BRANCH},
        "base": {"sha": BASE, "ref": "main"},
        **extra,
    }


def incident_forge(
    client: TestClient, pull: dict | None, on_read: Callable[[], None] = lambda: None
) -> list[str]:
    """Serve PR #154 fresh (no cached read), recording each read and failing if it
    happens inside the reader's own write. `None` is a forge that does not know the PR."""
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    db: Database = client.app.state.db  # ty: ignore[unresolved-attribute]
    serve = full_forge(pull or {})
    reads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        on_read()
        assert not db.writing(), "forge read inside a write transaction"
        reads.append(request.url.path)
        if pull is None:
            return httpx.Response(404, json={"message": "not found"})
        if request.url.path.endswith(f"/pulls/{INCIDENT_PR}"):
            return httpx.Response(200, json=pull)
        return serve(request)

    forge(client, handler)
    return reads


def failed_like_1a7c140b(client: TestClient, *, reason: str = "channel_error") -> str:
    w = worker(client)
    task_id = create(client, "pr_merged", max_attempts=1, acceptance=CHECKLIST).json()[
        "id"
    ]
    claimed = claim(client, w)
    res = client.post(
        f"/api/tasks/{task_id}/progress",
        json={
            "attempt": claimed["attempt"],
            "message": "pushed",
            "kind": "commit_created",
            "data": {"branch": INCIDENT_BRANCH, "sha": INCIDENT_HEAD},
        },
        headers=w,
    )
    assert res.status_code in (200, 201), res.text
    # Prose is not evidence: a summary that says the PR merged meets no gate.
    refused = complete(client, w, claimed, summary=f"Merged in {INCIDENT_URL}.")
    assert (refused.status_code, code(refused)) == (422, "deliverable_missing")
    res = client.post(
        f"/api/tasks/{task_id}/fail",
        json={"attempt": claimed["attempt"], "error": REFUSED, "reason": reason},
        headers=w,
    )
    assert res.status_code == 200, res.text
    assert state(client, task_id) == "failed"
    return task_id


def events(client: TestClient, task_id: str, kind: str) -> list[dict]:
    found = client.get("/api/events", params={"subject_id": task_id}).json()
    return [e for e in found if e["kind"] == kind]


def failure_event(client: TestClient, task_id: str) -> dict:
    return [
        e
        for e in client.get("/api/events", params={"subject_id": task_id}).json()
        if e["data"].get("to") == "failed"
    ][-1]


def bind_154(client: TestClient, task_id: str) -> None:
    incident_forge(client, pr_154())
    res = bind(
        client,
        task_id,
        number=INCIDENT_PR,
        head_sha=INCIDENT_HEAD,
        reason="the worker opened #154 but never reported it",
    )
    assert res.status_code == 200, res.text


def reconcile(client: TestClient, task_id: str, **body) -> httpx.Response:
    task = client.get(f"/api/tasks/{task_id}").json()
    body = {
        "repository": REPOSITORY,
        "number": INCIDENT_PR,
        "head_sha": INCIDENT_HEAD,
        "attempt": task["attempt"],
        "failure_event_id": failure_event(client, task_id)["id"],
        "reason": "PR #154 merged at its head; review the delivery",
        **body,
    }
    return client.post(f"/api/tasks/{task_id}/reconcile-delivery", json=body)


def test_incident_1a7c140b_binding_alone_leaves_no_way_to_review(
    client: TestClient,
) -> None:
    """The gap: the merged PR is bound and the delivery shows it, but the task stays
    failed with nothing to accept; only a rerun (`retry`) moved it on."""
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    task = client.get(f"/api/tasks/{task_id}").json()
    assert (task["state"], task["failures"]) == ("failed", 1)
    incident_forge(client, pr_154())
    seen = client.get(f"/api/tasks/{task_id}/delivery").json()
    assert (seen["pr"], seen["pr_state"]) == (INCIDENT_URL, "merged")
    assert seen["accept_blocked"] == "not_in_review"
    assert seen["accept_decision_id"] is None
    assert seen["checklist"]["pending"] == 1
    assert (
        client.get("/api/decisions", params={"subject_id": task_id}).json()["items"]
        == []
    )


def test_prose_naming_a_merged_pr_is_not_evidence(client: TestClient) -> None:
    """The summary and progress name #154 and the forge shows it merged, but nothing
    bound it: the reconciliation refuses before reading the forge."""
    task_id = failed_like_1a7c140b(client)
    reads = incident_forge(client, pr_154())
    res = reconcile(client, task_id)
    assert (res.status_code, code(res)) == (409, "pr_not_bound")
    assert reads == []
    assert state(client, task_id) == "failed"


def test_reconciling_a_merged_delivery_opens_review_and_keeps_every_gate(
    client: TestClient,
) -> None:
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    before = client.get(f"/api/tasks/{task_id}").json()
    failed = failure_event(client, task_id)
    attempts = client.get(f"/api/tasks/{task_id}/attempts").json()
    reads = incident_forge(client, pr_154())
    res = reconcile(client, task_id)
    assert res.status_code == 200, res.text
    assert reads, "the reconciliation reads the forge"
    task = res.json()
    assert task["state"] == "in_review"
    # The failure history stays: attempt, failures, error, the fail event, the
    # attempt records; the checklist is exactly as it was.
    for key in ("attempt", "failures", "error", "continuation"):
        assert task[key] == before[key], key
    assert failure_event(client, task_id) == failed
    assert client.get(f"/api/tasks/{task_id}/attempts").json() == attempts
    [event] = events(client, task_id, "task.delivery_reconciled")
    [decision] = client.get("/api/decisions", params={"subject_id": task_id}).json()[
        "items"
    ]
    assert event["actor"] == "admin:preset"
    assert event["data"] == {
        "from": "failed",
        "to": "in_review",
        "attempt": before["attempt"],
        "failures": 1,
        "decision_id": decision["id"],
        "reason": "PR #154 merged at its head; review the delivery",
        "failure_event_id": failed["id"],
        "failure_reason": "channel_error",
        "failure_class": "deliverable_missing",
        "repository": REPOSITORY,
        "number": INCIDENT_PR,
        "url": INCIDENT_URL,
        "head_sha": INCIDENT_HEAD,
        "head_ref": INCIDENT_BRANCH,
        "merge_sha": INCIDENT_MERGE,
        "merged_at": INCIDENT_AT.replace("Z", "+00:00"),
        "revision": before["continuation"]["revision"],
    }
    assert events(client, task_id, "task.retried") == []
    assert (decision["kind"], decision["audience"]) == ("review", "orchestrator")
    # Merged is not accepted: the delivery still says the checklist is pending and
    # the task waits for the decision.
    seen = client.get(f"/api/tasks/{task_id}/delivery").json()
    assert seen["accept_blocked"] == "checklist_pending"
    assert seen["checklist"]["pending"] == 1
    res = client.post(
        f"/api/decisions/{decision['id']}/answer",
        json={"choice": "accept", "text": ""},
        headers=worker(client),
    )
    assert res.status_code == 403
    assert state(client, task_id) == "in_review"
    # The accept still reads the forge, at the bound PR.
    incident_forge(client, None)
    res = client.post(
        f"/api/decisions/{decision['id']}/answer",
        json={"choice": "accept", "text": ""},
    )
    assert (res.status_code, code(res)) == (409, "deliverable_unverified")
    assert state(client, task_id) == "in_review"


def test_reconciling_twice_is_one_transition(client: TestClient) -> None:
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    incident_forge(client, pr_154())
    first = reconcile(client, task_id)
    assert first.status_code == 200, first.text
    reads = incident_forge(client, pr_154())
    body = {
        "repository": REPOSITORY,
        "number": INCIDENT_PR,
        "head_sha": INCIDENT_HEAD,
        "attempt": first.json()["attempt"],
        "failure_event_id": failure_event(client, task_id)["id"],
        "reason": "replayed",
    }
    again = client.post(f"/api/tasks/{task_id}/reconcile-delivery", json=body)
    assert again.status_code == 200, again.text
    assert again.json() == first.json()
    assert reads == [], "a replay does not read the forge"
    assert len(events(client, task_id, "task.delivery_reconciled")) == 1
    assert (
        len(
            client.get("/api/decisions", params={"subject_id": task_id}).json()["items"]
        )
        == 1
    )


def test_concurrent_reconciliations_make_one_transition(client: TestClient) -> None:
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    incident_forge(client, pr_154())
    task = client.get(f"/api/tasks/{task_id}").json()
    body = DeliveryReconciliation(
        repository=REPOSITORY,
        number=INCIDENT_PR,
        head_sha=INCIDENT_HEAD,
        attempt=task["attempt"],
        failure_event_id=failure_event(client, task_id)["id"],
        reason="race",
    )
    app_state = client.app.state  # ty: ignore[unresolved-attribute]

    async def race() -> list:
        return await asyncio.gather(
            *(
                pr_binding.reconcile_delivery(
                    app_state.db, app_state.pr_checker, task_id, body, actor
                )
                for actor in ("orchestrator:a", "orchestrator:b")
            )
        )

    assert client.portal is not None
    results = client.portal.call(race)
    assert [t.state.value for t in results] == ["in_review", "in_review"]
    assert len(events(client, task_id, "task.delivery_reconciled")) == 1
    assert (
        len(
            client.get("/api/decisions", params={"subject_id": task_id}).json()["items"]
        )
        == 1
    )


def test_a_forge_read_while_another_request_writes_is_not_inside_a_write(
    client: TestClient,
) -> None:
    """The forge guard is per request: a reconciliation reads the forge while another
    request holds the write lock (what made the concurrency test above flaky)."""
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    app_state = client.app.state  # ty: ignore[unresolved-attribute]
    db: Database = app_state.db

    read = asyncio.Event()
    incident_forge(client, pr_154(), on_read=read.set)
    task = client.get(f"/api/tasks/{task_id}").json()
    body = DeliveryReconciliation(
        repository=REPOSITORY,
        number=INCIDENT_PR,
        head_sha=INCIDENT_HEAD,
        attempt=task["attempt"],
        failure_event_id=failure_event(client, task_id)["id"],
        reason="race",
    )

    async def interleaved() -> str:
        async with db.write():  # another request's write stays open during the read
            reconcile = asyncio.create_task(
                pr_binding.reconcile_delivery(
                    db, app_state.pr_checker, task_id, body, "orchestrator:a"
                )
            )
            await read.wait()
        return (await reconcile).state.value

    assert client.portal is not None
    assert client.portal.call(interleaved) == "in_review"


@pytest.mark.parametrize(
    ("body", "pull", "outcome"),
    [
        (
            {"repository": "https://git.example.test/team/other"},
            pr_154(),
            (422, "pr_wrong_repository"),
        ),
        ({"head_sha": "c" * 40}, pr_154(), (409, "pr_stale_head")),
        (
            {},
            pr_154(head={"sha": INCIDENT_HEAD, "ref": "someone-else"}),
            (409, "pr_branch_mismatch"),
        ),
        ({"attempt": 7}, pr_154(), (409, "stale_failure")),
        ({"failure_event_id": 1}, pr_154(), (409, "stale_failure")),
        (
            {},
            pr_154(state="open", merged=False, merged_at=None),
            (409, "pr_not_merged"),
        ),
        ({}, pr_154(merge_commit_sha=None), (409, "pr_unverified")),
        ({}, None, (409, "pr_unverified")),
    ],
)
def test_reconciling_fails_closed(
    client: TestClient, body: dict, pull: dict | None, outcome: tuple[int, str]
) -> None:
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    before = client.get(f"/api/tasks/{task_id}").json()
    incident_forge(client, pull)
    res = reconcile(client, task_id, **body)
    assert (res.status_code, code(res)) == outcome
    after = client.get(f"/api/tasks/{task_id}").json()
    # The read's `pr_gate` follows the forge, which the test just replaced.
    assert {**after, "pr_gate": None} == {**before, "pr_gate": None}
    assert events(client, task_id, "task.delivery_reconciled") == []


def test_reconciling_refuses_a_second_pull_request(client: TestClient) -> None:
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    watched_forge(client, merged_pr())
    assert bind(client, task_id).status_code == 200  # PR #12 bound as well
    incident_forge(client, pr_154())
    res = reconcile(client, task_id)
    assert (res.status_code, code(res)) == (409, "pr_ambiguous")
    assert state(client, task_id) == "failed"


def test_reconciling_needs_a_manager(client: TestClient) -> None:
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    res = client.post(
        f"/api/tasks/{task_id}/reconcile-delivery",
        json={
            "repository": REPOSITORY,
            "number": INCIDENT_PR,
            "head_sha": INCIDENT_HEAD,
            "attempt": 1,
            "failure_event_id": failure_event(client, task_id)["id"],
            "reason": "r",
        },
        headers=worker(client),
    )
    assert res.status_code == 403
    assert state(client, task_id) == "failed"


def test_reconciling_only_takes_a_deliverable_missing_failure(
    client: TestClient,
) -> None:
    """Another failure (here the worker's own FAIL text) is not the gap this closes,
    even when it quotes the refusal."""
    task_id = failed_like_1a7c140b(client, reason="worker_fail")
    bind_154(client, task_id)
    incident_forge(client, pr_154())
    res = reconcile(client, task_id)
    assert (res.status_code, code(res)) == (409, "failure_not_deliverable_missing")
    assert state(client, task_id) == "failed"


@pytest.mark.parametrize("other", ["succeeded", "cancelled", "ready"])
def test_reconciling_leaves_other_states_alone(client: TestClient, other: str) -> None:
    task_id = failed_like_1a7c140b(client)
    bind_154(client, task_id)
    failed_id = failure_event(client, task_id)["id"]
    db: Database = client.app.state.db  # ty: ignore[unresolved-attribute]

    async def force() -> None:
        async with db.write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = ? WHERE id = ?", (other, task_id)
            )

    assert client.portal is not None
    client.portal.call(force)
    incident_forge(client, pr_154())
    res = reconcile(client, task_id, failure_event_id=failed_id)
    assert (res.status_code, code(res)) == (409, "task_not_failed")
    assert state(client, task_id) == other
    assert events(client, task_id, "task.delivery_reconciled") == []


# -- the automatic binding before a completion is refused (3.4) ----------------------

OTHER_REPO_URL = f"https://{HOST}/team/other/pulls/12"


def pushed(client: TestClient, w: dict[str, str], t: dict, sha: str) -> None:
    res = client.post(
        f"/api/tasks/{t['id']}/progress",
        json={
            "attempt": t["attempt"],
            "message": "pushed",
            "kind": "commit_created",
            "data": {"branch": f"argus/task-{t['id'][:8]}", "sha": sha},
        },
        headers=w,
    )
    assert res.status_code in (200, 201), res.text


# (summary, head pushed by the attempt, the repository's recent pulls as
#  (number, head ref (None: task branch), pull) or None for an unreadable list, outcome)
ON_BRANCH = [(12, None, open_pr())]
# Gitea once the head branch is deleted: `head.ref` is `refs/pull/<n>/head` and the
# branch is only `head.label` (task da371c5d); from a fork it is not the task's.
GONE, GONE_FORK = "gone", "gone-fork"
SEARCHES = [
    ("Opened it.", None, [(12, GONE, merged_pr())], "bound"),
    ("Opened it.", None, [(12, GONE_FORK, merged_pr())], "zero"),
    ("Opened it, no link.", None, ON_BRANCH, "bound"),  # found by branch alone
    (f"Opened {URL}", None, ON_BRANCH, "bound"),
    ("Opened it.", HEAD, [(12, "feat", open_pr())], "bound"),  # by a pushed head
    ("Opened it.", None, [(12, None, merged_pr())], "bound"),
    ("Opened it.", None, [(12, None, open_pr()), (44, None, open_pr())], "ambiguous"),
    ("Opened it.", None, [], "zero"),
    ("Opened it.", None, [(12, "feat", open_pr())], "zero"),  # another branch
    (
        "Opened it.",
        None,
        [(12, "argus/task-deadbeef", open_pr())],
        "zero",
    ),  # another task
    (f"Opened {OTHER_REPO_URL}", None, [], "zero"),  # naming another repository
    ("Opened it.", OTHER, ON_BRANCH, "moved head"),
    ("Opened it.", None, [(12, None, CLOSED)], "closed"),
    ("Opened it.", None, None, "unreadable list"),
]


@pytest.mark.parametrize(("summary", "pushed_head", "pulls", "outcome"), SEARCHES)
def test_completion_binds_the_one_pr_of_the_attempt_or_refuses(
    client: TestClient,
    summary: str,
    pushed_head: str | None,
    pulls: list[tuple[int, str | None, dict]] | None,
    outcome: str,
) -> None:
    w = worker(client)
    task_id = create(client, "pr_green").json()["id"]
    claimed = claim(client, w)
    if pushed_head:
        pushed(client, w, claimed, pushed_head)
    branch_name = f"argus/task-{task_id[:8]}"
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    db: Database = client.app.state.db  # ty: ignore[unresolved-attribute]
    reads: list[str] = []
    serve = full_forge(ON_BRANCH[0][2], statuses=CI_OK)

    def listed(number: int, ref: str | None, pull: dict) -> dict:
        if ref not in (GONE, GONE_FORK):
            head = {**pull["head"], "ref": ref or branch_name}
            return {**pull, "number": number, "head": head}
        head = {**pull["head"], "ref": f"refs/pull/{number}/head", "label": branch_name}
        head["repo_id"] = 9 if ref == GONE_FORK else 7
        return {
            **pull,
            "number": number,
            "head": head,
            "base": {**pull["base"], "repo_id": 7},
        }

    listing = [listed(number, ref, pull) for number, ref, pull in pulls or []]

    def handler(request: httpx.Request) -> httpx.Response:
        assert not db.writing(), "forge read inside a write transaction"
        reads.append(request.url.path)
        if request.url.path.endswith("/pulls"):
            return (
                httpx.Response(200, json=listing)
                if pulls is not None
                else (httpx.Response(500))
            )
        return serve(request)

    forge(client, handler)
    res = complete(client, w, claimed, summary=summary)
    # One read finds the PR: the list of the project's repository, nothing per PR.
    assert reads == [f"/api/v1/repos/{OWNER}/{REPO}/pulls"]
    if outcome != "bound":
        assert (res.status_code, code(res)) == (422, "deliverable_missing")
        message = res.json()["detail"]["details"][0]
        assert f"searched {PROJECT_REPOSITORY_URL} for a pull request from" in message
        assert branch_name in message
        assert ("could not be completed" in message) is (outcome == "unreadable list")
        assert ("More than one" in message) is (outcome == "ambiguous")
        assert state(client, task_id) == "claimed"
        assert bindings(client, task_id) == []
        return
    assert res.status_code == 200, res.text
    task = res.json()
    assert task["state"] == "in_review"
    [pr] = [a for a in task["continuation"]["artifacts"] if a["kind"] == "pr"]
    assert (pr["ref"], pr["head_sha"], pr["provenance"]) == ("12", HEAD, "argus_event")
    [event] = bindings(client, task_id)
    assert event["data"]["source"] == "completion"
    assert event["data"]["repository"] == REPOSITORY
    # The bind is evidence only: the forge still decides the accept.
    [decision] = client.get("/api/decisions", params={"subject_id": task_id}).json()[
        "items"
    ]
    if pulls[0][2]["state"] == "open":
        watched_forge(client, open_pr(), statuses=[])
        accept = {"choice": "accept", "text": ""}
        got = client.post(f"/api/decisions/{decision['id']}/answer", json=accept)
        assert code(got) == "deliverable_unverified"
    # An explicit binding of the same PR and head is a no-op, not a conflict.
    reads = watched_forge(client, open_pr())
    again = bind(client, task_id)
    assert again.status_code == 200, again.text
    assert reads == []
    assert len(bindings(client, task_id)) == 1


def test_completion_finds_the_attempts_pr_behind_a_full_page_of_newer_ones(
    client: TestClient,
) -> None:
    """2Mundos/argus #255: the attempt's merged PR sat behind 50 newer PRs, so the
    one-page list never saw it. The list pages on, newest first, until it reaches PRs
    created before the task, and reads no further."""
    w = worker(client)
    task_id = create(client, "pr_open").json()["id"]
    claimed = claim(client, w)
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    newer, older = "2999-01-01T00:00:00Z", "2000-01-01T00:00:00Z"

    def pull(number: int, ref: str, created: str, **extra) -> dict:
        return {
            **open_pr(**extra),
            "number": number,
            "created_at": created,
            "head": {"sha": HEAD if ref.startswith("argus/") else OTHER, "ref": ref},
        }

    # GitHub's list shape for a merged PR: no `merged` flag, only `merged_at`.
    ours = pull(255, f"argus/task-{task_id[:8]}", newer, state="closed")
    del ours["merged"]
    ours["merged_at"] = "2999-01-01T00:00:00Z"
    pages = {
        "1": [pull(300 - n, f"feat-{n}", newer) for n in range(LIST_CAP)],
        "2": [ours, *(pull(200 - n, f"old-{n}", older) for n in range(LIST_CAP - 1))],
    }
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/pulls"), request.url.path
        asked.append(request.url.params["page"])
        return httpx.Response(200, json=pages.get(request.url.params["page"], []))

    forge(client, handler)
    res = complete(client, w, claimed)
    assert res.status_code == 200, res.text
    assert asked == ["1", "2"]
    [pr] = [a for a in res.json()["continuation"]["artifacts"] if a["kind"] == "pr"]
    assert (pr["ref"], pr["state"], pr["head_sha"]) == ("255", "merged", HEAD)
    [event] = bindings(client, task_id)
    assert (event["data"]["number"], event["data"]["pr_state"]) == (255, "merged")


def test_a_list_not_read_in_full_binds_nothing(client: TestClient) -> None:
    """Full pages up to the page cap that never reach a PR older than the task: the
    task's PR could be on an unread page, so the search says it is incomplete."""
    w = worker(client)
    task_id = create(client, "pr_open").json()["id"]
    claimed = claim(client, w)
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    full = [{**open_pr(), "number": n + 1} for n in range(LIST_CAP)]  # dates unknown
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["page"])
        return httpx.Response(200, json=full)

    forge(client, handler)
    res = complete(client, w, claimed)
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    assert "could not be completed" in res.json()["detail"]["details"][0]
    assert asked == [str(p) for p in range(1, LIST_PAGES + 1)]
    assert state(client, task_id) == "claimed"


def test_a_worker_report_of_the_bound_pr_leaves_the_binding() -> None:
    def pr(provenance: ContinuationProvenance, minute: int, **extra):
        return ContinuationArtifact(
            kind=ArtifactKind.PR,
            ref="12",
            state=ArtifactState.OPEN,
            provenance=provenance,
            observed_at=datetime(2026, 11, 4, 10, minute, tzinfo=UTC),
            **extra,
        )

    bound = pr(ContinuationProvenance.ARGUS, 0, head_sha=HEAD)
    report = pr(ContinuationProvenance.WORKER, 1, url=URL)
    assert upsert_artifact([bound], report) == [bound]
    moved = pr(ContinuationProvenance.WORKER, 2, head_sha=OTHER)
    assert upsert_artifact([bound], moved)[0].provenance is (
        ContinuationProvenance.WORKER
    )


# -- review disposition and accepted deviation (3.10) ------------------------------


def checklist(client: TestClient, task_id: str) -> list[str]:
    body = client.get(f"/api/tasks/{task_id}/continuation").json()
    return [i["status"] for i in body["checklist"]]


def unproven_artifact(client: TestClient, **extra) -> tuple[str, dict]:
    """An artifact task completed with two acceptance items left without evidence."""
    w = worker(client)
    task_id = create(client, "artifact", acceptance=["a", "b"], **extra).json()["id"]
    claimed = claim(client, w)
    res = complete(client, w, claimed, **artifact(client, w, claimed))
    assert res.status_code == 200, res.text
    return task_id, res.json()


def test_an_orchestrator_accept_never_closes_over_unproven_criteria(
    client: TestClient,
) -> None:
    task_id, done = unproven_artifact(client, review="orchestrator")
    assert done["state"] == "in_review" and done["review_disposition"] is None
    [decision] = client.get("/api/decisions", params={"subject_id": task_id}).json()[
        "items"
    ]
    assert decision["options"] == ["accept", "accept_with_deviation", "reject"]
    answer = f"/api/decisions/{decision['id']}/answer"
    refused = client.post(answer, json={"choice": "accept", "text": ""})
    assert (refused.status_code, code(refused)) == (409, "acceptance_unmet")
    no_reason = client.post(
        answer, json={"choice": "accept_with_deviation", "text": " "}
    )
    assert (no_reason.status_code, code(no_reason)) == (
        422,
        "deviation_reason_required",
    )
    assert state(client, task_id) == "in_review"
    assert checklist(client, task_id) == ["pending", "pending"]

    ok = client.post(
        answer,
        json={
            "choice": "accept_with_deviation",
            "text": "owner (admin) accepted: b is out of scope",
        },
    )
    assert ok.status_code == 200, ok.text
    task = client.get(f"/api/tasks/{task_id}").json()
    assert task["state"] == "succeeded"
    got = task["review_disposition"]
    assert (got["outcome"], len(got["unmet"]), got["reason"]) == (
        "accepted_with_deviation",
        2,
        "owner (admin) accepted: b is out of scope",
    )
    assert checklist(client, task_id) == [
        "verification_missing",
        "verification_missing",
    ]


def test_acceptance_off_records_that_the_task_was_not_reviewed(
    client: TestClient,
) -> None:
    assert client.put(ACCEPTANCE, json={"value": False}).status_code == 200
    task_id, done = unproven_artifact(client, review="orchestrator")
    assert done["state"] == "succeeded"
    got = done["review_disposition"]
    assert (got["outcome"], got["reason"], len(got["unmet"])) == (
        "not_reviewed",
        "acceptance_off",
        2,
    )
    assert checklist(client, task_id) == [
        "verification_missing",
        "verification_missing",
    ]


# -- a PR bound by reconciliation on a sibling task's branch ------------------------

SIBLING = "argus/task-5ead5a3b"


def bound_sibling_pr(client: TestClient, pull: dict, statuses=CI_OK, **bind_body):
    """The 5cd84d87 case: an auto-merge `pr_merged` task on its own branch, holding a
    PR the orchestrator bound but that the forge shows on a sibling's branch."""
    assert client.put(AUTO_MERGE, json={"value": True}).status_code == 200
    w = worker(client)
    task_id = create(
        client, "pr_merged", review="none", acceptance=["it is merged"]
    ).json()["id"]
    claimed = claim(client, w)
    item = claimed["continuation"]["checklist"][0]["id"]
    branch(client, w, claimed)  # declares `feat`, not the sibling's branch
    forge(client, full_forge(pull, statuses=statuses))
    res = bind(client, task_id, **bind_body)
    assert res.status_code == 200, res.text
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    done = [{"id": item, "status": "done", "evidence": "PR #12 merged"}]
    return task_id, w, claimed, done


def sibling(**extra) -> dict:
    return open_pr(head={"sha": HEAD, "ref": SIBLING}, **extra)


def test_a_bound_pr_on_a_sibling_branch_is_read_while_open(client: TestClient) -> None:
    task_id, w, claimed, done = bound_sibling_pr(client, sibling())
    res = complete(client, w, claimed, checklist=done)
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    advice = res.json()["detail"]["details"][0]
    assert "merge the pull request" in advice, advice  # read, not "could not confirm"
    assert state(client, task_id) == "claimed"


def test_a_bound_pr_the_forge_reports_closed_and_merged_is_merged(
    client: TestClient,
) -> None:
    task_id, w, claimed, done = bound_sibling_pr(client, sibling())
    # GitHub reports a squash-merged PR as closed with merged=true.
    forge(
        client,
        full_forge(
            sibling(
                state="closed",
                merged=True,
                created_at=SOON,
                merged_at=SOON,
                merge_commit_sha="d" * 40,
            ),
            statuses=CI_OK,
        ),
    )
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    res = complete(client, w, claimed, checklist=done)
    assert res.status_code == 200, res.text
    assert state(client, task_id) == "succeeded"


def test_the_completion_gate_and_the_task_view_report_the_same_stored_facts(
    client: TestClient,
) -> None:
    """The gate used to take its own live read that was never stored: the task view
    kept reporting `open` after a completion accepted a merged PR. The completion now
    stores its read (outside the write) and the gate rests on the stored facts."""
    task_id, w, claimed, done = bound_sibling_pr(client, sibling())
    before = client.get(f"/api/tasks/{task_id}").json()["pr_gate"]
    assert before is not None and before["pr_state"] == "open"
    forge(
        client,
        full_forge(
            sibling(
                state="closed",
                merged=True,
                created_at=SOON,
                merged_at=SOON,
                merge_commit_sha="d" * 40,
            ),
            statuses=CI_OK,
        ),
    )
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    assert complete(client, w, claimed, checklist=done).status_code == 200
    gate = client.get(f"/api/tasks/{task_id}").json()["pr_gate"]
    assert gate["pr_state"] == "merged"  # what the gate accepted from


def test_a_task_never_refreshed_is_not_completed_as_merged_from_a_live_only_read(
    client: TestClient,
) -> None:
    """A PR the forge no longer confirms for the task clears the stored facts, so a
    completion neither reads it live nor rests on a stale stored `merged`."""
    task_id, w, claimed, done = bound_sibling_pr(client, sibling())
    forge(
        client, full_forge(open_pr(head={"sha": OTHER, "ref": SIBLING}), statuses=CI_OK)
    )
    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    res = complete(client, w, claimed, checklist=done)
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    assert state(client, task_id) == "claimed"
    assert client.get(f"/api/tasks/{task_id}").json()["pr_gate"] is None


@pytest.mark.parametrize("moved", [False, True])
def test_a_sibling_pr_that_was_never_bound_or_moved_stays_refused(
    client: TestClient, moved: bool
) -> None:
    """Without a binding, or once the head moved past the bound one, the PR is read
    as another task's: the gate cannot confirm it."""
    assert client.put(AUTO_MERGE, json={"value": True}).status_code == 200
    w = worker(client)
    task_id = create(
        client, "pr_merged", review="none", acceptance=["it is merged"]
    ).json()["id"]
    claimed = claim(client, w)
    item = claimed["continuation"]["checklist"][0]["id"]
    branch(client, w, claimed)
    pr_opened(client, w, claimed)  # worker-reported, not an orchestrator binding
    if moved:
        forge(client, full_forge(sibling(), statuses=CI_OK))
        assert bind(client, task_id).status_code == 200
        forge(
            client,
            full_forge(open_pr(head={"sha": OTHER, "ref": SIBLING}), statuses=CI_OK),
        )
        client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    else:
        forge(client, full_forge(sibling(), statuses=CI_OK))
    done = [{"id": item, "status": "done", "evidence": "PR #12 merged"}]
    res = complete(client, w, claimed, checklist=done)
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    assert "could not confirm" in res.json()["detail"]["details"][0]
    assert state(client, task_id) == "claimed"


@pytest.mark.parametrize(
    ("pull", "statuses", "want"),
    [
        (sibling(mergeable=False, mergeable_state="dirty"), CI_OK, "merge the pull"),
        (sibling(), CI_RED, "merge the pull"),
    ],
)
def test_a_bound_pr_that_is_red_or_unmergeable_is_still_not_merged(
    client: TestClient, pull: dict, statuses: list, want: str
) -> None:
    task_id, w, claimed, done = bound_sibling_pr(client, pull, statuses)
    res = complete(client, w, claimed, checklist=done)
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    assert want in res.json()["detail"]["details"][0]
    assert state(client, task_id) == "claimed"


def test_a_task_with_no_pr_artifact_keeps_the_no_pr_reason(client: TestClient) -> None:
    assert client.put(AUTO_MERGE, json={"value": True}).status_code == 200
    w = worker(client)
    create(client, "pr_merged", review="none", acceptance=["it is merged"])
    claimed = claim(client, w)
    item = claimed["continuation"]["checklist"][0]["id"]
    forge(client, full_forge(open_pr(), statuses=CI_OK))
    done = [{"id": item, "status": "done", "evidence": "merged"}]
    res = complete(client, w, claimed, checklist=done)
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    assert "pull request" in res.json()["detail"]["details"][0]


# -- a response that uploaded a patch waits for its PR (delivery process 3.4) --------


def patch(client: TestClient, w: dict[str, str], t: dict, name: str = "fix.patch"):
    res = client.post(
        f"/api/tasks/{t['id']}/artifacts",
        params={"attempt": t["attempt"], "name": name},
        content=b"diff --git a/x b/x\n",
        headers={**w, "Content-Type": "text/x-diff"},
    )
    assert res.status_code == 201, res.text
    return res.json()


def process_steps(client: TestClient, task_id: str) -> dict[str, dict]:
    res = client.get(f"/api/tasks/{task_id}/process")
    assert res.status_code == 200, res.text
    return {s["kind"]: s for s in res.json()["steps"]}


@pytest.mark.parametrize("acceptance", [True, False])
def test_a_response_with_a_patch_is_held_until_a_pr_is_bound(
    client: TestClient, acceptance: bool
) -> None:
    assert client.put(ACCEPTANCE, json={"value": acceptance}).status_code == 200
    w = worker(client)
    task_id = create(client, "response").json()["id"]
    claimed = claim(client, w)
    art = patch(client, w, claimed)
    res = complete(client, w, claimed, artifacts=[art["id"]])
    assert res.status_code == 200, res.text
    assert state(client, task_id) == "in_review"
    decisions = client.get("/api/decisions", params={"subject_id": task_id}).json()
    assert len(decisions["items"]) == 1

    step = process_steps(client, task_id)["artifact_published"]
    assert (step["required"], step["status"]) == (True, "pending")
    assert step["reason"] == "artifact_not_published:fix.patch"
    [ref] = step["evidence"]
    assert (ref["kind"], ref["ref"], ref["state"]) == (
        "artifact",
        art["id"],
        f"sha256:{art['sha256']}",
    )
    action = client.get(f"/api/tasks/{task_id}/process").json()["next_action"]
    assert (action["action"], action["actor"]) == ("publish_artifact", "owner")

    watched_forge(client, open_pr(), statuses=CI_OK)
    assert bind(client, task_id).status_code == 200
    step = process_steps(client, task_id)["artifact_published"]
    assert (step["status"], step["reason"]) == ("done", "pr_bound")
    assert [e["kind"] for e in step["evidence"]] == ["artifact", "pr"]
    assert client.get(f"/api/tasks/{task_id}/process").json()["next_action"][
        "action"
    ] in ("none", "wait_acceptance")


@pytest.mark.parametrize("name", ["report.md", None])
def test_a_response_without_a_patch_keeps_its_projection(
    client: TestClient, name: str | None
) -> None:
    w = worker(client)
    task_id = create(client, "response").json()["id"]
    claimed = claim(client, w)
    result = {}
    if name is not None:
        result["artifacts"] = [
            patch(client, w, claimed, name)["id"],
        ]
    assert complete(client, w, claimed, **result).status_code == 200
    assert state(client, task_id) == "succeeded"
    steps = process_steps(client, task_id)
    assert "artifact_published" not in steps
    assert {k: steps[k]["reason"] for k in ("branch", "pr_open", "ci", "merge")} == {
        k: f"deliverable_response_needs_no_{k}"
        for k in ("branch", "pr_open", "ci", "merge")
    }


# -- evidenced no-op completion (task deliverable spec 3.4.1) --------------------------

NOOP = {
    "outcome": "noop",
    "reason": "the open audit issues are stale; the gates pass on master",
    "evidence": ["make lint: exit 0", "uv run pip-audit: no known vulnerabilities"],
}


def noop_forge(client: TestClient, task_id: str, branch_sha: str | None = None) -> None:
    """Serve a repository whose task branch is absent (404) or at `branch_sha`."""
    task_branch = pr_binding.task_branch(task_id)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/branches/{task_branch}"):
            if branch_sha is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={"commit": {"id": branch_sha}})
        if path.endswith("/branches/main"):
            return httpx.Response(200, json={"commit": {"id": BASE}})
        if path.endswith("/pulls"):
            return httpx.Response(200, json=[])
        if path.endswith(f"/{REPO}"):
            return httpx.Response(200, json={"default_branch": "main"})
        return httpx.Response(404, json={})

    client.app.state.pr_checker._cache.clear()  # ty: ignore[unresolved-attribute]
    forge(client, handler)


def noop_task(client: TestClient, level: str = "pr_merged", **extra):
    w = worker(client)
    task_id = create(client, level, allow_noop=True, review="none", **extra).json()[
        "id"
    ]
    return w, task_id, claim(client, w)


@pytest.mark.parametrize("level", ["pr_open", "pr_green", "pr_merged"])
def test_an_opted_in_task_completes_as_an_evidenced_noop(
    client: TestClient, level: str
) -> None:
    w, task_id, claimed = noop_task(client, level)
    noop_forge(client, task_id)
    res = complete(client, w, claimed, data=NOOP)
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "succeeded"
    assert res.json()["delivery_outcome"] == "noop"
    assert client.get(f"/api/tasks/{task_id}").json()["delivery_outcome"] == "noop"
    [event] = events(client, task_id, "task.noop_completed")
    assert event["data"]["reason"] == NOOP["reason"]
    assert event["data"]["evidence"] == NOOP["evidence"]
    # No PR, so no delivery work: nothing can merge.
    assert not events(client, task_id, "task.delivery_dispatched")


def test_a_task_that_did_not_opt_in_is_refused_a_noop(client: TestClient) -> None:
    w = worker(client)
    task_id = create(client, "pr_merged").json()["id"]
    claimed = claim(client, w)
    noop_forge(client, task_id)
    res = complete(client, w, claimed, data=NOOP)
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    assert "does not allow a no-op" in res.json()["detail"]["details"][0]
    assert state(client, task_id) == "claimed"
    assert client.get(f"/api/tasks/{task_id}").json()["allow_noop"] is False


@pytest.mark.parametrize(
    "data",
    [
        {"outcome": "noop", "evidence": ["ran the gates"]},
        {"outcome": "noop", "reason": "  ", "evidence": ["ran the gates"]},
        {"outcome": "noop", "reason": "stale"},
        {"outcome": "noop", "reason": "stale", "evidence": []},
        {"outcome": "noop", "reason": "stale", "evidence": [""]},
        {"outcome": "noop", "reason": "stale", "evidence": "ran the gates"},
    ],
)
def test_a_noop_needs_a_reason_and_evidence(client: TestClient, data: dict) -> None:
    w, task_id, claimed = noop_task(client)
    noop_forge(client, task_id)
    res = complete(client, w, claimed, data=data, summary="nothing to change")
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    assert "a no-op needs result.data." in res.json()["detail"]["details"][0]
    assert state(client, task_id) == "claimed"


def test_a_plain_summary_is_not_a_noop(client: TestClient) -> None:
    w, task_id, claimed = noop_task(client)
    noop_forge(client, task_id)
    res = complete(client, w, claimed, summary="nothing to change")
    assert (res.status_code, code(res)) == (422, "deliverable_missing")
    # The refusal names the way out this task has, as well as the pull request.
    assert '"outcome": "noop"' in res.json()["detail"]["details"][0]


def test_a_noop_is_refused_with_a_bound_pr(client: TestClient) -> None:
    w, task_id, claimed = noop_task(client)
    pr_opened(client, w, claimed)
    noop_forge(client, task_id)
    res = complete(client, w, claimed, data=NOOP)
    assert (res.status_code, code(res)) == (422, "noop_refused")
    assert state(client, task_id) == "claimed"


def test_a_noop_is_refused_with_a_pushed_task_branch(client: TestClient) -> None:
    w, task_id, claimed = noop_task(client)
    noop_forge(client, task_id, branch_sha=HEAD)  # ahead of the base head
    res = complete(client, w, claimed, data=NOOP)
    assert (res.status_code, code(res)) == (422, "noop_refused")
    assert "differs from its base" in res.json()["detail"]["details"][0]
    # A branch the worker recorded is refused without reading the forge.
    noop_forge(client, task_id)
    branch(client, w, claimed)
    res = complete(client, w, claimed, data=NOOP)
    assert (res.status_code, code(res)) == (422, "noop_refused")
    assert state(client, task_id) == "claimed"


def test_a_noop_is_refused_with_recorded_wip(client: TestClient) -> None:
    w, task_id, claimed = noop_task(client)
    noop_forge(client, task_id)
    res = client.post(
        f"/api/tasks/{task_id}/observations",
        json={
            "attempt": claimed["attempt"],
            "wip": {"summary": "half a fix", "ref": "ab33ee0"},
        },
        headers=w,
    )
    assert res.status_code == 200, res.text
    refused = complete(client, w, claimed, data=NOOP)
    assert (refused.status_code, code(refused)) == (422, "noop_refused")


def test_a_noop_fails_closed_when_the_forge_is_unreadable(client: TestClient) -> None:
    w, task_id, claimed = noop_task(client)
    forge(client, lambda request: httpx.Response(500, json={}))
    res = complete(client, w, claimed, data=NOOP)
    assert (res.status_code, code(res)) == (422, "noop_refused")
    assert "could not confirm" in res.json()["detail"]["details"][0]
    assert state(client, task_id) == "claimed"


def test_the_noop_marker_means_nothing_to_other_levels(client: TestClient) -> None:
    w = worker(client)
    task_id = create(client, "response", allow_noop=True).json()["id"]
    claimed = claim(client, w)
    res = complete(client, w, claimed, data=NOOP)
    assert res.status_code == 200, res.text
    assert res.json()["delivery_outcome"] is None
    assert not events(client, task_id, "task.noop_completed")


def test_claim_carries_review_acceptance_off(client: TestClient) -> None:
    assert (
        client.put("/api/settings/review.acceptance", json={"value": False}).status_code
        == 200
    )
    w = worker(client)
    create(client, "pr_green")
    assert claim(client, w)["acceptance_enabled"] is False
