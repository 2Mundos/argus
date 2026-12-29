"""The native worker's integrations channel as the acceptance tests' channel host.

Same surface as `test_integration_kubectl_e2e.NodeChannelHost` (`install`, `recheck`,
`direct_hosts`, `overrides`, `session`), but the installer, the Kubernetes route and the
MCP broker are `argus_worker.integrations`, run in this process, and every call they
make to Argus is answered by the API's own `delivery.status` and `delivery.deliver`
(docs/specs/integrations.spec.md 3.6). Selected with ARGUS_ACCEPTANCE_WORKER=1.
"""

import dataclasses
import json
from pathlib import Path
from typing import Any

from argus_api.secrets import MemorySecretStore
from argus_worker.integrations.install import (
    ClientSource,
    InstalledIntegration,
    InstalledIntegrations,
    IntegrationTransports,
    install_task_integrations,
    integration_mcp_hosts,
    recheck_task_integrations,
)
from argus_worker.integrations.mcp import McpBroker
from argus_worker.integrations.route import KubernetesRoute
from argus_worker.integrations.types import McpServerEntry, Refused
from test_integration_delivery import deliver, status


def _jsonable(model) -> dict:
    return json.loads(model.model_dump_json())


class _Client:
    """What `ClientSource` calls on the Argus API client, answered by the API service."""

    def __init__(self, host: "NativeChannelHost") -> None:
        self._host = host

    async def integrations_status(self, task_id: str, attempt: int) -> list[dict]:
        h = self._host
        states = await status(h.db, h.store, task_id, attempt, h.agent)
        return [_jsonable(s) for s in states]

    async def integrations_credential(
        self, task_id: str, integration_id: str, attempt: int, version: int
    ) -> dict:
        h = self._host
        cred = await deliver(
            h.db, h.store, task_id, integration_id, attempt, h.agent, version=version
        )
        return {**_jsonable(cred), **h.overrides}


class _SessionFile:
    """The session's MCP config: the file the tests read, replaced on every `set`."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def set(self, servers: dict[str, McpServerEntry]) -> None:
        self._path.write_text(
            json.dumps({k: {"type": v.type, "url": v.url} for k, v in servers.items()})
        )


def _installed_json(installed: InstalledIntegrations) -> dict[str, Any]:
    return {**dataclasses.asdict(installed), "dir": str(installed.dir)}


def _installed_from(data: dict[str, Any]) -> InstalledIntegrations:
    items = []
    for i in data["integrations"]:
        tools = i.get("tools")
        items.append(
            InstalledIntegration(
                **{**i, "tools": None if tools is None else tuple(tools)}
            )
        )
    return InstalledIntegrations(
        **{**data, "dir": Path(data["dir"]), "integrations": tuple(items)}
    )


class NativeChannelHost:
    """One worker's channel as `agent`. `hosts` maps the clusters' names to the
    addresses the route's pinned lookup resolves them to; `overrides` changes what
    delivery returns, as a tampered or misconfigured integration would."""

    def __init__(
        self,
        db,
        store: MemorySecretStore,
        agent: str,
        *,
        hosts: dict[str, list[str]],
        mcp_host: str,
        mcp_ca: bytes | None = None,
        session: Path | None = None,
    ) -> None:
        self.db, self.store, self.agent = db, store, agent
        self.hosts, self.mcp_host = hosts, mcp_host
        self.mcp_ca, self.session = mcp_ca, session
        self.overrides: dict = {}
        self._source = ClientSource(_Client(self))

    async def _lookup(self, host: str) -> list[str]:
        if host in self.hosts:
            return self.hosts[host]
        raise OSError("not found")

    async def __aenter__(self) -> "NativeChannelHost":
        async def loopback() -> str:
            return "127.0.0.1"

        async def mcp_bind() -> str:
            return self.hosts[self.mcp_host][0]

        route = KubernetesRoute(bind_host=loopback, lookup=self._lookup)
        # The MCP broker on this host's IPv4, as socket mode binds it: grant URLs name
        # the address literally. It trusts only the test's CA.
        mcp = (
            McpBroker(
                bind_host=mcp_bind,
                public_host=self.hosts[self.mcp_host][0],
                ca=[self.mcp_ca.decode()],
                lookup=self._lookup,
            )
            if self.mcp_ca
            else None
        )
        self._route, self._mcp = route, mcp
        self._transports = IntegrationTransports(
            transport=route,
            mcp=mcp,
            session_mcp=_SessionFile(self.session) if self.session else None,
        )
        return self

    async def __aexit__(self, *exc) -> None:
        await self._route.close()
        if self._mcp:
            await self._mcp.close()

    async def install(
        self, group: Path, task_id: str, iid: str, attempt=1, engine="anthropic"
    ) -> dict:
        group.mkdir(exist_ok=True)
        out = await install_task_integrations(
            group_dir=group,
            task_id=task_id,
            attempt=attempt,
            selected=[iid],
            engine_provider=engine,
            executor_provider=None,
            source=self._source,
            transports=self._transports,
        )
        if isinstance(out, Refused):
            return {"ok": False, "reason": out.reason, "error": out.error}
        assert out.installed is not None
        return {"ok": True, "installed": _installed_json(out.installed)}

    async def recheck(self, group: Path, installed: dict) -> dict:
        out = await recheck_task_integrations(
            group, _installed_from(installed), self._source, self._transports
        )
        return {
            "state": out.state,
            "installed": _installed_json(out.installed) if out.installed else None,
            "why": out.why,
        }

    def direct_hosts(self, servers: dict[str, dict[str, Any]]) -> list[str]:
        """The hosts the session reaches direct for these MCP servers."""
        return integration_mcp_hosts(
            {k: McpServerEntry(**v) for k, v in servers.items()}
        )
