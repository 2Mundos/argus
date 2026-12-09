"""The client against the real API app over ASGI: the wire contract, no mocks.

`argus_api` appears only here, as the system under test; `apps/worker/src` never
imports it.
"""

from pathlib import Path

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_core.agents import AgentRuntime
from argus_worker.api_client import ArgusClient

ADMIN_TOKEN = "worker-contract-admin-" + "w" * 32


async def test_register_heartbeat_claim_and_leave_against_the_real_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    async with app.router.lifespan_context(app):
        await exercise(httpx.ASGITransport(app=app))


async def exercise(transport: httpx.ASGITransport) -> None:
    admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=transport)
    boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
    await admin.aclose()

    client = ArgusClient("http://argus.test", transport=transport)
    reg = await client.register(boot["token"], "contract-worker", [])
    assert client.token == reg.token
    runtime = AgentRuntime(worker_version="0.1.0", node_id="n1", features=["steer"])
    beat = await client.heartbeat([], runtime, [])
    assert beat.state == "active"
    assert beat.steers == []
    assert await client.claim([], ["anthropic"], 0) is None
    await client.leave()
    await client.aclose()
