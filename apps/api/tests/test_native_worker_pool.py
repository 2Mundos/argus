# ruff: noqa: F811  (fixtures imported from test_launch are redefined as arguments)
"""The native worker runtime: validation, status and removal through REST/MCP,
and the refusal of every API launch: only the host launcher starts it
(docs/specs/native-worker.spec.md, Phase 3a + 3e, Phase 4 decision 2)."""

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

import pytest
from api_support import FakeTarget
from argus_api import orchestrator
from argus_api.db import Database, ts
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
from test_templates import extra_env, short_dir  # noqa: F401  (fixtures)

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
        "max_replicas": 2,
        "worker": OPTIONS,
    } | kw


HOST_ONLY = "worker_launch_host_only"
ADMIN_TOKEN = ADMIN["Authorization"].removeprefix("Bearer ")


def refused(res) -> None:
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert detail["code"] == HOST_ONLY
    assert "argus worker setup --native" in detail["message"]


def test_the_launcher_registers_a_worker_pool_and_nothing_launches_it(
    client: TestClient, target: FakeTarget, passes: Callable[[int], None]
) -> None:
    # The shape deploy/argus `native_provision_pool_and_token` PUTs.
    launcher = body(desired_replicas=0, max_replicas=1, template="native-worker")
    assert client.put("/api/pools/nw", json=launcher, headers=ADMIN).status_code == 200
    assert client.put("/api/pools/nw", json=launcher, headers=ADMIN).status_code == 200
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["runtime"] == "worker" and pool["worker"]["keep_alive"] is True
    assert pool["deprecation"] is None
    res = client.patch(
        "/api/pools/nw",
        json={
            "expected_version": pool["version"],
            "worker": {**OPTIONS, "keep_alive": False},
        },
        headers=ADMIN,
    )
    assert res.status_code == 200, res.text
    assert res.json()["worker"]["keep_alive"] is False
    version = res.json()["version"]

    refused(client.put("/api/pools/nw", json=body(desired_replicas=1), headers=ADMIN))
    refused(
        client.patch(
            "/api/pools/nw",
            json={"expected_version": version, "desired_replicas": 1},
            headers=ADMIN,
        )
    )
    refused(
        client.post(
            "/api/pools/nw/launch",
            json={"expected_desired_replicas": 0},
            headers=ADMIN,
        )
    )
    refused(
        client.post("/api/pools/nw/launch", json={"unconditional": True}, headers=ADMIN)
    )
    refused(
        client.post("/api/pools/nw/scale", json={"desired_replicas": 1}, headers=ADMIN)
    )
    assert (
        client.post(
            "/api/pools/nw/scale", json={"desired_replicas": 0}, headers=ADMIN
        ).status_code
        == 200
    )
    mcp_launch = tool(
        client, ADMIN_TOKEN, "launch_worker", pool="nw", expected_desired_replicas=0
    )
    assert HOST_ONLY in mcp_launch["error"]
    mcp_scale = tool(client, ADMIN_TOKEN, "scale_pool", name="nw", desired_replicas=2)
    assert HOST_ONLY in mcp_scale["error"]

    passes(2)
    assert target.started == []
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["desired_replicas"] == 0 and pool["status"] == "ok"
    # Status stays: the pool is listed and inspectable.
    assert "nw" in {p["name"] for p in client.get("/api/pools", headers=ADMIN).json()}
    inspect = client.get("/api/pools/nw/inspect", headers=ADMIN)
    assert inspect.status_code == 200, inspect.text
    deleted = client.delete(
        "/api/pools/nw", params={"confirm_name": "nw"}, headers=ADMIN
    )
    assert deleted.status_code == 204
    assert client.get("/api/pools/nw", headers=ADMIN).status_code == 404


@pytest.mark.parametrize(
    "extra_env",
    [{"ARGUS_CREDENTIAL_PROXY_BIND": "127.0.0.1:10256"}],
    indirect=True,
)
def test_the_reconciler_starts_nothing_for_a_worker_pool_row_that_wants_replicas(
    client: TestClient,
    target: FakeTarget,
    passes: Callable[[int], None],
    extra_env: dict[str, str],
) -> None:
    """A row written before launch became host-only (or by hand) still wants
    replicas: no instance is reserved, started or given a bootstrap token, and a
    leftover reservation is wound down."""
    assert client.put("/api/pools/nw", json=body(), headers=ADMIN).status_code == 200
    db = client.app.state.db

    async def want_two() -> None:
        async with db.write() as tx:
            await tx.conn.execute(
                "UPDATE pools SET desired_replicas = 2 WHERE name = 'nw'"
            )
            await tx.conn.execute(
                "INSERT INTO instances (id, pool, provider_ref, state, created_at)"
                " VALUES ('old', 'nw', 'argus-old', 'reserved', ?)",
                (ts(tx.now),),
            )

    async def rows() -> tuple[list[str], int]:
        async with db.read() as conn:
            async with conn.execute(
                "SELECT state FROM instances WHERE pool = 'nw'"
            ) as cur:
                states = [r["state"] for r in await cur.fetchall()]
            async with conn.execute(
                "SELECT count(*) AS n FROM tokens WHERE kind = 'bootstrap'"
            ) as cur:
                row = await cur.fetchone()
        return states, row["n"] if row else 0

    client.portal.call(want_two)
    passes(3)
    assert target.started == []
    assert client.portal.call(rows) == (["terminated"], 0)
    caps = client.get("/api/fleet/capabilities", headers=ADMIN).json()
    nw = next(p for p in caps["pools"] if p["name"] == "nw")
    assert nw["launchable"] is False
    assert [c["name"] for c in nw["checks"]] == ["host_launcher"]
    assert "argus worker setup --native" in nw["blockers"][0]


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
    with pytest.raises(TargetError, match="argus worker setup --native"):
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
    # The notice is additive: the same object on the item and the list.
    assert pool["deprecation"]["code"] == "nanoclaw_deprecated"
    assert "argus worker migrate" in pool["deprecation"]["message"]
    assert pool["deprecation"]["removal"] == "Phase 6"
    listed = client.get("/api/pools", headers=ADMIN).json()
    assert [p["deprecation"] for p in listed] == [pool["deprecation"]]


def test_native_worker_template_is_listed_but_only_the_launcher_creates_it(
    client: TestClient, target: FakeTarget
) -> None:
    cat = client.get("/api/fleet/templates", headers=ADMIN).json()["templates"]
    tpl = next(t for t in cat if t["id"] == "native-worker")
    assert tpl["runtime"] == "worker" and tpl["ready"] is False
    assert tpl["deprecation"] is None
    nanoclaw = [t for t in cat if t["runtime"] == "nanoclaw"]
    assert nanoclaw and all(t["deprecation"]["code"] for t in nanoclaw)
    assert "host launcher only" in tpl["description"]
    assert "argus worker setup --native" in " ".join(tpl["readiness"][0]["missing"])
    refused(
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


def test_mcp_manages_a_worker_pool_without_launching_it(client: TestClient) -> None:
    client.put("/api/pools/nw", json=body(), headers=ADMIN)
    version = client.get("/api/pools/nw", headers=ADMIN).json()["version"]
    done = tool(
        client,
        ADMIN_TOKEN,
        "update_pool",
        name="nw",
        expected_version=version,
        image="argus-worker:2",
    )
    assert "error" not in done, done
    pool = client.get("/api/pools/nw", headers=ADMIN).json()
    assert pool["image"] == "argus-worker:2"
    more = tool(
        client,
        ADMIN_TOKEN,
        "update_pool",
        name="nw",
        expected_version=pool["version"],
        desired_replicas=1,
    )
    assert HOST_ONLY in more["error"]
    assert "worker" not in tool_schema(client, ADMIN_TOKEN, "update_pool")
    templates = tool(client, ADMIN_TOKEN, "list_worker_templates")
    assert "native-worker" in {t["id"] for t in templates["templates"]}
    assert "nw" in {p["name"] for p in tool(client, ADMIN_TOKEN, "list_pools")}
    gone = tool(client, ADMIN_TOKEN, "delete_pool", name="nw", confirm_name="nw")
    assert gone == {"deleted": True, "name": "nw"}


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
        await tx.conn.execute(insert, ("nc", "nanoclaw", t0, t0))
    with pytest.raises(aiosqlite.IntegrityError):
        async with db.write() as tx:
            await tx.conn.execute(insert, ("w", "worker", t0, t0))
    async with db.read() as conn, conn.execute("SELECT * FROM pools") as cur:
        before = [dict(r) for r in await cur.fetchall()]
    await db.close()

    db = await Database.open(
        path, migrations=[m for m in migrations if m.version <= 104]
    )
    try:
        async with db.read() as conn, conn.execute("SELECT * FROM pools") as cur:
            assert [dict(r) for r in await cur.fetchall()] == before
        async with db.write() as tx:
            await tx.conn.execute(insert, ("w", "worker", t0, t0))
    finally:
        await db.close()


def test_startup_warns_once_only_for_an_explicit_nanoclaw_runtime(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    async def warned() -> bool:
        async with client.app.state.db.read() as conn:
            return await orchestrator.warn_if_nanoclaw_runtime(
                conn, client.app.state.settings.model_policy_path
            )

    def put(value: str) -> None:
        res = client.put(
            "/api/settings/orchestrator.runtime",
            json={"value": value},
            headers=ADMIN,
        )
        assert res.status_code == 200, res.text

    def notice() -> str | None:
        res = client.get("/api/settings", headers=ADMIN)
        [row] = [
            x for x in res.json()["settings"] if x["key"] == "orchestrator.runtime"
        ]
        return row.get("notice")

    assert asyncio.run(warned()) is False  # the default `auto`
    put("builtin")
    assert asyncio.run(warned()) is False and notice() is None
    put("nanoclaw")
    assert "argus worker migrate" in (notice() or "")
    with caplog.at_level(logging.WARNING, logger="argus"):
        assert asyncio.run(warned()) is True
    assert [r.getMessage() for r in caplog.records if "deprecated" in r.getMessage()]
