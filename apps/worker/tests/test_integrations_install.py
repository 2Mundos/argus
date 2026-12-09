"""Port of `integrations/nanoclaw/argus-integrations.test.ts` (install + Kubernetes route)."""

import base64
import json
import os
import re
import ssl
import subprocess
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from argus_worker.integrations.install import (
    KUBECONFIG_FILE,
    TASK_INTEGRATIONS_DIR,
    Installed,
    IntegrationError,
    IntegrationTransports,
    install_task_integrations,
    integration_lines,
    recheck_task_integrations,
    remove_task_integrations,
    render_kubeconfig,
    sweep_task_integrations,
    task_integrations_path,
    with_integration_servers,
)
from argus_worker.integrations.route import (
    KubernetesRoute,
    NicAddress,
    internal_address,
    kubernetes_route_from_env,
    route_bind_address,
    system_interfaces,
)
from argus_worker.integrations.types import (
    AttemptRef,
    IntegrationRoute,
    IntegrationState,
    KubernetesCredential,
    McpCredential,
    McpOpenOk,
    McpRoute,
    McpServerEntry,
    Refused,
    RouteOk,
)

SECRET = "fake-token-NEVER-IN-A-PROMPT"
TASK = "0b5a3a6e-8f4c-4d0e-9a51-7c1f2b3d4e5f"


class ApiError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(f"{code}: the API message may echo {SECRET}")
        self.status = status
        self.code = code


class FakeIntegrationsSource:
    def __init__(self, entries: Sequence[dict[str, Any]] | None = None) -> None:
        raw = entries if entries is not None else [{}]
        self.rows: list[dict[str, Any]] = []
        for i, e in enumerate(raw):
            kind = e.get("kind", "kubernetes")
            tool_policy = e.get("tool_policy")
            tools = e.get("tools", ["search"])
            if kind == "mcp" and tool_policy is None:
                tool_policy = "all" if tools is None else "allowlist"
            self.rows.append(
                {
                    "integration_id": e.get("integration_id", f"int-{i}"),
                    "kind": kind,
                    "name": e.get(
                        "name",
                        f"{'server' if kind == 'mcp' else 'cluster'}-{i}",
                    ),
                    "namespace": None
                    if kind == "mcp"
                    else e.get("namespace", "team-a"),
                    "tool_policy": tool_policy if kind == "mcp" else None,
                    "tools": tools,
                    "url": e.get("url", "https://mcp.example.test/mcp"),
                    "secret_version": e.get("secret_version", 1),
                    "config_version": e.get("config_version", 1),
                    "expires_at": e.get("expires_at", "2026-12-01T00:00:00Z"),
                    "readiness": e.get("readiness", "ready"),
                    "token": e.get("token", f"{SECRET}-{i}"),
                    "ca_data": (
                        base64.b64encode(b"PEM").decode()
                        if "ca_data" not in e
                        else e["ca_data"]
                    ),
                }
            )
        self.calls: list[str] = []
        self.status_error: BaseException | None = None
        self.race_once = False
        self.cred_override: (
            Callable[
                [KubernetesCredential | McpCredential],
                KubernetesCredential | McpCredential,
            ]
            | None
        ) = None

    async def status(self, task_id: str, attempt: int) -> list[IntegrationState]:
        self.calls.append(f"status:{task_id}:{attempt}")
        if self.status_error is not None:
            raise self.status_error
        return [
            IntegrationState(
                integration_id=r["integration_id"],
                kind=r["kind"],
                name=r["name"],
                namespace=r["namespace"],
                tool_policy=r["tool_policy"],
                secret_version=r["secret_version"],
                config_version=r["config_version"],
                expires_at=r["expires_at"],
                readiness=r["readiness"],
            )
            for r in self.rows
        ]

    async def credential(
        self, task_id: str, integration_id: str, attempt: int, version: int
    ) -> KubernetesCredential | McpCredential:
        self.calls.append(f"credential:{integration_id}:{attempt}:{version}")
        r = next(x for x in self.rows if x["integration_id"] == integration_id)
        if self.race_once:
            self.race_once = False
            r["secret_version"] += 1
            r["token"] = f"{SECRET}-rotated"
        if version != r["secret_version"]:
            raise ApiError(409, "integration_changed")
        if r["readiness"] != "ready":
            raise ApiError(409, f"integration_{r['readiness']}")
        cred: KubernetesCredential | McpCredential
        if r["kind"] == "mcp":
            cred = McpCredential(
                integration_id=r["integration_id"],
                name=r["name"],
                url=r["url"],
                tools=None if r["tool_policy"] == "all" else r["tools"],
                tool_policy="all" if r["tool_policy"] == "all" else "allowlist",
                access="read_write" if r["tool_policy"] == "all" else "read_only",
                token=r["token"],
                secret_version=r["secret_version"],
                config_version=r["config_version"],
                expires_at=r["expires_at"],
            )
        else:
            cred = KubernetesCredential(
                integration_id=r["integration_id"],
                name=r["name"],
                server="https://k8s.example.test:6443",
                namespace=r["namespace"] or "",
                ca_data=r["ca_data"],
                access="read_only",
                token=r["token"],
                secret_version=r["secret_version"],
                config_version=r["config_version"],
                expires_at=r["expires_at"],
            )
        return self.cred_override(cred) if self.cred_override else cred


def grant_url(iid: str) -> str:
    return f"http://argus:grant-{iid}@172.17.0.1:7000"


class FakeRouteTransport:
    def __init__(
        self,
        answer: Callable[[Sequence[IntegrationRoute]], RouteOk | Refused] | None = None,
    ) -> None:
        self.opened: list[tuple[AttemptRef, list[IntegrationRoute]]] = []
        self.revoked: list[tuple[str, int | None]] = []
        self._answer = answer

    async def open(
        self, who: AttemptRef, routes: Sequence[IntegrationRoute]
    ) -> RouteOk | Refused:
        self.opened.append((who, list(routes)))
        if self._answer is not None:
            return self._answer(routes)
        return RouteOk({r.integration_id: grant_url(r.integration_id) for r in routes})

    def revoke(self, task_id: str, attempt: int | None = None) -> None:
        self.revoked.append((task_id, attempt))


class FakeMcpBroker:
    def __init__(
        self,
        answer: Callable[[Sequence[McpRoute]], McpOpenOk | Refused] | None = None,
    ) -> None:
        self.opened: list[tuple[AttemptRef, list[McpRoute]]] = []
        self.renewed: list[tuple[str, int]] = []
        self.revoked: list[tuple[str, int | None]] = []
        self._answer = answer

    async def open(
        self, who: AttemptRef, routes: Sequence[McpRoute]
    ) -> McpOpenOk | Refused:
        self.opened.append((who, list(routes)))
        if self._answer is not None:
            return self._answer(routes)
        return McpOpenOk(
            {
                r.integration_id: McpServerEntry(
                    "http",
                    f"http://host.docker.internal:7001/mcp/grant-{r.integration_id}",
                )
                for r in routes
            }
        )

    def renew(self, task_id: str, attempt: int) -> None:
        self.renewed.append((task_id, attempt))

    def revoke(self, task_id: str, attempt: int | None = None) -> None:
        self.revoked.append((task_id, attempt))


class FakeSessionMcp:
    def __init__(self) -> None:
        self.sets: list[dict[str, McpServerEntry]] = []

    async def set(self, servers: dict[str, McpServerEntry]) -> None:
        self.sets.append(dict(servers))


def host_path(group_dir: Path, container_path: str | None) -> Path:
    assert container_path is not None
    rel = os.path.relpath(container_path, "/workspace/agent")
    return group_dir / rel


async def do_install(
    group_dir: Path,
    source: Any,
    **over: Any,
):
    kw: dict[str, Any] = {
        "group_dir": group_dir,
        "task_id": TASK,
        "attempt": 1,
        "selected": ["int-0"],
        "engine_provider": "anthropic",
        "executor_provider": None,
        "source": source,
        "transports": over.pop(
            "transports", IntegrationTransports(transport=FakeRouteTransport())
        ),
    }
    kw.update(over)
    return await install_task_integrations(**kw)


class TestInstallTaskIntegrations:
    async def test_writes_private_namespace_pinned_kubeconfig(
        self, tmp_path: Path
    ) -> None:
        argus = FakeIntegrationsSource([{}, {"namespace": "team-b", "ca_data": None}])
        got = await do_install(tmp_path, argus, selected=["int-0", "int-1"])
        assert isinstance(got, Installed) and got.installed is not None
        inst = got.installed
        assert inst.kubeconfig is not None
        assert re.fullmatch(
            rf"/workspace/agent/{TASK_INTEGRATIONS_DIR}/{TASK}/1-[0-9a-f-]{{36}}/kubeconfig",
            inst.kubeconfig,
        )
        file = host_path(tmp_path, inst.kubeconfig)
        assert (file.stat().st_mode & 0o777) == 0o600
        assert (file.parent.stat().st_mode & 0o777) == 0o700
        assert (task_integrations_path(tmp_path, TASK).stat().st_mode & 0o777) == 0o700
        assert ((tmp_path / TASK_INTEGRATIONS_DIR).stat().st_mode & 0o777) == 0o700
        assert os.listdir(file.parent) == [KUBECONFIG_FILE]

        cfg = json.loads(file.read_text())
        assert cfg["current-context"] == "cluster-0"
        assert [c["context"]["namespace"] for c in cfg["contexts"]] == [
            "team-a",
            "team-b",
        ]
        assert cfg["clusters"][0]["cluster"]["certificate-authority-data"]
        assert cfg["clusters"][0]["cluster"]["proxy-url"] == grant_url("int-0")
        assert cfg["clusters"][1]["cluster"] == {
            "server": "https://k8s.example.test:6443",
            "proxy-url": grant_url("int-1"),
        }
        assert "insecure" not in file.read_text()
        assert cfg["users"][0]["user"]["token"] == f"{SECRET}-0"
        assert argus.calls == [
            f"status:{TASK}:1",
            "credential:int-0:1:1",
            "credential:int-1:1:1",
        ]

    async def test_tells_model_path_namespace_expiry_never_token(
        self, tmp_path: Path
    ) -> None:
        got = await do_install(tmp_path, FakeIntegrationsSource())
        assert isinstance(got, Installed) and got.installed is not None
        text = "\n".join(integration_lines(got.installed))
        assert got.installed.kubeconfig and got.installed.kubeconfig in text
        assert "namespace team-a" in text
        assert "2026-12-01T00:00:00Z" in text
        assert "kubectl config view --raw" in text
        assert SECRET not in text
        assert SECRET not in repr(got.installed)

    async def test_installs_nothing_without_integrations_and_clears_stale(
        self, tmp_path: Path
    ) -> None:
        argus = FakeIntegrationsSource()
        first = await do_install(tmp_path, argus)
        assert isinstance(first, Installed) and first.installed is not None
        got = await do_install(tmp_path, argus, attempt=2, selected=[])
        assert got == Installed(None)
        assert not task_integrations_path(tmp_path, TASK).exists()

    async def test_retry_gets_distinct_dir_and_removes_previous(
        self, tmp_path: Path
    ) -> None:
        argus = FakeIntegrationsSource()
        one = await do_install(tmp_path, argus)
        two = await do_install(tmp_path, argus, attempt=2)
        assert isinstance(one, Installed) and one.installed is not None
        assert isinstance(two, Installed) and two.installed is not None
        assert two.installed.dir != one.installed.dir
        assert not one.installed.dir.exists()
        assert os.listdir(task_integrations_path(tmp_path, TASK)) == [
            two.installed.dir.name
        ]

    @pytest.mark.parametrize(
        ("readiness", "reason"),
        [
            ("revoked", "env_integration_unavailable"),
            ("expired", "env_integration_unavailable"),
            ("unvalidated", "env_integration_unavailable"),
            ("secret_missing", "env_integration_unavailable"),
            ("store_unavailable", "env_integration_unavailable"),
        ],
    )
    async def test_fails_closed_when_not_ready(
        self, tmp_path: Path, readiness: str, reason: str
    ) -> None:
        argus = FakeIntegrationsSource([{}, {"readiness": readiness}])
        got = await do_install(tmp_path, argus, selected=["int-0", "int-1"])
        assert isinstance(got, Refused) and got.reason == reason
        assert f"cluster-1 ({readiness})" in got.error
        assert not any(c.startswith("credential") for c in argus.calls)
        assert not task_integrations_path(tmp_path, TASK).exists()

    @pytest.mark.parametrize(
        ("over", "want"),
        [
            ({"engine_provider": "cursor"}, "a harness engine"),
            ({"engine_provider": None}, "a harness engine"),
            ({"executor_provider": "openai"}, "a Claude executor"),
            ({"executor_provider": "local"}, "a Claude executor"),
        ],
    )
    async def test_refuses_unconfineable_engine_before_fetching(
        self, tmp_path: Path, over: dict[str, Any], want: str
    ) -> None:
        argus = FakeIntegrationsSource()
        got = await do_install(tmp_path, argus, **over)
        assert isinstance(got, Refused)
        assert got.reason == "env_integration_unsupported"
        assert want in got.error
        assert argus.calls == []

    @pytest.mark.parametrize("provider", ["local", "custom", "openai"])
    async def test_installs_kubernetes_for_supported_engines(
        self, tmp_path: Path, provider: str
    ) -> None:
        got = await do_install(
            tmp_path, FakeIntegrationsSource(), engine_provider=provider
        )
        assert isinstance(got, Installed) and got.installed is not None
        assert (
            got.installed.kubeconfig
            and TASK_INTEGRATIONS_DIR in got.installed.kubeconfig
        )

    async def test_maps_api_refusals_without_message_leak(self, tmp_path: Path) -> None:
        for status, code, reason in [
            (403, "not_assignee", "env_integration_unavailable"),
            (409, "stale_attempt", "env_integration_unavailable"),
            (403, "integration_not_selected", "env_integration_invalid"),
            (409, "integration_engine_unsupported", "env_integration_unsupported"),
            (503, "secret_store_unavailable", "env_integration_unavailable"),
        ]:
            argus = FakeIntegrationsSource()
            argus.status_error = ApiError(status, code)
            got = await do_install(tmp_path, argus)
            assert got == Refused(reason, f"Argus refused: {code}")

        argus2 = FakeIntegrationsSource()
        argus2.status_error = ConnectionError(f"fetch failed for {SECRET}")
        got2 = await do_install(tmp_path, argus2)
        assert got2 == Refused("env_integration_unavailable", "Argus unreachable")

    async def test_rereads_after_rotation_raced_fetch(self, tmp_path: Path) -> None:
        argus = FakeIntegrationsSource()
        argus.race_once = True
        got = await do_install(tmp_path, argus)
        assert isinstance(got, Installed) and got.installed is not None
        assert got.installed.integrations[0].secret_version == 2
        assert (
            f"{SECRET}-rotated"
            in host_path(tmp_path, got.installed.kubeconfig).read_text()
        )

    @pytest.mark.parametrize(
        "bad",
        [
            {"server": "http://k8s.example.test"},
            {"server": "https://user:pw@k8s.example.test"},
            {"namespace": "../etc"},
            {"name": "../../x"},
            {"ca_data": "not base64!"},
            {"token": "a b"},
            {"secret_version": 7},
        ],
    )
    async def test_refuses_unsafe_credential(
        self, tmp_path: Path, bad: dict[str, Any]
    ) -> None:
        argus = FakeIntegrationsSource()
        argus.cred_override = lambda c: c.model_copy(update=bad)
        got = await do_install(tmp_path, argus)
        assert isinstance(got, Refused) and got.reason == "env_integration_invalid"
        assert SECRET not in repr(got)
        assert not task_integrations_path(tmp_path, TASK).exists()

    async def test_refuses_non_uuid_and_symlinks_and_shared_dir(
        self, tmp_path: Path
    ) -> None:
        got = await do_install(
            tmp_path, FakeIntegrationsSource(), task_id="../../escape"
        )
        assert isinstance(got, Refused) and got.reason == "env_integration_invalid"

        for kind in ("root", "task"):
            g = tmp_path / f"g-{kind}"
            outside = tmp_path / f"outside-{kind}"
            g.mkdir()
            outside.mkdir()
            if kind == "root":
                os.symlink(outside, g / TASK_INTEGRATIONS_DIR)
            else:
                (g / TASK_INTEGRATIONS_DIR).mkdir(mode=0o700)
                os.symlink(outside, task_integrations_path(g, TASK))
            res = await do_install(g, FakeIntegrationsSource())
            assert isinstance(res, Refused) and res.reason == "env_integration_invalid"
            assert os.listdir(outside) == []

        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / TASK_INTEGRATIONS_DIR).mkdir(mode=0o700)
        td = task_integrations_path(shared, TASK)
        td.mkdir(mode=0o755)
        td.chmod(0o755)
        res_shared = await do_install(shared, FakeIntegrationsSource())
        assert isinstance(res_shared, Refused)
        assert res_shared.reason == "env_integration_invalid"

    async def test_blocks_with_route_refusal_and_fails_closed_without_route(
        self, tmp_path: Path
    ) -> None:
        argus = FakeIntegrationsSource()
        stale = await do_install(tmp_path, argus)
        assert isinstance(stale, Installed)
        route = FakeRouteTransport(
            lambda _rs: Refused(
                "env_integration_gateway_intercepts",
                "cluster-0: something intercepts TLS",
            )
        )
        got = await do_install(
            tmp_path,
            argus,
            attempt=2,
            transports=IntegrationTransports(transport=route),
        )
        assert got == Refused(
            "env_integration_gateway_intercepts",
            "cluster-0: something intercepts TLS",
        )
        assert not task_integrations_path(tmp_path, TASK).exists()
        assert route.revoked == [(TASK, None)]
        assert SECRET not in repr(route.opened)

        no_route = await do_install(tmp_path, argus, transports=IntegrationTransports())
        assert no_route == Refused(
            "env_integration_route_unavailable", "no Kubernetes route is configured"
        )

    async def test_authorizes_each_tunnel_against_argus(self, tmp_path: Path) -> None:
        argus = FakeIntegrationsSource([{}, {}])
        route = FakeRouteTransport()
        got = await do_install(
            tmp_path,
            argus,
            attempt=3,
            selected=["int-0", "int-1"],
            transports=IntegrationTransports(transport=route),
        )
        assert isinstance(got, Installed)
        one, two = route.opened[0][1]
        argus.calls.clear()
        assert await one.authorize() is True
        assert argus.calls == [f"status:{TASK}:3"]
        argus.rows[0]["readiness"] = "revoked"
        assert await one.authorize() is False
        assert await two.authorize() is True
        argus.rows[1]["config_version"] = 2
        assert await two.authorize() is False
        argus.rows[1]["config_version"] = 1
        argus.rows[1]["secret_version"] = 2
        assert await two.authorize() is False
        argus.rows.pop(1)
        assert await two.authorize() is False
        argus.status_error = ApiError(409, "stale_attempt")
        with pytest.raises(ApiError):
            await one.authorize()


class TestRecheckAndMcpIntegrations:
    async def test_recheck_keeps_removes_refreshes_and_revokes_route(
        self, tmp_path: Path
    ) -> None:
        argus = FakeIntegrationsSource()
        res = await do_install(tmp_path, argus)
        assert isinstance(res, Installed) and res.installed is not None
        inst = res.installed
        file = host_path(tmp_path, inst.kubeconfig)

        kept = await recheck_task_integrations(tmp_path, inst, argus)
        assert kept.state == "kept"
        assert file.exists()

        argus.status_error = ApiError(503, "unavailable")
        assert (await recheck_task_integrations(tmp_path, inst, argus)).state == "kept"
        argus.status_error = ConnectionError("fetch failed")
        assert (await recheck_task_integrations(tmp_path, inst, argus)).state == "kept"

        argus.status_error = None
        argus.rows[0]["secret_version"] = 2
        argus.rows[0]["token"] = f"{SECRET}-v2"
        before_ino = file.lstat().st_ino
        route = FakeRouteTransport()
        refreshed = await recheck_task_integrations(
            tmp_path, inst, argus, IntegrationTransports(transport=route)
        )
        assert refreshed.state == "refreshed"
        assert refreshed.installed is not None
        assert refreshed.installed.kubeconfig == inst.kubeconfig
        assert f"{SECRET}-v2" in file.read_text()
        assert file.lstat().st_ino != before_ino
        assert (file.stat().st_mode & 0o777) == 0o600

        argus.rows[0]["readiness"] = "revoked"
        removed = await recheck_task_integrations(
            tmp_path,
            refreshed.installed,
            argus,
            IntegrationTransports(transport=route),
        )
        assert removed.state == "removed"
        assert removed.installed is None
        assert removed.why and "revoked" in removed.why
        assert route.revoked == [(TASK, None)]
        assert not task_integrations_path(tmp_path, TASK).exists()

    async def test_mcp_install_recheck_and_codex_constraints(
        self, tmp_path: Path
    ) -> None:
        assert with_integration_servers(
            {
                "argus": {"type": "http", "url": "http://argus/mcp"},
                "argus-integration-old": {
                    "type": "sse",
                    "url": "http://broker/mcp/old",
                },
            },
            {
                "argus-integration-radar": McpServerEntry(
                    "http", "http://broker/mcp/new"
                )
            },
        ) == {
            "argus": {"type": "http", "url": "http://argus/mcp"},
            "argus-integration-radar": {"type": "http", "url": "http://broker/mcp/new"},
        }

        mcp_row = {"kind": "mcp", "integration_id": "mcp-0", "name": "radar"}
        argus = FakeIntegrationsSource(
            [
                mcp_row,
                {"kind": "mcp", "integration_id": "mcp-1", "name": "rw", "tools": None},
            ]
        )
        broker = FakeMcpBroker()
        sess = FakeSessionMcp()
        got = await do_install(
            tmp_path,
            argus,
            selected=["mcp-0", "mcp-1"],
            transports=IntegrationTransports(mcp=broker, session_mcp=sess),
        )
        assert isinstance(got, Installed) and got.installed is not None
        assert got.installed.kubeconfig is None
        assert sess.sets[0] == {
            "argus-integration-radar": McpServerEntry(
                "http", "http://host.docker.internal:7001/mcp/grant-mcp-0"
            ),
            "argus-integration-rw": McpServerEntry(
                "http", "http://host.docker.internal:7001/mcp/grant-mcp-1"
            ),
        }
        text = "\n".join(integration_lines(got.installed))
        assert "`mcp__argus-integration-radar__search`" in text
        assert "every tool it lists" in text
        assert SECRET not in text

        recheck = await recheck_task_integrations(
            tmp_path,
            got.installed,
            argus,
            IntegrationTransports(mcp=broker, session_mcp=sess),
        )
        assert recheck.state == "kept"
        assert broker.renewed == [(TASK, 1)]

        argus.rows[0]["readiness"] = "revoked"
        rev = await recheck_task_integrations(
            tmp_path,
            got.installed,
            argus,
            IntegrationTransports(mcp=broker, session_mcp=sess),
        )
        assert rev.state == "removed"
        assert broker.revoked == [(TASK, None)]
        assert sess.sets[-1] == {}

        # Codex requests Streamable HTTP only; refusal clears kubeconfig too.
        codex_argus = FakeIntegrationsSource([{}, mcp_row])
        refused_broker = FakeMcpBroker(
            lambda _r: Refused("env_integration_unsupported", "no legacy SSE")
        )
        codex_got = await do_install(
            tmp_path,
            codex_argus,
            selected=["int-0", "mcp-0"],
            engine_provider="openai",
            transports=IntegrationTransports(
                transport=FakeRouteTransport(),
                mcp=refused_broker,
                session_mcp=sess,
            ),
        )
        assert isinstance(codex_got, Refused)
        assert codex_got.reason == "env_integration_unsupported"
        assert refused_broker.opened[0][1][0].transports == ("http",)
        assert not task_integrations_path(tmp_path, TASK).exists()

    async def test_cleanup_and_kubeconfig_rendering(self, tmp_path: Path) -> None:
        other = str(uuid.uuid4())
        argus = FakeIntegrationsSource()
        await do_install(tmp_path, argus)
        await do_install(tmp_path, argus, task_id=other)
        await remove_task_integrations(tmp_path, TASK)
        await remove_task_integrations(tmp_path, TASK)
        assert not task_integrations_path(tmp_path, TASK).exists()
        assert task_integrations_path(tmp_path, other).exists()
        await sweep_task_integrations(tmp_path)
        assert os.listdir(tmp_path / TASK_INTEGRATIONS_DIR) == []

        cred = KubernetesCredential(
            integration_id="i",
            name="c",
            server="https://x.test",
            namespace="ns",
            ca_data=None,
            access="read_only",
            token="t",
            secret_version=1,
            config_version=1,
            expires_at=None,
        )
        text = render_kubeconfig([cred], {"i": grant_url("i")})
        assert "insecure" not in text.lower()
        assert json.loads(text)["contexts"][0]["context"]["namespace"] == "ns"
        with pytest.raises(IntegrationError, match="no route"):
            render_kubeconfig([cred], {})


class TestKubernetesRouteTopologyAndValidation:
    @pytest.mark.parametrize(
        "ip",
        [
            "127.0.0.1",
            "::1",
            "169.254.169.254",
            "0.0.0.0",
            "::",
            "fe80::1",
            "224.0.0.1",
            "240.0.0.1",
            "::ffff:127.0.0.1",
            "nonsense",
        ],
    )
    def test_internal_address_refuses_internal_ips(self, ip: str) -> None:
        assert internal_address(ip) is True

    @pytest.mark.parametrize(
        "ip", ["10.0.0.1", "172.17.0.2", "192.168.1.1", "203.0.113.7", "2001:db8::1"]
    )
    def test_internal_address_allows_routable_ips(self, ip: str) -> None:
        assert internal_address(ip) is False

    @staticmethod
    def _nics() -> dict[str, list[NicAddress]]:
        return {
            "lo": [NicAddress("127.0.0.1", "IPv4", True)],
            "eth0": [
                NicAddress("172.30.0.5", "IPv4", False),
                NicAddress("fe80::42", "IPv6", False),
            ],
            "docker0": [NicAddress("172.17.0.1", "IPv4", False)],
            "multi": [
                NicAddress("10.1.0.1", "IPv4", False),
                NicAddress("10.2.0.1", "IPv4", False),
            ],
            "linklocal": [NicAddress("169.254.10.1", "IPv4", False)],
        }

    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            ("172.30.0.5", "172.30.0.5"),
            ("if:eth0", "172.30.0.5"),
            ("if:docker0", "172.17.0.1"),
        ],
    )
    def test_route_bind_address_accepts(self, spec: str, expected: str) -> None:
        assert route_bind_address(spec, self._nics) == expected

    @pytest.mark.parametrize(
        "spec",
        [
            "0.0.0.0",
            "::",
            "127.0.0.1",
            "if:lo",
            "169.254.10.1",
            "if:linklocal",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "fe80::42",
            "2001:db8::1",
            "k8s-route.internal",
            "172.30.0.6",
            "172.030.0.5",
            "172.30.0.5:8080",
            "if:eth1",
            "if:multi",
            "if:",
            "if:../eth0",
            "",
        ],
    )
    def test_route_bind_address_refuses(self, spec: str) -> None:
        assert route_bind_address(spec, self._nics) is None

    async def test_kubernetes_route_from_env_fails_closed(self) -> None:
        async def allow() -> bool:
            return True

        some = IntegrationRoute(
            "int-0", "prod", "https://k8s.example.test:6443", None, allow
        )
        for bind in ("172.30.0.6", "0.0.0.0", ""):
            r = kubernetes_route_from_env(
                {"ARGUS_INTEGRATION_ROUTE_BIND": bind}, self._nics
            )
            try:
                got = await r.open(AttemptRef(TASK, 1), [some])
                assert got == Refused(
                    "env_integration_route_unavailable",
                    "ARGUS_INTEGRATION_ROUTE_BIND does not name one IPv4 address of a "
                    "local non-internal interface",
                )
            finally:
                await r.close()

        no_bridge = {k: v for k, v in self._nics().items() if k != "docker0"}
        r2 = kubernetes_route_from_env({}, lambda: no_bridge)
        try:
            got2 = await r2.open(AttemptRef(TASK, 1), [some])
            assert got2 == Refused(
                "env_integration_route_unavailable",
                "this worker has no docker bridge address for the Kubernetes route",
            )
        finally:
            await r2.close()


def _host_ip() -> str | None:
    for addrs in system_interfaces().values():
        for a in addrs:
            if a.family == "IPv4" and not a.internal:
                return a.address
    return None


async def test_kubernetes_route_end_to_end_tls_and_scoping(tmp_path: Path) -> None:
    ip = _host_ip()
    if ip is None:
        pytest.skip("no non-loopback IPv4 interface here")

    import asyncio

    name = "k8s.example.test"

    def openssl(*args: str) -> None:
        subprocess.run(
            ["openssl", *args], cwd=tmp_path, check=True, capture_output=True
        )

    def make_ca(prefix: str) -> tuple[str, Path, Path]:
        ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
        openssl(
            "req",
            "-x509",
            *ec,
            "-keyout",
            f"{prefix}-ca.key",
            "-out",
            f"{prefix}-ca.pem",
            "-days",
            "2",
            "-subj",
            f"/CN={prefix} test CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        )
        (tmp_path / f"{prefix}.ext").write_text(
            f"subjectAltName=DNS:{name},IP:{ip}\nbasicConstraints=CA:FALSE\n"
        )
        openssl(
            "req",
            *ec,
            "-keyout",
            f"{prefix}.key",
            "-out",
            f"{prefix}.csr",
            "-subj",
            "/CN=k8s",
        )
        openssl(
            "x509",
            "-req",
            "-in",
            f"{prefix}.csr",
            "-CA",
            f"{prefix}-ca.pem",
            "-CAkey",
            f"{prefix}-ca.key",
            "-CAcreateserial",
            "-out",
            f"{prefix}.pem",
            "-days",
            "2",
            "-extfile",
            f"{prefix}.ext",
        )
        return (
            (tmp_path / f"{prefix}-ca.pem").read_text(),
            tmp_path / f"{prefix}.pem",
            tmp_path / f"{prefix}.key",
        )

    cluster_ca, cluster_cert, cluster_key = make_ca("cluster")
    _, impostor_cert, impostor_key = make_ca("impostor")

    served: list[str] = []

    async def handle_tls(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            data = await reader.read(4096)
            if not data:
                return
            served.append(data.decode("latin1"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
        except OSError:
            return
        finally:
            writer.close()

    ctx_cluster = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx_cluster.load_cert_chain(str(cluster_cert), str(cluster_key))
    ctx_impostor = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx_impostor.load_cert_chain(str(impostor_cert), str(impostor_key))

    srv_cluster = await asyncio.start_server(handle_tls, ip, 0, ssl=ctx_cluster)
    srv_impostor = await asyncio.start_server(handle_tls, ip, 0, ssl=ctx_impostor)
    cluster_port = srv_cluster.sockets[0].getsockname()[1]
    impostor_port = srv_impostor.sockets[0].getsockname()[1]

    allowed = True
    auth_calls = 0

    async def authorize() -> bool:
        nonlocal auth_calls
        auth_calls += 1
        return allowed

    async def lookup(host: str) -> list[str]:
        if host == name:
            return [ip]
        raise OSError("not found")

    route_srv = KubernetesRoute(
        bind_host=lambda: asyncio.sleep(0, result="127.0.0.1"),
        lookup=lookup,
    )
    try:
        res = await route_srv.open(
            AttemptRef(TASK, 1),
            [
                IntegrationRoute(
                    "int-0",
                    "prod",
                    f"https://{name}:{cluster_port}",
                    base64.b64encode(cluster_ca.encode()).decode(),
                    authorize,
                )
            ],
        )
        assert isinstance(res, RouteOk)
        proxy = res.proxies["int-0"]
        assert auth_calls == 1
        assert served == []

        u = urlsplit(proxy)
        assert u.hostname == "127.0.0.1" and u.port is not None
        auth_b64 = base64.b64encode(f"{u.username}:{u.password}".encode()).decode()

        async def connect_via(
            authority: str, header_auth: str | None = auth_b64
        ) -> tuple[int, str]:
            r, w = await asyncio.open_connection("127.0.0.1", u.port)
            try:
                req = (
                    f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n"
                    + (
                        f"Proxy-Authorization: Basic {header_auth}\r\n"
                        if header_auth is not None
                        else ""
                    )
                    + "\r\n"
                )
                w.write(req.encode())
                await w.drain()
                head = await r.readuntil(b"\r\n\r\n")
                status = int(head.split()[1])
                if status != 200:
                    return status, ""
                client_ctx = ssl.create_default_context(cadata=cluster_ca)
                await w.start_tls(client_ctx, server_hostname=name)
                w.write(
                    f"GET /pods HTTP/1.1\r\nHost: {authority}\r\n"
                    f"Authorization: Bearer {SECRET}\r\nConnection: close\r\n\r\n".encode()
                )
                await w.drain()
                body = (await r.read()).decode("latin1")
                return status, body
            finally:
                w.close()

        status, body = await connect_via(f"{name}:{cluster_port}")
        assert status == 200
        assert body.endswith("\r\n\r\nok")
        assert auth_calls == 2
        assert SECRET in served[0]

        # Wrong authority -> 403; wrong auth -> 407.
        assert (await connect_via(f"{name}:{cluster_port + 1}"))[0] == 403
        assert (await connect_via(f"{name}:{cluster_port}", "bad"))[0] == 407

        # Denied by authorize -> 403.
        allowed = False
        assert (await connect_via(f"{name}:{cluster_port}"))[0] == 403
        allowed = True

        # Revocation invalidates grant -> 407.
        route_srv.revoke(TASK)
        assert (await connect_via(f"{name}:{cluster_port}"))[0] == 407

        # Impostor CA -> env_integration_gateway_intercepts.
        bad = await route_srv.open(
            AttemptRef(TASK, 2),
            [
                IntegrationRoute(
                    "int-0",
                    "prod",
                    f"https://{name}:{impostor_port}",
                    base64.b64encode(cluster_ca.encode()).decode(),
                    authorize,
                )
            ],
        )
        assert isinstance(bad, Refused)
        assert bad.reason == "env_integration_gateway_intercepts"
    finally:
        await route_srv.close()
        srv_cluster.close()
        srv_impostor.close()
