"""Assembly of the credential proxy: the one place handlers are registered."""

from __future__ import annotations

import asyncio

from argus_api.config import Settings, parse_proxy_bind
from argus_api.db import Database
from argus_api.ops import LoopStats
from argus_api.proxy.ca import CryptographyLeafIssuer, ProxyCA, forge_hosts
from argus_api.proxy.connect import ConnectHandler
from argus_api.proxy.resolver import LeaseResolver
from argus_api.proxy.reverse import ReverseProxy
from argus_api.proxy.server import ProxyServer
from argus_api.proxy.tokens import TokenMinter
from argus_api.secrets import SecretStore


class CredentialProxy:
    """Token minter, lease resolver and listener, run as one supervised task."""

    def __init__(self, settings: Settings, db: Database, secrets: SecretStore) -> None:
        assert settings.credential_proxy_bind is not None
        host, port = parse_proxy_bind(settings.credential_proxy_bind)
        self.tokens = TokenMinter(settings.credential_proxy_ca_path)
        self.resolver = LeaseResolver(db, secrets)
        self.server = ProxyServer(host, port)
        self.stats = self.server.stats
        self.server.reverse = ReverseProxy(self.tokens, self.resolver).handle
        self.ca = ProxyCA(settings.credential_proxy_ca_path)
        self.db = db
        self.server.connect = ConnectHandler(
            self.tokens,
            self.resolver,
            self.ca,
            CryptographyLeafIssuer(self.ca),
            self.server.stats,
        )

    async def prepare(self) -> None:
        """Ensure token key and CA exist on disk before serving HTTP requests."""
        self.tokens.ensure_key()
        self.ca.ensure(await forge_hosts(self.db))

    async def run(self, stats: LoopStats) -> None:
        await self.prepare()
        async with asyncio.TaskGroup() as group:
            group.create_task(self.resolver.watch())
            group.create_task(self.server.serve(stats))
