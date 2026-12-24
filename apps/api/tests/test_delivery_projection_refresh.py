"""The stored delivery projection is refreshed on transitions and forge events, and
its consumers read it instead of the forge (task delivery process spec 3.1, 3.8)."""

import json

from api_support import refresh_delivery, run_on_app
from argus_api import main as _main  # noqa: F401 - loads packages in order
from argus_api.tasks import delivery_process
from fastapi.testclient import TestClient
from test_task_delivery import HEAD, SOON, URL, forge, full_forge, open_pr, review_task
from test_task_readiness import client  # noqa: F401 - fixture

CI = [{"context": "ci", "status": "success"}]


def merged_pr() -> dict:
    return open_pr(state="closed", merged=True, created_at=SOON, merged_at=SOON)


def process(api: TestClient, task_id: str) -> dict:
    res = api.get(f"/api/tasks/{task_id}/process")
    assert res.status_code == 200, res.text
    return res.json()


def stored(api: TestClient, task_id: str):
    state = api.app.state
    state.pr_checker._cache.clear()

    async def read():
        async with state.db.read() as conn:
            return await delivery_process.stored_delivery(conn, task_id)

    return run_on_app(api, read())


def test_an_ingested_forge_event_stores_what_the_forge_reports(
    client: TestClient,  # noqa: F811 - fixture
) -> None:
    forge(client, full_forge(open_pr(), statuses=CI))
    task_id = review_task(client, f"see {URL}")
    assert stored(client, task_id) is None  # the transitions had no forge read

    res = client.post(f"/api/tasks/{task_id}/reconcile-delivery-handoff")
    assert res.status_code == 200, res.text
    live = client.get(f"/api/tasks/{task_id}/delivery").json()
    seen = stored(client, task_id)
    assert seen is not None
    assert (seen.pr, seen.pr_state.value, seen.checks_combined.value) == (
        live["pr"],
        live["pr_state"],
        live["checks_combined"],
    )
    gate = client.get(f"/api/tasks/{task_id}").json()["pr_gate"]
    assert (gate["pr_state"], gate["head_sha"]) == ("open", live["head"]["sha"])


def test_a_transition_refreshes_the_projection_without_reading_the_forge(
    client: TestClient,  # noqa: F811 - fixture
) -> None:
    forge(client, full_forge(open_pr(), statuses=CI))
    task_id = review_task(client, f"see {URL}")
    refresh_delivery(client, task_id)
    before = process(client, task_id)

    forge(client, full_forge(merged_pr(), statuses=CI))
    assert client.post(f"/api/tasks/{task_id}/cancel").status_code == 200

    after = process(client, task_id)
    assert after["refreshed_at"] > before["refreshed_at"]
    assert stored(client, task_id).pr_state.value == "open"  # the last forge read


def test_consumers_report_the_stored_facts_until_a_refresh(
    client: TestClient,  # noqa: F811 - fixture
) -> None:
    forge(client, full_forge(open_pr(), statuses=CI))
    task_id = review_task(client, f"see {URL}")
    refresh_delivery(client, task_id)
    before = process(client, task_id)

    forge(client, full_forge(merged_pr(), statuses=CI))  # the forge moved on
    client.app.state.pr_checker._cache.clear()
    assert client.get(f"/api/tasks/{task_id}").json()["pr_gate"]["pr_state"] == "open"
    assert process(client, task_id) == before

    refresh_delivery(client, task_id)
    assert client.get(f"/api/tasks/{task_id}").json()["pr_gate"]["pr_state"] == "merged"
    assert process(client, task_id)["refreshed_at"] > before["refreshed_at"]


def test_a_task_never_refreshed_from_the_forge_is_not_reported_merged(
    client: TestClient,  # noqa: F811 - fixture
) -> None:
    forge(client, full_forge(merged_pr(), statuses=CI))  # merged, but never read
    task_id = review_task(client, f"see {URL}")

    assert client.get(f"/api/tasks/{task_id}").json()["pr_gate"] is None
    assert stored(client, task_id) is None
    assert "merged" not in json.dumps(process(client, task_id)["steps"])


def test_completion_refresh_bypasses_stale_pending_cache_from_pr_opened(
    client: TestClient,  # noqa: F811 - fixture
) -> None:
    from test_task_deliverable import claim, create, worker

    assert (
        client.put("/api/settings/review.acceptance", json={"value": False}).status_code
        == 200
    )
    task_id = create(client, "pr_green", review="none").json()["id"]
    branch = f"argus/task-{task_id[:8]}"
    pr_body = open_pr(head={"sha": HEAD, "ref": branch}, created_at=SOON)
    forge(
        client,
        full_forge(
            pr_body,
            statuses=[{"context": "ci", "status": "pending"}],
        ),
    )
    w = worker(client)
    claimed = claim(client, w)
    # `pr_opened` validates the PR against the forge and caches a pending snapshot.
    prog = client.post(
        f"/api/tasks/{task_id}/progress",
        json={
            "attempt": claimed["attempt"],
            "message": "PR up",
            "kind": "pr_opened",
            "data": {"number": 12, "url": URL},
        },
        headers=w,
    )
    assert prog.status_code in (200, 201), prog.text
    assert client.app.state.pr_checker._cache, (
        "pr_opened should populate PrChecker cache"
    )

    # Forge turns green inside CACHE_S without clearing `pr_checker._cache`.
    forge(client, full_forge(pr_body, statuses=CI))
    res = client.post(
        f"/api/tasks/{task_id}/complete",
        json={"attempt": claimed["attempt"], "result": {"summary": "CI green"}},
        headers=w,
    )
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "succeeded"
