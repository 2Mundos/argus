"""An operator reroutes a blocked independent review (pre-merge independent review 3.9)."""

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from api_support import run_on_app
from argus_api.main import app
from argus_api.secrets import MemorySecretStore
from argus_api.tasks import independent_review as ir
from fastapi.testclient import TestClient
from test_execution_routes import CAPS, explicit, record_execution, spawn
from test_mcp import ADMIN_TOKEN

HEAD = "abc1234"  # what `spawn` reviews
PROVIDERS = ["anthropic", "google", "muse"]
MUSE_PIN = {"engine": "muse", "model": "muse-spark-1.3"}
GOOGLE_PAIRED = {
    "id": "helium",
    "mode": "paired",
    "runtime": "worker",
    "harness": {
        "adapter": "claude",
        "provider": "anthropic",
        "model": {"source": "explicit", "id": "claude-haiku-5-5"},
    },
    "executor": {
        "adapter": "agy",
        "provider": "google",
        "model": {"source": "explicit", "id": "gemini-4-helium"},
    },
}
MUSE_ALT = explicit("spark", "muse", "muse", MUSE_PIN["model"])


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}) as c:
        c.app.state.secrets = MemorySecretStore()  # type: ignore[attr-defined] - Starlette State dynamic attr
        assert c.put("/api/projects/demo", json={"name": "Demo"}).status_code == 200
        for name, provider, credential in [
            ("cloud", "anthropic", {"api_key": "sk-ant-api03-fixture"}),
            ("gemini", "google", {"api_key": "AIza" + "f" * 35}),
            ("meta", "muse", {"oauth_token": "muse-fixture-token-" + "m" * 24}),
        ]:
            res = c.post(
                "/api/accounts",
                json={"name": name, "provider": provider, "credential": credential},
            )
            assert res.status_code == 201, res.text
        yield c


def _chains(client: TestClient, *alternatives: dict) -> None:
    value = {"version": 1, "difficulties": {"standard": list(alternatives)}}
    res = client.put("/api/settings/execution.chains", json={"value": value})
    assert res.status_code == 200, res.text


def _worker(client: TestClient) -> dict[str, str]:
    boot = client.post("/api/agents/bootstrap-tokens", json={"role": "worker"}).json()
    res = client.post(
        "/api/agents/register",
        json={
            "bootstrap_token": boot["token"],
            "capabilities": [*CAPS, "repository:write"],
        },
    )
    assert res.status_code == 201, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def _claim(client: TestClient, headers: dict[str, str]) -> dict[str, Any] | None:
    client.post(
        "/api/accounts/release", json={"reason": "session_ended"}, headers=headers
    )
    res = client.post(
        "/api/tasks/claim",
        json={
            "capabilities": [*CAPS, "repository:write"],
            "runtime_providers": PROVIDERS,
            "wait_s": 0,
        },
        headers=headers,
    )
    assert res.status_code in (200, 204), res.text
    return res.json() if res.status_code == 200 else None


def _blocked_review(
    client: TestClient, *, author: tuple[str, str] = ("claude-opus-5-5", "anthropic")
) -> tuple[str, str, dict[str, str]]:
    """A review whose only snapshot lane (Google) ran and was exhausted."""
    _chains(client, GOOGLE_PAIRED)
    worker = _worker(client)
    parent = client.post(
        "/api/tasks",
        json={"title": "p", "project": "demo", "difficulty": "standard"},
    ).json()["id"]
    db = client.app.state.db  # type: ignore[attr-defined] - Starlette State dynamic attr

    async def review() -> str:
        async with db.write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = 'in_review' WHERE id = ?", (parent,)
            )
            # As after a first claim: eligibility reads what workers report.
            await tx.conn.execute(
                "UPDATE agents SET runtime_providers = ?", (json.dumps(PROVIDERS),)
            )
            await record_execution(tx, parent, 0, *author, None)
        child = await spawn(db, parent)
        assert child is not None
        return child

    child = run_on_app(client, review())
    claimed = _claim(client, worker)
    assert claimed is not None and claimed["id"] == child
    assert claimed["execution"]["executor"]["selector"]["provider"] == "google"
    res = client.post(
        f"/api/tasks/{child}/execution",
        json={
            "attempt": claimed["attempt"],
            "generation": claimed["execution"]["generation"],
            "action": "advance",
            "reason": "provider_unavailable",
            "stopped": True,
        },
        headers=worker,
    )
    assert res.status_code == 204, res.text
    assert client.get(f"/api/tasks/{child}").json()["state"] == "blocked"
    return parent, child, worker


def _edit(client: TestClient, task_id: str, **changes: Any):
    version = client.get(f"/api/tasks/{task_id}").json()["version"]
    return client.patch(
        f"/api/tasks/{task_id}",
        json={"expected_version": version, "changes": changes},
    )


def _stored(client: TestClient, task_id: str) -> tuple[Any, ...]:
    db = client.app.state.db  # type: ignore[attr-defined] - Starlette State dynamic attr

    async def read() -> tuple[Any, ...]:
        async with (
            db.read() as conn,
            conn.execute(
                "SELECT execution_route, account_providers, harness_model, state, spec"
                " FROM tasks WHERE id = ?",
                (task_id,),
            ) as cur,
        ):
            return tuple(await cur.fetchone())

    return run_on_app(client, read())


def _events(client: TestClient, parent: str, kind: str) -> list[dict[str, Any]]:
    db = client.app.state.db  # type: ignore[attr-defined] - Starlette State dynamic attr

    async def read() -> list[dict[str, Any]]:
        async with (
            db.read() as conn,
            conn.execute(
                "SELECT data FROM events WHERE subject_id = ? AND kind = ?",
                (parent, kind),
            ) as cur,
        ):
            return [json.loads(r[0]) for r in await cur.fetchall()]

    return run_on_app(client, read())


@pytest.mark.parametrize(
    ("chain", "changes", "selected"),
    [
        # The operator names a lane no chain has.
        (
            [GOOGLE_PAIRED],
            {"account_providers": ["muse"], "harness_model": MUSE_PIN},
            "task-pin",
        ),
        # The operator restricts the provider; the current chain supplies the lane.
        ([GOOGLE_PAIRED, MUSE_ALT], {"account_providers": ["muse"]}, "spark"),
    ],
)
def test_blocked_review_resumes_on_the_requested_lane(
    client: TestClient, chain: list[dict], changes: dict, selected: str
) -> None:
    parent, child, worker = _blocked_review(client)
    before = client.get(f"/api/tasks/{child}").json()
    assert ir._PAIRED_GUIDANCE in before["spec"]
    _chains(client, *chain)

    res = _edit(client, child, **changes)
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "blocked"
    res = client.post(
        f"/api/tasks/{child}/unblock", params={"reset_execution_route": True}
    )
    assert res.status_code == 200, res.text

    claimed = _claim(client, worker)
    assert claimed is not None and claimed["id"] == child
    execution = claimed["execution"]
    assert execution["alternative"]["id"] == selected
    assert execution["harness"]["selector"]["provider"] == "muse"
    assert execution["harness"]["model"] == MUSE_PIN["model"]
    assert [c["id"] for c in execution["candidates"]] == [selected]
    assert claimed["engine_lease"]["provider"] == "muse"
    # Lineage: same child, parent and head; the first selection stays on record.
    assert claimed["parent_id"] == parent
    assert claimed["input"]["head_sha"] == before["input"]["head_sha"] == HEAD
    assert ir._PAIRED_GUIDANCE not in claimed["spec"]
    assert len(_events(client, parent, "review.independent_selected")) == 1
    assert len(_events(client, parent, "review.independent_requested")) == 1
    rerouted = _events(client, parent, ir.REROUTED_EVENT)
    assert {(e["child_id"], e["selected"]) for e in rerouted} == {(child, selected)}


@pytest.mark.parametrize(
    ("case", "why"),
    [
        ("author", "conflicts with author independence"),
        ("disabled", "no usable account"),
        ("not_in_chain", "no alternative in execution.chains matches"),
    ],
)
def test_unusable_lane_fails_closed_and_writes_nothing(
    client: TestClient, case: str, why: str
) -> None:
    author = (
        (MUSE_PIN["model"], "muse")
        if case == "author"
        else ("claude-opus-5-5", "anthropic")
    )
    parent, child, worker = _blocked_review(client, author=author)
    if case == "disabled":
        accounts = client.get("/api/accounts").json()
        meta = next(a["id"] for a in accounts if a["name"] == "meta")
        res = client.patch(f"/api/accounts/{meta}", json={"enabled": False})
        assert res.status_code == 200, res.text
    changes: dict[str, Any] = {"account_providers": ["muse"]}
    if case != "not_in_chain":
        changes["harness_model"] = MUSE_PIN
    before = _stored(client, child)

    res = _edit(client, child, **changes)

    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "review_reroute_unavailable"
    assert why in res.json()["detail"]["message"]
    assert _stored(client, child) == before
    assert _events(client, parent, ir.REROUTED_EVENT) == []
    assert _claim(client, worker) is None


def test_other_edits_and_tasks_keep_their_routes(client: TestClient) -> None:
    _, child, _ = _blocked_review(client)
    before = _stored(client, child)[0]
    assert _edit(client, child, priority=5).status_code == 200
    assert _stored(client, child)[0] == before
    plain = client.post("/api/tasks", json={"title": "impl", "project": "demo"}).json()[
        "id"
    ]
    assert _edit(client, plain, account_providers=["muse"]).status_code == 200
    assert _stored(client, plain)[0] is None
