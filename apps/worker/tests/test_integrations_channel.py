"""Port of `integrations/nanoclaw/argus-integrations-channel.test.ts`."""

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from argus_core.tasks import TaskResult
from argus_worker.api_client import ArgusClient
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.integrations.install import (
    KUBECONFIG_FILE,
    TASK_INTEGRATIONS_DIR,
    IntegrationTransports,
    task_integrations_path,
)
from argus_worker.integrations.types import (
    AttemptRef,
    IntegrationRoute,
    McpOpenOk,
    McpRoute,
    McpServerEntry,
    Refused,
    RouteOk,
)
from argus_worker.loop import Worker
from argus_worker.runner import ContainerRunner
from argus_worker.sessions.base import Call, Directive, ScriptedFactory, ScriptedSession
from worker_support import (
    AGENT_TOKEN,
    BOOTSTRAP,
    StubDocker,
    lease_json,
    make_settings,
    task_json,
)

TASK = "7c0d2f4e-1a2b-4c3d-8e9f-0a1b2c3d4e5f"
TOKEN = "fake-k8s-token-must-not-leak"
PROXY = "http://argus:grant@172.17.0.1:7000"
GRANT = "http://172.17.0.1:7001/mcp/fake-grant"


class RecordingRoute:
    def __init__(
        self,
        refuse: Callable[[], Refused | None] | None = None,
    ) -> None:
        self.opened: list[tuple[AttemptRef, list[IntegrationRoute]]] = []
        self.revoked: list[tuple[str, int | None]] = []
        self._refuse = refuse

    async def open(
        self, who: AttemptRef, routes: Sequence[IntegrationRoute]
    ) -> RouteOk | Refused:
        self.opened.append((who, list(routes)))
        if self._refuse is not None and (r := self._refuse()) is not None:
            return r
        return RouteOk({r.integration_id: PROXY for r in routes})

    def revoke(self, task_id: str, attempt: int | None = None) -> None:
        self.revoked.append((task_id, attempt))


class RecordingMcp:
    def __init__(self, *, refuse: bool = False) -> None:
        self.tokens: list[str] = []
        self.limits: list[tuple[str, ...] | None] = []
        self.revoked: list[tuple[str, int | None]] = []
        self.renewed = 0
        self.sessions: list[dict[str, McpServerEntry]] = []
        self._refuse = refuse

    async def open(
        self, _who: AttemptRef, routes: Sequence[McpRoute]
    ) -> McpOpenOk | Refused:
        self.tokens.extend(r.token for r in routes)
        self.limits.extend(r.transports for r in routes)
        if self._refuse and any(
            r.transports and "sse" not in r.transports for r in routes
        ):
            return Refused(
                "env_integration_unsupported",
                "this harness cannot use a legacy HTTP+SSE MCP server",
            )
        return McpOpenOk(
            {r.integration_id: McpServerEntry("http", GRANT) for r in routes}
        )

    def renew(self, _task_id: str, _attempt: int) -> None:
        self.renewed += 1

    def revoke(self, task_id: str, attempt: int | None = None) -> None:
        self.revoked.append((task_id, attempt))

    @property
    def session_mcp(self) -> "RecordingSessionMcp":
        return RecordingSessionMcp(self.sessions)


class RecordingSessionMcp:
    def __init__(self, log: list[dict[str, McpServerEntry]]) -> None:
        self._log = log

    async def set(self, servers: dict[str, McpServerEntry]) -> None:
        self._log.append(dict(servers))


class IntegrationArgus:
    """In-memory Argus REST API supporting task integrations status/credential."""

    def __init__(
        self,
        *,
        provider: str = "anthropic",
        readiness: str = "ready",
        kind: str = "kubernetes",
    ) -> None:
        self.provider = provider
        self.readiness = readiness
        self.kind = kind
        self.version = 1
        self.reject_heartbeat = False
        self.calls: list[tuple[str, str, Any]] = []
        self.task: dict[str, Any] | None = task_json(
            TASK,
            integrations=["int-1"],
        )
        self.on_idle: Callable[[], None] | None = None

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api")
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, body))
        if path == "/agents/register":
            return httpx.Response(
                201,
                json={
                    "agent": {"id": "ag"},
                    "token": AGENT_TOKEN,
                    "heartbeat_interval_s": 30,
                },
            )
        if path == "/agents/me/heartbeat":
            rejected = (
                [{"task_id": TASK, "attempt": 1, "code": "not_claimed"}]
                if self.reject_heartbeat
                else []
            )
            return httpx.Response(
                200,
                json={
                    "state": "active",
                    "renewed": [],
                    "rejected": rejected,
                    "heartbeat_interval_s": 30,
                    "steers": [],
                },
            )
        if path == "/accounts/lease":
            return httpx.Response(200, json=lease_json(body["role"]))
        if path in ("/accounts/release", "/agents/me/leave"):
            return httpx.Response(204)
        if path == "/tasks/claim":
            t, self.task = self.task, None
            if t is not None:
                return httpx.Response(200, json=t)
            if self.on_idle:
                self.on_idle()
            return httpx.Response(204)
        if path == f"/tasks/{TASK}/inputs":
            return httpx.Response(200, json={"inputs": []})
        if path == f"/tasks/{TASK}/integrations/status":
            return httpx.Response(
                200,
                json=[
                    {
                        "integration_id": "int-1",
                        "kind": self.kind,
                        "name": "staging",
                        "namespace": "team-a" if self.kind == "kubernetes" else None,
                        "tool_policy": "allowlist" if self.kind == "mcp" else None,
                        "secret_version": self.version,
                        "config_version": 1,
                        "expires_at": "2026-12-01T00:00:00Z",
                        "readiness": self.readiness,
                    }
                ],
            )
        if path == f"/tasks/{TASK}/integrations/int-1/credential":
            if self.kind == "mcp":
                return httpx.Response(
                    200,
                    json={
                        "kind": "mcp",
                        "integration_id": "int-1",
                        "name": "staging",
                        "url": "https://mcp.example.test/mcp",
                        "tools": ["search"],
                        "tool_policy": "allowlist",
                        "access": "read_only",
                        "token": f"{TOKEN}-v{self.version}",
                        "secret_version": self.version,
                        "config_version": 1,
                        "expires_at": "2026-12-01T00:00:00Z",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "kind": "kubernetes",
                    "integration_id": "int-1",
                    "name": "staging",
                    "server": "https://k8s.example.test:6443",
                    "namespace": "team-a",
                    "ca_data": None,
                    "access": "read_only",
                    "token": f"{TOKEN}-v{self.version}",
                    "secret_version": self.version,
                    "config_version": 1,
                    "expires_at": "2026-12-01T00:00:00Z",
                },
            )
        return httpx.Response(200, json={})

    def posts(self, suffix: str) -> list[dict[str, Any]]:
        return [
            b for m, p, b in self.calls if m == "POST" and p == f"/tasks/{TASK}{suffix}"
        ]


def kubeconfigs(root: Path) -> list[Path]:
    if not root.exists():
        return []
    out: list[Path] = []
    for sub in root.iterdir():
        if sub.is_dir():
            out.extend(sub.iterdir())
    return out


def setup_worker(
    tmp_path: Path,
    api: IntegrationArgus,
    session: ScriptedSession,
    *,
    route: RecordingRoute | None = None,
    mcp: RecordingMcp | None = None,
) -> tuple[Worker, StubDocker, Path]:
    settings = make_settings(
        ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
        ARGUS_KEEP_ALIVE="0",
    )
    group = f"{settings.options.workspaces_root}/{settings.instance_id}"
    Path(group).mkdir(parents=True, exist_ok=True)
    client = ArgusClient(settings.api_url, transport=api.transport())
    docker = StubDocker()
    runner = ContainerRunner(
        docker, settings.instance_id, forbidden_values=[BOOTSTRAP, AGENT_TOKEN]
    )
    transports = IntegrationTransports(
        transport=route,
        mcp=mcp,
        session_mcp=mcp.session_mcp if mcp else None,
    )
    hooks = NativeAttemptHooks(
        client,
        group_dir=group,
        transports=transports,
        runtime_providers=[api.provider],
    )
    worker = Worker(
        settings,
        client,
        ScriptedFactory([session], [api.provider]),
        runner,
        hooks=hooks,
    )
    api.on_idle = worker.request_stop
    return worker, docker, task_integrations_path(group, TASK)


def done() -> Directive:
    return Directive("complete", result=TaskResult(summary="listed the pods"))


class TestTaskIntegrationsThroughWorkerLoop:
    async def test_installs_before_start_never_leaks_token_and_removes_on_completion(
        self, tmp_path: Path
    ) -> None:
        api = IntegrationArgus()
        route = RecordingRoute()
        seen_kubeconfig: list[str] = []
        session_ref: dict[str, Any] = {}

        def check_installed() -> None:
            files = kubeconfigs(root)
            assert len(files) == 1
            assert TOKEN in files[0].read_text()
            cfg = json.loads(files[0].read_text())
            assert cfg["clusters"][0]["cluster"]["proxy-url"] == PROXY
            seen_kubeconfig.append(session_ref["s"].env["KUBECONFIG"])

        session = ScriptedSession([Call(check_installed), done()])
        session_ref["s"] = session
        worker, docker, root = setup_worker(tmp_path, api, session, route=route)
        await worker.run()

        assert len(seen_kubeconfig) == 1
        assert seen_kubeconfig[0].startswith(
            f"/workspace/agent/{TASK_INTEGRATIONS_DIR}/{TASK}/"
        )
        assert not root.exists()
        assert (TASK, 1) in route.revoked
        assert TOKEN not in " ".join(docker.run_args())
        assert PROXY not in " ".join(docker.run_args())
        assert api.posts("/integrations/int-1/credential") == [
            {"attempt": 1, "secret_version": 1}
        ]
        assert len(api.posts("/complete")) == 1

    async def test_removes_kubeconfig_on_heartbeat_after_revocation(
        self, tmp_path: Path
    ) -> None:
        api = IntegrationArgus()
        route = RecordingRoute()
        holder: dict[str, Any] = {}

        async def revoke_and_beat() -> None:
            assert len(kubeconfigs(holder["root"])) == 1
            api.readiness = "revoked"
            await holder["w"].beat()
            assert kubeconfigs(holder["root"]) == []
            assert (TASK, None) in route.revoked

        session = ScriptedSession([Call(revoke_and_beat), done()])
        worker, _, root = setup_worker(tmp_path, api, session, route=route)
        holder["w"] = worker
        holder["root"] = root
        await worker.run()

    async def test_replaces_kubeconfig_on_heartbeat_after_rotation(
        self, tmp_path: Path
    ) -> None:
        api = IntegrationArgus()
        route = RecordingRoute()
        holder: dict[str, Any] = {}

        async def rotate_and_beat() -> None:
            api.version = 2
            await holder["w"].beat()
            files = kubeconfigs(holder["root"])
            assert [f.name for f in files] == [KUBECONFIG_FILE]
            assert f"{TOKEN}-v2" in files[0].read_text()
            assert [w for w, _ in route.opened] == [
                AttemptRef(TASK, 1),
                AttemptRef(TASK, 1),
            ]

        session = ScriptedSession([Call(rotate_and_beat), done()])
        worker, _, root = setup_worker(tmp_path, api, session, route=route)
        holder["w"] = worker
        holder["root"] = root
        await worker.run()

    async def test_sweeps_stale_integrations_before_claiming(
        self, tmp_path: Path
    ) -> None:
        api = IntegrationArgus()
        route = RecordingRoute()
        settings = make_settings(
            ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
            ARGUS_KEEP_ALIVE="0",
        )
        group = f"{settings.options.workspaces_root}/{settings.instance_id}"
        stale = Path(group, TASK_INTEGRATIONS_DIR, "other", "1-x")
        stale.mkdir(parents=True, mode=0o700)
        os.chmod(Path(group, TASK_INTEGRATIONS_DIR), 0o700)
        (stale / "kubeconfig").write_text(TOKEN)

        worker, _, _ = setup_worker(
            tmp_path, api, ScriptedSession([done()]), route=route
        )
        await worker.run()
        assert os.listdir(Path(group, TASK_INTEGRATIONS_DIR)) == []

    @pytest.mark.parametrize("readiness", ["expired", "store_unavailable"])
    async def test_unready_integration_blocks_before_container_starts(
        self, tmp_path: Path, readiness: str
    ) -> None:
        api = IntegrationArgus(readiness=readiness)
        route = RecordingRoute()
        worker, docker, root = setup_worker(
            tmp_path, api, ScriptedSession([done()]), route=route
        )
        await worker.run()
        assert api.posts("/block")[0]["reason"] == "env_integration_unavailable"
        assert "run" not in docker.verbs()
        assert not root.exists()
        assert api.posts("/integrations/int-1/credential") == []

    async def test_blocks_when_no_route_or_route_refused(self, tmp_path: Path) -> None:
        api = IntegrationArgus()
        worker, docker, root = setup_worker(
            tmp_path, api, ScriptedSession([done()]), route=None
        )
        await worker.run()
        assert api.posts("/block")[0]["reason"] == "env_integration_route_unavailable"
        assert "run" not in docker.verbs()
        assert not root.exists()

        api2 = IntegrationArgus()
        refused_route = RecordingRoute(
            lambda: Refused("env_integration_gateway_intercepts", "intercepted TLS")
        )
        worker2, docker2, root2 = setup_worker(
            tmp_path, api2, ScriptedSession([done()]), route=refused_route
        )
        await worker2.run()
        assert api2.posts("/block")[0]["reason"] == "env_integration_gateway_intercepts"
        assert "run" not in docker2.verbs()
        assert not root2.exists()
        assert TOKEN not in json.dumps(api2.posts("/block"))

    async def test_mcp_grant_lifecycle_and_codex_constraints(
        self, tmp_path: Path
    ) -> None:
        api = IntegrationArgus(kind="mcp")
        mcp = RecordingMcp()
        holder: dict[str, Any] = {}

        async def check_and_revoke() -> None:
            assert mcp.tokens == [f"{TOKEN}-v1"]
            assert mcp.sessions[-1] == {
                "argus-integration-staging": McpServerEntry("http", GRANT)
            }
            assert "KUBECONFIG" not in holder["s"].env
            await holder["w"].beat()
            assert mcp.renewed == 1
            api.readiness = "revoked"
            await holder["w"].beat()
            assert (TASK, None) in mcp.revoked
            assert mcp.sessions[-1] == {}

        session = ScriptedSession([Call(check_and_revoke), done()])
        holder["s"] = session
        worker, docker, _ = setup_worker(tmp_path, api, session, mcp=mcp)
        holder["w"] = worker
        await worker.run()
        assert TOKEN not in " ".join(docker.run_args())
        assert GRANT not in " ".join(docker.run_args())

        # Codex refuses legacy HTTP+SSE before container starts.
        api_codex = IntegrationArgus(provider="openai", kind="mcp")
        mcp_refused = RecordingMcp(refuse=True)
        w_codex, d_codex, _ = setup_worker(
            tmp_path, api_codex, ScriptedSession([done()]), mcp=mcp_refused
        )
        await w_codex.run()
        assert api_codex.posts("/block")[0]["reason"] == "env_integration_unsupported"
        assert "run" not in d_codex.verbs()
        assert mcp_refused.limits == [("http",)]

        # No broker configured -> blocks.
        api_none = IntegrationArgus(kind="mcp")
        w_none, d_none, _ = setup_worker(
            tmp_path, api_none, ScriptedSession([done()]), mcp=None
        )
        await w_none.run()
        assert (
            api_none.posts("/block")[0]["reason"] == "env_integration_route_unavailable"
        )
        assert "run" not in d_none.verbs()
