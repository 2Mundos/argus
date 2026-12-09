# ruff: noqa: F811  (fixtures imported from test_launch are redefined as arguments)
"""The native worker runtime: validation, preflight, and REST/MCP launch
(docs/specs/native-worker.spec.md, Phase 3a + 3e)."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from api_support import FakeTarget
from argus_api.db import Database
from argus_api.db.migrate import load_migrations
from argus_api.fleet.capabilities import worker_runtime_checks
from argus_core.fleet import WORKER_CAPABILITIES, WorkerOptions
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_launch import (  # noqa: F401  (fixtures)
    ADMIN,
    client,
    passes,
    public_url,
    target,
)
from test_mcp import tool
from test_templates import extra_env, short_dir  # noqa: F401  (fixtures)

OPTIONS = {
    "agent_image": "argus-agent:1",
    "workspaces_root": "/srv/argus/workspaces/" + "w" * 60,  # past NanoClaw's limit
}


def body(**kw) -> dict:
    return {
        "runtime": "worker",
        "image": "argus-worker:1",
        "capabilities": list(WORKER_CAPABILITIES),
        "agents_per_instance": 1,
        "max_replicas": 2,
        "worker": OPTIONS,
    } | kw


def test_a_worker_pool_refuses_launch_without_proxy_and_starts_nothing(
    client: TestClient, target: FakeTarget, passes: Callable[[int], None]
) -> None:
    assert client.put("/api/pools/nw", json=body(), headers=ADMIN).status_code == 200
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["runtime"] == "worker" and pool["worker"]["keep_alive"] is True
    assert pool["worker"]["workspaces_root"] == OPTIONS["workspaces_root"]
    res = client.patch(
        "/api/pools/nw",
        json={
            "expected_version": pool["version"],
            "worker": {**OPTIONS, "keep_alive": False},
            "desired_replicas": 1,
        },
        headers=ADMIN,
    )
    assert res.status_code == 200, res.text
    assert res.json()["worker"]["keep_alive"] is False
    # Without ARGUS_CREDENTIAL_PROXY_BIND, launch is refused and reconciler starts nothing.
    launch = client.post(
        "/api/pools/nw/launch",
        json={"expected_desired_replicas": 1},
        headers=ADMIN,
    )
    assert launch.status_code == 409
    assert any(
        "credential_proxy_disabled" in d for d in launch.json()["detail"]["details"]
    )
    passes(2)
    assert target.started == []
    failing = client.get("/api/pools/nw", headers=ADMIN).json()
    assert failing["status"] == "failing"
    assert "credential_proxy_disabled" in (failing["last_error"] or "")
    client.patch(
        "/api/pools/nw",
        json={"expected_version": failing["version"], "desired_replicas": 0},
        headers=ADMIN,
    )
    deleted = client.delete(
        "/api/pools/nw", params={"confirm_name": "nw"}, headers=ADMIN
    )
    assert deleted.status_code == 204


@pytest.mark.parametrize(
    "extra_env",
    [{"ARGUS_CREDENTIAL_PROXY_BIND": "127.0.0.1:10256"}],
    indirect=True,
)
def test_worker_pool_launches_via_rest_and_mcp_when_proxy_is_enabled(
    client: TestClient,
    target: FakeTarget,
    passes: Callable[[int], None],
    tmp_path: Path,
    extra_env: dict[str, str],
) -> None:
    ws = str(tmp_path / "ws")
    Path(ws).mkdir()
    target.shares_filesystem = True
    target.images = {"argus-agent:1"}
    opts = {
        "agent_image": "argus-agent:1",
        "workspaces_root": ws,
        "checkpoint_dir": str(tmp_path / "ckpt"),
        "repositories": {"proj": "https://github.com/org/repo"},
    }
    assert (
        client.put("/api/pools/nw", json=body(worker=opts), headers=ADMIN).status_code
        == 200
    )
    launch = client.post(
        "/api/pools/nw/launch",
        json={"expected_desired_replicas": 0},
        headers=ADMIN,
    )
    assert launch.status_code == 200, launch.text
    assert launch.json()["desired_replicas"] == 1
    passes(3)
    assert len(target.started) == 1
    spec = target.specs[target.started[0]]
    assert spec.env["ARGUS_WORKSPACES_ROOT"] == ws
    assert spec.env["ARGUS_AGENT_IMAGE"] == "argus-agent:1"
    assert spec.env["ARGUS_KEEP_ALIVE"] == "1"
    assert spec.env["ARGUS_BOOTSTRAP_TOKEN"].startswith("argus_boot_")
    assert spec.env["ARGUS_CHECKPOINT_DIR"] == str(tmp_path / "ckpt")
    assert (
        '"proj": "https://github.com/org/repo"' in spec.env["ARGUS_REPOSITORIES_JSON"]
    )
    assert not any(
        "docker.sock" in m.host or "docker.sock" in m.container for m in spec.mounts
    )

    # MCP launch_worker uses the same service path.
    admin = ADMIN["Authorization"].removeprefix("Bearer ")
    mcp_launch = tool(
        client,
        admin,
        "launch_worker",
        pool="nw",
        expected_desired_replicas=1,
    )
    assert "error" not in mcp_launch, mcp_launch
    assert mcp_launch["desired_replicas"] == 2
    passes(3)
    assert len(target.started) == 2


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


def test_nanoclaw_pools_are_unchanged_by_the_worker_runtime(
    client: TestClient,
) -> None:
    nc = {
        "runtime": "nanoclaw",
        "image": "host:1",
        "agents_per_instance": 1,
        "max_replicas": 1,
        "docker": {"runtime": "sysbox-runc"},
        "nanoclaw": {
            "install_dir": "/opt/nc",
            "instances_root": "/srv/nc-i",
            "agent_image": "nc-agent:1",
        },
    }
    assert client.put("/api/pools/nc", json=nc, headers=ADMIN).status_code == 200
    pool = client.get("/api/pools/nc", headers=ADMIN).json()
    assert pool["runtime"] == "nanoclaw" and pool["worker"] is None


def test_worker_pool_capability_checks_report_each_prerequisite(
    client: TestClient,
) -> None:
    client.put("/api/pools/nw", json=body(), headers=ADMIN)
    res = client.get("/api/fleet/capabilities", params={"pool": "nw"}, headers=ADMIN)
    assert res.status_code == 200, res.text
    checks = {c["name"]: c for p in res.json()["pools"] for c in p["checks"]}
    for name in ("credential_proxy", "worker_agent_image"):
        assert checks[name]["ok"] is not True
    assert "credential_proxy_disabled" in checks["credential_proxy"]["detail"]

    # Remote Docker hosts are refused for native workers (same-host proxy only).
    client.put(
        "/api/pools/remote",
        json=body(docker={"host": "ssh://far"}),
        headers=ADMIN,
    )
    client.app.state.targets.override("docker", "ssh://far", FakeTarget())
    remote_res = client.get(
        "/api/fleet/capabilities", params={"pool": "remote"}, headers=ADMIN
    )
    remote = next(p for p in remote_res.json()["pools"] if p["name"] == "remote")
    assert not remote["launchable"]
    assert any("same" in c["name"] and c["ok"] is False for c in remote["checks"])


def test_proxy_readiness_follows_the_bind_setting() -> None:
    [off] = worker_runtime_checks(False)
    assert off.ok is False and "ARGUS_CREDENTIAL_PROXY_BIND" in off.detail
    assert "credential_proxy_disabled" in off.detail
    assert worker_runtime_checks(True)[0].ok is True


def test_native_worker_template_creates_a_pool_and_launches_when_ready(
    client: TestClient,
    target: FakeTarget,
    tmp_path: Path,
) -> None:
    target.images = {"argus-agent:1"}
    target.shares_filesystem = True
    cat = client.get("/api/fleet/templates", headers=ADMIN).json()["templates"]
    tpl = next(t for t in cat if t["id"] == "native-worker")
    assert tpl["runtime"] == "worker" and tpl["ready"] is False
    assert tpl["defaults"]["capabilities"] == list(WORKER_CAPABILITIES)
    missing = " ".join(tpl["readiness"][0]["missing"])
    assert "credential_proxy_disabled" in missing
    assert "ARGUS_WORKER_AGENT_IMAGE" in missing
    refused = client.post(
        "/api/fleet/workers",
        json={"template": "native-worker", "name": "nw"},
        headers=ADMIN,
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "template_not_ready"

    app = client.app
    app.state.settings = replace(
        app.state.settings,
        credential_proxy_bind="127.0.0.1:1",
        worker_agent_image="argus-agent:1",
        worker_workspaces_root=str(tmp_path),
    )
    cat2 = client.get("/api/fleet/templates", headers=ADMIN).json()["templates"]
    tpl2 = next(t for t in cat2 if t["id"] == "native-worker")
    assert tpl2["ready"] is True
    assert tpl2["readiness"][0]["agent_image"]["image"] == "argus-agent:1"
    assert tpl2["readiness"][0]["host_image"]["image"] == "argus-worker:dev"

    res = client.post(
        "/api/fleet/workers",
        json={"template": "native-worker", "name": "nw"},
        headers=ADMIN,
    )
    assert res.status_code in (200, 201), res.text
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["runtime"] == "worker" and pool["worker"]["agent_image"] == (
        "argus-agent:1"
    )
    assert pool["desired_replicas"] == 1

    # MCP create_worker uses the same service function.
    admin = ADMIN["Authorization"].removeprefix("Bearer ")
    mcp_res = tool(
        client,
        admin,
        "create_worker",
        template="native-worker",
        name="nw-mcp",
    )
    assert "error" not in mcp_res, mcp_res
    assert mcp_res["pool"]["runtime"] == "worker"
    assert mcp_res["desired_replicas"] == 1


def test_mcp_updates_a_worker_pool_through_the_same_service(
    client: TestClient,
) -> None:
    client.put("/api/pools/nw", json=body(), headers=ADMIN)
    version = client.get("/api/pools/nw", headers=ADMIN).json()["version"]
    admin = ADMIN["Authorization"].removeprefix("Bearer ")
    done = tool(
        client,
        admin,
        "update_pool",
        name="nw",
        expected_version=version,
        worker={**OPTIONS, "keep_alive": False},
    )
    assert "error" not in done, done
    assert (
        client.get("/api/pools/nw", headers=ADMIN).json()["worker"]["keep_alive"]
        is False
    )
    templates = tool(client, admin, "list_worker_templates")
    assert "native-worker" in {t["id"] for t in templates["templates"]}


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
    db = await Database.open(path, migrations=migrations[:-1])
    async with db.write() as tx:
        await tx.conn.execute(insert, ("nc", "nanoclaw", t0, t0))
    with pytest.raises(aiosqlite.IntegrityError):
        async with db.write() as tx:
            await tx.conn.execute(insert, ("w", "worker", t0, t0))
    async with db.read() as conn, conn.execute("SELECT * FROM pools") as cur:
        before = [dict(r) for r in await cur.fetchall()]
    await db.close()

    db = await Database.open(path, migrations=migrations)
    try:
        async with db.read() as conn, conn.execute("SELECT * FROM pools") as cur:
            assert [dict(r) for r in await cur.fetchall()] == before
        async with db.write() as tx:
            await tx.conn.execute(insert, ("w", "worker", t0, t0))
    finally:
        await db.close()
