"""The client against the real API app over ASGI: the wire contract, no mocks.

`argus_api` appears only here, as the system under test; `apps/worker/src` never
imports it.
"""

from pathlib import Path

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_core.agents import AgentRuntime
from argus_core.fleet import WorkspaceRetentionReport, WorkspaceRetentionResult
from argus_worker.api_client import ArgusClient, ArgusError
from worker_support import free_port

ADMIN_TOKEN = "worker-contract-admin-" + "w" * 32


@pytest.mark.parametrize("proxy", [False, True])
async def test_register_heartbeat_claim_and_leave_against_the_real_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proxy: bool
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
    if proxy:
        monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")
    else:
        monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_BIND", raising=False)
    async with app.router.lifespan_context(app):
        await exercise(httpx.ASGITransport(app=app), proxy)


async def exercise(transport: httpx.ASGITransport, proxy: bool) -> None:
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
    if proxy:
        assert (await client.proxy_ca()).startswith("-----BEGIN CERTIFICATE-----")
        assert await client.claim([], ["anthropic"], 0) is None
    else:  # the claim asks for proxy delivery, which the install has not enabled
        with pytest.raises(ArgusError) as claim_err:
            await client.claim([], ["anthropic"], 0)
        assert claim_err.value.proxy_unavailable
        with pytest.raises(ArgusError) as ca_err:
            await client.proxy_ca()
        assert ca_err.value.proxy_unavailable
    # Workspace TTL: a task this worker never leased is unknown, never expired.
    stray = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    verdicts = await client.workspace_retention([stray])
    assert verdicts.retain_days == 7
    assert [(v.task_id, v.verdict) for v in verdicts.items] == [(stray, "unknown")]
    report = WorkspaceRetentionReport(
        items=[WorkspaceRetentionResult(task_id=stray, outcome="clean")]
    )
    await client.workspace_retention_report(report)
    await client.leave()
    await client.aclose()
