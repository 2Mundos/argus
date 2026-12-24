# ruff: noqa: F811  (fixtures imported from test_launch are redefined as arguments)
"""The native worker runtime and host worker supervisor
(docs/specs/host-worker-supervisor.spec.md, docs/specs/native-worker.spec.md)."""

from collections.abc import Callable
from pathlib import Path

import pytest
from api_support import FakeTarget
from argus_api.db import Database
from argus_api.db.migrate import load_migrations
from argus_api.fleet import runtimes
from argus_api.fleet.targets import TargetError
from argus_core.fleet import WORKER_CAPABILITIES, Pool, WorkerOptions
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_launch import (  # noqa: F401  (fixtures)
    ADMIN,
    client,
    passes,
    public_url,
    target,
)
from test_mcp import rpc, tool
from test_templates import extra_env  # noqa: F401  (fixtures)

OPTIONS = {
    "agent_image": "argus-agent:1",
    "workspaces_root": "/srv/argus/workspaces/" + "w" * 60,  # past NanoClaw's limit
}


def tool_schema(client: TestClient, token: str, name: str) -> dict:
    tools = rpc(client, token, "tools/list", {})["tools"]
    return next(t for t in tools if t["name"] == name)["inputSchema"]["properties"]


def body(**kw) -> dict:
    return {
        "runtime": "worker",
        "image": "argus-worker:1",
        "capabilities": list(WORKER_CAPABILITIES),
        "agents_per_instance": 1,
        "max_replicas": 4,
        "worker": OPTIONS,
    } | kw


HOST_ONLY = "worker_launch_host_only"
ADMIN_TOKEN = ADMIN["Authorization"].removeprefix("Bearer ")


def refused_host_only(res) -> None:
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert detail["code"] == HOST_ONLY
    assert "argus worker setup" in detail["message"]


def test_worker_pool_fails_closed_without_supervisor_and_scales_when_supervised(
    client: TestClient, target: FakeTarget, passes: Callable[[int], None]
) -> None:
    launcher = body(desired_replicas=1, max_replicas=4, template="native-worker")
    assert client.put("/api/pools/nw", json=launcher, headers=ADMIN).status_code == 200
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["runtime"] == "worker" and pool["worker"]["keep_alive"] is True
    assert pool["supervisor_alive"] is False
    assert "deprecation" not in pool

    # Without a live host supervisor, launch fails closed with not_launchable.
    caps = client.get("/api/fleet/capabilities", headers=ADMIN).json()
    nw_cap = next(p for p in caps["pools"] if p["name"] == "nw")
    assert nw_cap["launchable"] is False
    assert any(
        c["name"] == "host_supervisor" and c["ok"] is False for c in nw_cap["checks"]
    )
    launch_offline = client.post(
        "/api/pools/nw/launch",
        json={"expected_desired_replicas": 1},
        headers=ADMIN,
    )
    assert launch_offline.status_code == 409
    assert launch_offline.json()["detail"]["code"] == "not_launchable"

    # Reconciler never calls Docker for worker pools; marks unreachable when offline.
    passes(2)
    assert target.started == []
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["status"] == "unreachable"

    # Supervisor syncs: brings pool online and reserves slot 1 (`native`).
    sync1 = client.post(
        "/api/pools/nw/supervisor/sync",
        json={"node_id": "host-a", "pid": 4242, "version": "0.41.0", "children": []},
        headers=ADMIN,
    )
    assert sync1.status_code == 200, sync1.text
    data1 = sync1.json()
    assert data1["status"] == "ok"
    assert len(data1["start"]) == 1
    cmd1 = data1["start"][0]
    assert cmd1["slot"] == "native"
    assert cmd1["bootstrap_token"].startswith("argus_boot_")
    assert cmd1["agent_image"] == OPTIONS["agent_image"]

    # Pool now reports supervisor_alive=True and launchable=True.
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["supervisor_alive"] is True
    assert pool["status"] == "ok"
    caps = client.get("/api/fleet/capabilities", headers=ADMIN).json()
    nw_cap = next(p for p in caps["pools"] if p["name"] == "nw")
    assert nw_cap["launchable"] is True

    # A start held back by the supervisor's crash backoff keeps its reservation:
    # it is not lost, not running, and not replaced.
    held = {"instance_id": cmd1["instance_id"], "slot": "native", "state": "starting"}
    waiting = client.post(
        "/api/pools/nw/supervisor/sync",
        json={"node_id": "host-a", "children": [held]},
        headers=ADMIN,
    )
    assert waiting.json()["start"] == waiting.json()["stop"] == []
    kept = client.get("/api/instances?pool=nw", headers=ADMIN).json()
    assert [(i["id"], i["state"]) for i in kept] == [(cmd1["instance_id"], "reserved")]

    # Redeeming the bootstrap token binds the agent to the host-managed instance.
    reg = client.post(
        "/api/agents/register",
        json={
            "bootstrap_token": cmd1["bootstrap_token"],
            "name": cmd1["agent_name"],
            "capabilities": list(WORKER_CAPABILITIES),
        },
    )
    assert reg.status_code == 201, reg.text
    agent1 = reg.json()["agent"]
    assert agent1["instance_id"] == cmd1["instance_id"]

    # Launch a second worker via REST and scale to 3 via MCP.
    launch_ok = client.post(
        "/api/pools/nw/launch",
        json={"expected_desired_replicas": 1},
        headers=ADMIN,
    )
    assert launch_ok.status_code == 200, launch_ok.text
    assert launch_ok.json()["desired_replicas"] == 2

    mcp_scale = tool(client, ADMIN_TOKEN, "scale_pool", name="nw", desired_replicas=3)
    assert "error" not in mcp_scale, mcp_scale
    assert mcp_scale["pool"]["desired_replicas"] == 3

    # Supervisor reports slot 1 running with log tail and gets start commands for slots 2 & 3.
    sync2 = client.post(
        "/api/pools/nw/supervisor/sync",
        json={
            "node_id": "host-a",
            "pid": 4242,
            "version": "0.41.0",
            "children": [
                {
                    "instance_id": cmd1["instance_id"],
                    "slot": "native",
                    "state": "running",
                    "pid": 4243,
                    "log_tail": "worker started\nclaiming tasks",
                }
            ],
        },
        headers=ADMIN,
    )
    assert sync2.status_code == 200, sync2.text
    data2 = sync2.json()
    assert [c["slot"] for c in data2["start"]] == ["native-2", "native-3"]
    cmd2, cmd3 = data2["start"]

    # Host worker logs are served from HostLogStore without touching Docker.
    logs = client.get(f"/api/instances/{cmd1['instance_id']}/logs", headers=ADMIN)
    assert logs.status_code == 200
    assert "claiming tasks" in logs.text

    # Report all 3 running, then scale down to 2 gracefully: slot 3 drains first.
    running_all = [
        {
            "instance_id": cmd1["instance_id"],
            "slot": "native",
            "state": "running",
            "pid": 4243,
        },
        {
            "instance_id": cmd2["instance_id"],
            "slot": "native-2",
            "state": "running",
            "pid": 4244,
        },
        {
            "instance_id": cmd3["instance_id"],
            "slot": "native-3",
            "state": "running",
            "pid": 4245,
        },
    ]
    assert (
        client.post(
            "/api/pools/nw/supervisor/sync",
            json={"node_id": "host-a", "children": running_all},
            headers=ADMIN,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/pools/nw/scale", json={"desired_replicas": 2}, headers=ADMIN
        ).status_code
        == 200
    )
    sync3 = client.post(
        "/api/pools/nw/supervisor/sync",
        json={"node_id": "host-a", "children": running_all},
        headers=ADMIN,
    )
    assert sync3.status_code == 200
    assert sync3.json()["stop"] == [
        {"instance_id": cmd3["instance_id"], "slot": "native-3", "mode": "drain"}
    ]

    # Force scale down to 1 terminates slot 2 immediately (mode="terminate").
    assert (
        client.post(
            "/api/pools/nw/scale",
            json={"desired_replicas": 1, "force": True},
            headers=ADMIN,
        ).status_code
        == 200
    )
    sync4 = client.post(
        "/api/pools/nw/supervisor/sync",
        json={
            "node_id": "host-a",
            "children": [
                running_all[0],
                running_all[1],
                {
                    "instance_id": cmd3["instance_id"],
                    "slot": "native-3",
                    "state": "exited",
                    "exit_reason": "drained",
                },
            ],
        },
        headers=ADMIN,
    )
    assert sync4.status_code == 200
    assert sync4.json()["stop"] == [
        {"instance_id": cmd2["instance_id"], "slot": "native-2", "mode": "terminate"}
    ]

    # Confirm all exited and delete pool cleanly.
    assert (
        client.post(
            "/api/pools/nw/scale", json={"desired_replicas": 0}, headers=ADMIN
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/pools/nw/supervisor/sync",
            json={"node_id": "host-a", "children": []},
            headers=ADMIN,
        ).status_code
        == 200
    )
    assert target.started == []
    assert (
        client.delete(
            "/api/pools/nw", params={"confirm_name": "nw"}, headers=ADMIN
        ).status_code
        == 204
    )


def test_force_scale_requires_admin_scope(client: TestClient) -> None:
    assert (
        client.put(
            "/api/pools/nw", json=body(desired_replicas=1), headers=ADMIN
        ).status_code
        == 200
    )
    boot = client.post(
        "/api/agents/bootstrap-tokens",
        json={"role": "orchestrator"},
        headers=ADMIN,
    ).json()["token"]
    orch_tok = client.post(
        "/api/agents/register",
        json={"bootstrap_token": boot, "name": "orch-1", "capabilities": []},
    ).json()["token"]
    res = client.post(
        "/api/pools/nw/scale",
        json={"desired_replicas": 0, "force": True},
        headers={"Authorization": f"Bearer {orch_tok}"},
    )
    assert res.status_code == 403


def test_runtimes_build_no_container_for_a_worker_pool() -> None:
    pool = Pool.model_validate(
        {
            **body(),
            "name": "nw",
            "version": "1",
            "live_instances": 0,
            "status": "ok",
            "last_error": None,
            "created_at": "2026-12-09T00:00:00+00:00",
            "updated_at": "2026-12-09T00:00:00+00:00",
        }
    )
    with pytest.raises(TargetError, match="argus worker setup"):
        runtimes.container_spec(pool, "i", ["argus_boot_x"], "http://argus.test")


@pytest.mark.parametrize(
    "bad",
    [
        body(worker={**OPTIONS, "workspaces_root": "relative"}),
        body(worker={"workspaces_root": OPTIONS["workspaces_root"]}),
        body(worker=None),
        body(worker={**OPTIONS, "agent_image": ""}),
        body(image=OPTIONS["agent_image"]),
        body(agents_per_instance=2),
        body(runtime="nanoclaw"),
        body(runtime="plain"),
        body(target="kubernetes", kubernetes={"namespace": "n"}),
    ],
)
def test_invalid_worker_options_are_refused_with_a_clear_error(
    client: TestClient, bad: dict
) -> None:
    res = client.put("/api/pools/bad", json=bad, headers=ADMIN)
    assert res.status_code == 422, res.text
    assert client.get("/api/pools/bad", headers=ADMIN).status_code == 404


def test_native_worker_template_is_listed_but_only_the_launcher_creates_it(
    client: TestClient, target: FakeTarget
) -> None:
    cat = client.get("/api/fleet/templates", headers=ADMIN).json()["templates"]
    tpl = next(t for t in cat if t["id"] == "native-worker")
    assert tpl["runtime"] == "worker" and tpl["ready"] is False
    assert "deprecation" not in tpl
    assert not any(t["runtime"] == "nanoclaw" for t in cat)
    assert "host launcher" in tpl["description"]
    assert "argus worker setup" in " ".join(tpl["readiness"][0]["missing"])
    refused_host_only(
        client.post(
            "/api/fleet/workers",
            json={"template": "native-worker", "name": "nw"},
            headers=ADMIN,
        )
    )
    mcp_res = tool(
        client, ADMIN_TOKEN, "create_worker", template="native-worker", name="nw"
    )
    assert HOST_ONLY in mcp_res["error"]
    assert client.get("/api/pools/nw", headers=ADMIN).status_code == 404
    assert target.started == []


def test_mcp_manages_a_worker_pool_cleanly(client: TestClient) -> None:
    client.put("/api/pools/nw", json=body(desired_replicas=0), headers=ADMIN)
    version = client.get("/api/pools/nw", headers=ADMIN).json()["version"]
    done = tool(
        client,
        ADMIN_TOKEN,
        "update_pool",
        name="nw",
        expected_version=version,
        image="argus-worker:2",
        desired_replicas=1,
    )
    assert "error" not in done, done
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["image"] == "argus-worker:2"
    assert pool["desired_replicas"] == 1
    assert "worker" not in tool_schema(client, ADMIN_TOKEN, "update_pool")
    templates = tool(client, ADMIN_TOKEN, "list_worker_templates")
    assert "native-worker" in {t["id"] for t in templates["templates"]}
    assert "nw" in {p["name"] for p in tool(client, ADMIN_TOKEN, "list_pools")}
    gone = tool(client, ADMIN_TOKEN, "delete_pool", name="nw", confirm_name="nw")
    assert gone == {"deleted": True, "name": "nw"}


def test_a_supervisor_token_works_on_its_own_pools_sync_only(
    client: TestClient,
) -> None:
    for name in ("nw", "other"):
        client.put(f"/api/pools/{name}", json=body(), headers=ADMIN).raise_for_status()
    client.put(
        "/api/pools/dk", json=body(runtime="plain", worker=None), headers=ADMIN
    ).raise_for_status()

    def mint(pool: str, headers: dict = ADMIN):
        return client.post(f"/api/pools/{pool}/supervisor/token", headers=headers)

    def sync(pool: str, headers: dict) -> int:
        doc = {"node_id": "host-a", "children": []}
        url = f"/api/pools/{pool}/supervisor/sync"
        return client.post(url, json=doc, headers=headers).status_code

    assert mint("dk").status_code == 409
    assert mint("gone").status_code == 404
    token = mint("nw").json()["token"]
    mine = {"Authorization": f"Bearer {token}"}
    assert sync("nw", mine) == 200
    assert sync("other", mine) == 403
    # Everything else is closed, whatever scope the route asks for.
    for method, path in (
        ("GET", "/api/tasks"),
        ("GET", "/api/pools"),
        ("GET", "/api/admin/tokens"),
        ("POST", "/api/tasks/claim"),
        ("POST", "/api/pools/nw/supervisor/token"),
    ):
        assert client.request(method, path, headers=mine).status_code == 403, path
    assert rpc(client, token, "tools/list", {})["tools"] == []

    # A new token replaces the old one, of this pool only; revoking ends it.
    other = {"Authorization": f"Bearer {mint('other').json()['token']}"}
    renewed = {"Authorization": f"Bearer {mint('nw').json()['token']}"}
    assert [sync("nw", h) for h in (mine, renewed)] == [401, 200]
    revoked = client.delete("/api/pools/nw/supervisor/token", headers=ADMIN)
    assert revoked.status_code == 204
    assert sync("nw", renewed) == 401
    assert sync("other", other) == 200
    # It never counts as an admin: the last one still cannot be revoked.
    (admin,) = client.get("/api/admin/tokens", headers=ADMIN).json()
    last = client.post(f"/api/admin/tokens/{admin['id']}/revoke", headers=ADMIN)
    assert last.status_code == 409


async def test_0112_keeps_every_token(tmp_path: Path) -> None:
    path, migrations = tmp_path / "argus.db", load_migrations()
    db = await Database.open(
        path, migrations=[m for m in migrations if m.version < 112]
    )
    columns = (
        "id, token_hash, kind, role, label, agent_id, instance_id, created_by,"
        " created_at, expires_at, used_at, revoked_at"
    )
    t = "2026-12-01T00:00:00+00:00"
    rows = [
        (
            "a",
            "h1",
            "admin",
            "admin",
            "initial",
            None,
            None,
            "system",
            t,
            None,
            None,
            t,
        ),
        ("b", "h2", "bootstrap", "worker", None, None, "i", "admin:x", t, t, t, None),
    ]
    async with db.write() as tx:
        await tx.conn.executemany(
            f"INSERT INTO tokens ({columns}) VALUES ({', '.join('?' * 12)})",
            rows,
        )
    await db.close()
    db = await Database.open(path)
    async with (
        db.read() as conn,
        conn.execute(f"SELECT {columns} FROM tokens ORDER BY id") as cur,
    ):
        assert [tuple(r) for r in await cur.fetchall()] == rows
    await db.close()


def test_worker_options_have_no_length_limit_and_keep_repositories_strict() -> None:
    WorkerOptions(workspaces_root="/" + "x" * 200, agent_image="a:1")
    with pytest.raises(ValidationError):
        WorkerOptions(
            workspaces_root="/w",
            agent_image="a:1",
            repositories={"r": "http://git.example.test/t/r"},
        )


async def test_0104_keeps_pools_and_accepts_the_worker_runtime(tmp_path: Path) -> None:
    import aiosqlite

    path, migrations = tmp_path / "argus.db", load_migrations()
    t0 = "2026-12-01T00:00:00+00:00"
    insert = (
        "INSERT INTO pools (name, target, runtime, image, capabilities,"
        " max_replicas, config, created_at, updated_at)"
        " VALUES (?, 'docker', ?, 'img', '[]', 1, '{}', ?, ?)"
    )
    db = await Database.open(
        path, migrations=[m for m in migrations if m.version < 104]
    )
    async with db.write() as tx:
        await tx.conn.execute(insert, ("legacy", "nanoclaw", t0, t0))
    await db.close()

    db = await Database.open(path)
    async with db.write() as tx:
        await tx.conn.execute(insert, ("native", "worker", t0, t0))
        with pytest.raises(aiosqlite.IntegrityError):
            await tx.conn.execute(insert, ("bad", "other", t0, t0))
    async with (
        db.read() as conn,
        conn.execute("SELECT name, runtime FROM pools ORDER BY name") as cur,
    ):
        assert [(r["name"], r["runtime"]) for r in await cur.fetchall()] == [
            ("legacy", "nanoclaw"),
            ("native", "worker"),
        ]
    await db.close()
