"""Credential proxy phase 2c: the name-constrained CA and the CONNECT handler."""

import asyncio
import base64
import contextlib
import logging
import ssl
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from argus_api.db import Database
from argus_api.proxy.ca import (
    CA_CERT_FILE,
    CA_KEY_FILE,
    CLOCK_SKEW,
    LEAF_CACHE_SIZE,
    LEAF_VALID,
    STATIC_CREDENTIAL_HOSTS,
    CryptographyLeafIssuer,
    ProxyCA,
    forge_hosts,
)
from argus_api.proxy.connect import ConnectHandler, basic_credentials
from argus_api.proxy.resolver import (
    LEASE_INACTIVE,
    LeaseGrant,
    LeaseResolver,
    ProxyAuthError,
    UpstreamCredential,
)
from argus_api.proxy.reverse import ReverseProxy
from argus_api.proxy.scopes import ForgeTarget, ScopeSpec
from argus_api.proxy.server import Observation, ProxyServer, ProxyStats
from argus_api.proxy.tokens import TokenMinter
from argus_api.secrets import MemorySecretStore
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.x509 import verification
from test_credential_proxy import (
    AGENT,
    add_account,
    add_lease,
    error_of,
    exchange,
    insert_agent,
    jwt,
    release_lease,
    request_head,
    status_of,
)


@pytest.fixture(autouse=True)
async def agent(db: Database) -> None:
    await insert_agent(db, AGENT)


CURSOR = "api2.cursor.sh"
SENTINEL = "sentinel-not-a-secret"
REAL = "real-cursor-access-token"
REAL_TOKEN = jwt(datetime.now(UTC) + timedelta(hours=1)).replace("sig", REAL)


# ---------------------------------------------------------------- the CA


def verify_chain(ca: ProxyCA, ca_cert: x509.Certificate, host: str) -> None:
    """Raise `VerificationError` unless a leaf for `host` chains to the CA."""
    leaf_pem, _, _ = ca.sign_leaf(host, datetime.now(UTC))
    leaf = x509.load_pem_x509_certificate(leaf_pem)
    store = verification.Store([ca_cert])
    verifier = (
        verification.PolicyBuilder()
        .store(store)
        .build_server_verifier(x509.DNSName(host))
    )
    verifier.verify(leaf, [])


def test_ca_is_created_once_with_a_private_key(tmp_path: Path) -> None:
    ca = ProxyCA(tmp_path / "proxy-ca")
    assert ca.ensure() is True
    assert stat.S_IMODE((ca.dir / CA_KEY_FILE).stat().st_mode) == 0o600
    assert stat.S_IMODE(ca.dir.stat().st_mode) == 0o700
    assert b"PRIVATE KEY" not in ca.cert_pem
    pem = ca.cert_pem
    again = ProxyCA(tmp_path / "proxy-ca")
    assert again.ensure() is False  # same host set: the CA is kept
    assert again.cert_pem == pem
    assert (tmp_path / "proxy-ca" / CA_CERT_FILE).exists()


def test_name_constraints_permit_only_the_credential_hosts(tmp_path: Path) -> None:
    ca = ProxyCA(tmp_path / "proxy-ca")
    ca.ensure({"git.example.org"})
    assert ca.permitted_hosts() == STATIC_CREDENTIAL_HOSTS | {"git.example.org"}
    constraints = ca.certificate.extensions.get_extension_for_class(
        x509.NameConstraints
    )
    assert constraints.critical
    for host in ("api2.cursor.sh", "github.com", "git.example.org"):
        verify_chain(ca, ca.certificate, host)
    for host in ("evil.example", "example.com", "cursor.sh", "api.github.com.evil.io"):
        with pytest.raises(verification.VerificationError):
            verify_chain(ca, ca.certificate, host)
    assert ca.covers("api2.cursor.sh") and ca.covers("github.com")
    assert not ca.covers("evil.example") and not ca.covers("llm.example.test:8443")


def test_ca_is_reissued_when_the_host_set_changes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ca = ProxyCA(tmp_path / "proxy-ca")
    ca.ensure()
    first = ca.cert_pem
    assert not ca.covers("git.example.org")
    with caplog.at_level("WARNING"):
        assert ProxyCA(tmp_path / "proxy-ca").ensure({"git.example.org"}) is True
    reissue = [r for r in caplog.records if "reissued" in r.getMessage()]
    assert [r.args[0] for r in reissue] == [["git.example.org"]]
    fresh = ProxyCA(tmp_path / "proxy-ca")
    fresh.ensure({"git.example.org"})
    assert fresh.cert_pem != first and fresh.covers("git.example.org")
    assert stat.S_IMODE((fresh.dir / CA_KEY_FILE).stat().st_mode) == 0o600


def test_leaf_cache_and_renewal(tmp_path: Path) -> None:
    clock = [datetime.now(UTC)]
    ca = ProxyCA(tmp_path / "proxy-ca")
    ca.ensure()
    issuer = CryptographyLeafIssuer(ca, now=lambda: clock[0])
    first = issuer.server_context(CURSOR)
    assert issuer.server_context(CURSOR) is first
    assert issuer.server_context("github.com") is not first
    clock[0] += LEAF_VALID - timedelta(minutes=30)  # inside the renewal window
    renewed = issuer.server_context(CURSOR)
    assert renewed is not first
    for i in range(LEAF_CACHE_SIZE):  # least recently used goes first
        issuer.server_context(f"h{i}.example")
    assert issuer.server_context(CURSOR) is not renewed


def test_leaf_names_one_host_and_tolerates_client_clock_skew(tmp_path: Path) -> None:
    ca = ProxyCA(tmp_path / "proxy-ca")
    ca.ensure()
    now = datetime.now(UTC).replace(microsecond=0)
    leaf_pem, _, not_after = ca.sign_leaf(CURSOR, now)
    leaf = x509.load_pem_x509_certificate(leaf_pem)
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert san.value.get_values_for_type(x509.DNSName) == [CURSOR]
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert leaf.not_valid_before_utc == now - CLOCK_SKEW
    assert leaf.not_valid_after_utc == not_after == now + LEAF_VALID
    ca_cert = x509.load_pem_x509_certificate(ca.cert_pem)

    def verify(at: datetime, host: str = CURSOR) -> None:
        store = verification.Store([ca_cert])
        builder = verification.PolicyBuilder().store(store).time(at)
        builder.build_server_verifier(x509.DNSName(host)).verify(leaf, [])

    verify(now - CLOCK_SKEW + timedelta(seconds=1))  # a client clock running behind
    verify(not_after - timedelta(seconds=1))
    for at, host in [
        (now - CLOCK_SKEW - timedelta(seconds=1), CURSOR),
        (not_after + timedelta(seconds=1), CURSOR),
        (now, "api3.cursor.sh"),  # one name per leaf, no wildcard
    ]:
        with pytest.raises(verification.VerificationError):
            verify(at, host)


async def test_forge_hosts_come_from_active_forge_integrations(db: Database) -> None:
    async with db.write() as tx:
        for i, (state, host) in enumerate(
            [("active", "Git.Example.org"), ("revoked", "off.example.org")]
        ):
            await tx.conn.execute(
                "INSERT INTO integrations (id, project, kind, name, config, access,"
                " secret_ref, state, revoked_at, created_at, created_by, updated_at)"
                " VALUES (?, 'global', 'forge', ?, ?, 'read_write', ?, ?, ?, 't', 'x', 't')",
                (
                    f"i{i}",
                    f"f{i}",
                    f'{{"host": "{host}"}}',
                    "ref" if state == "active" else None,
                    state,
                    None if state == "active" else "t",
                ),
            )
    assert await forge_hosts(db) == {"git.example.org"}


# ---------------------------------------------------------------- the credential


def test_connect_credential_is_derived_and_domain_separated(tmp_path: Path) -> None:
    minter = TokenMinter(tmp_path / "proxy-ca")
    password = minter.connect_password("agent-1")
    assert TokenMinter(tmp_path / "proxy-ca").verify_connect("agent-1", password)
    assert minter.verify_connect("agent-2", password) is None
    assert (
        minter.verify_connect(
            "agent-1", password[:-1] + ("B" if password[-1] == "A" else "A")
        )
        is None
    )
    assert minter.verify_connect("agent-1", "") is None
    lease_mac = minter.mint("agent-1").rpartition(".")[2]
    assert minter.verify_connect("agent-1", lease_mac) is None  # not a lease token
    assert minter.verify(f"argus-lease-agent-1.{password}") is None
    with pytest.raises(ValueError, match="unexpected shape"):
        minter.connect_password("a:b")
    TokenMinter(tmp_path / "other").ensure_key()
    assert TokenMinter(tmp_path / "other").verify_connect("agent-1", password) is None


def test_basic_credentials_parse() -> None:
    good = base64.b64encode(b"u:p:q").decode()
    assert basic_credentials(f"Basic {good}") == ("u", "p:q")
    assert basic_credentials("Bearer x") is None
    assert basic_credentials("Basic !!!") is None
    assert basic_credentials(None) is None


# ---------------------------------------------------------------- harness


@dataclass
class Seen:
    """What a fake upstream received: raw head and body per request."""

    heads: list[str] = field(default_factory=list)
    bodies: list[bytes] = field(default_factory=list)

    @property
    def everything(self) -> str:
        return "".join(self.heads) + b"".join(self.bodies).decode("latin-1")


Responder = Callable[[str, asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def ok_responder(
    head: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    writer.write(
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: text/plain\r\n\r\nok"
    )
    await writer.drain()


async def read_upstream_body(head: str, reader: asyncio.StreamReader) -> bytes:
    lowered = head.lower()
    if "transfer-encoding: chunked" in lowered:
        out = b""
        while True:
            size = int((await reader.readuntil(b"\r\n")).strip().split(b";")[0], 16)
            data = await reader.readexactly(size + 2)
            if size == 0:
                return out
            out += data[:-2]
    for line in head.split("\r\n"):
        if line.lower().startswith("content-length:"):
            return await reader.readexactly(int(line.split(":")[1]))
    return b""


@dataclass
class Upstream:
    port: int
    seen: Seen
    ca: ProxyCA


@pytest.fixture
async def upstream(tmp_path: Path) -> AsyncIterator[Callable[..., Awaitable[Upstream]]]:
    """Fake TLS upstreams on loopback with their own CA (the test trust store)."""
    servers: list[asyncio.Server] = []
    ca = ProxyCA(tmp_path / "upstream-ca")
    ca.ensure({"pypi.example.net", "llm.example.test", "git.example.org"})
    issuer = CryptographyLeafIssuer(ca)

    async def start(
        host: str = CURSOR, responder: Responder = ok_responder
    ) -> Upstream:
        seen = Seen()

        async def on_conn(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                seen.heads.append(head)
                seen.bodies.append(await read_upstream_body(head, reader))
                await responder(head, reader, writer)
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(
            on_conn, "127.0.0.1", 0, ssl=issuer.server_context(host)
        )
        servers.append(server)
        return Upstream(server.sockets[0].getsockname()[1], seen, ca)

    yield start
    for server in servers:
        server.close()
        await server.wait_closed()


def upstream_opener(
    mapping: dict[str, Upstream], trust: ProxyCA
) -> Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]:
    ctx = ssl.create_default_context(cadata=trust.cert_pem.decode())

    async def open_upstream(
        host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_connection(
            "127.0.0.1", mapping[host].port, ssl=ctx, server_hostname=host
        )

    return open_upstream


class FakeResolver:
    """Hand-made grants, for providers whose leases do not resolve yet."""

    def __init__(self, *grants: LeaseGrant) -> None:
        self.grants = {g.lease_id: g for g in grants}

    async def active_lease_ids(self, agent_id: str) -> list[str]:
        return [g.lease_id for g in self.grants.values() if g.agent_id == agent_id]

    async def resolve(self, lease_id: str) -> LeaseGrant:
        if lease_id not in self.grants:
            raise ProxyAuthError(LEASE_INACTIVE)
        return self.grants[lease_id]


def forge_grant(provider: str, host: str, repo: str = "acme/widget") -> LeaseGrant:
    owner, name = repo.split("/")
    scope = ScopeSpec(
        "repository", provider, forge=ForgeTarget(provider, host, owner, name)
    )
    return LeaseGrant(
        AGENT,
        None,
        f"lease-{provider}",
        f"acct-{provider}",
        "repository",
        provider,
        scope,
        UpstreamCredential("bearer", "forge-secret", username="bot"),
    )


@dataclass
class Rig:
    server: ProxyServer
    handler: ConnectHandler
    stats: ProxyStats
    tokens: TokenMinter
    ca: ProxyCA
    observed: list[Observation]
    clients: list["Client"] = field(default_factory=list)

    def proxy_auth(self, agent: str = AGENT) -> str:
        raw = f"{agent}:{self.tokens.connect_password(agent)}".encode()
        return base64.b64encode(raw).decode()


class RecordingStats(ProxyStats):
    def __init__(self) -> None:
        super().__init__()
        self.observed: list[Observation] = []

    def observe(self, obs: Observation) -> None:
        self.observed.append(obs)
        super().observe(obs)


@pytest.fixture
async def make_rig(
    tmp_path: Path, db: Database
) -> AsyncIterator[Callable[..., Awaitable[Rig]]]:
    servers: list[ProxyServer] = []
    rigs: list[Rig] = []

    async def build(
        resolver: Any,
        opener: Any,
        tunnel: Any = None,
        hosts: set[str] | None = None,
    ) -> Rig:
        tokens = TokenMinter(tmp_path / "proxy-ca")
        ca = ProxyCA(tmp_path / "proxy-ca")
        ca.ensure(hosts or set())
        stats = RecordingStats()
        observed = stats.observed
        kwargs: dict[str, Any] = {"open_tunnel": tunnel} if tunnel else {}
        handler = ConnectHandler(
            tokens,
            resolver,
            ca,
            CryptographyLeafIssuer(ca),
            stats,
            open_upstream=opener,
            **kwargs,
        )
        server = ProxyServer("127.0.0.1", 0, connect=handler, stats=stats)
        await server.start()
        servers.append(server)
        rigs.append(rig := Rig(server, handler, stats, tokens, ca, observed))
        return rig

    yield build
    for rig in rigs:
        for client in rig.clients:
            await client.close()
    for server in servers:
        await server.stop()


@dataclass
class Client:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    connect_status: int = 0
    connect_head: str = ""

    async def request(self, data: bytes) -> tuple[int, dict[str, str], bytes]:
        self.writer.write(data)
        await self.writer.drain()
        return await self.read_response()

    async def read_response(self) -> tuple[int, dict[str, str], bytes]:
        head = (await self.reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        lines = head.split("\r\n")
        headers = {
            k.lower(): v.strip()
            for k, _, v in (line.partition(":") for line in lines[1:] if line)
        }
        body = b""
        if "content-length" in headers:
            body = await self.reader.readexactly(int(headers["content-length"]))
        elif headers.get("transfer-encoding") == "chunked":
            while True:
                size = int((await self.reader.readuntil(b"\r\n")).strip(), 16)
                data = await self.reader.readexactly(size + 2)
                if size == 0:
                    break
                body += data[:-2]
        return int(lines[0].split()[1]), headers, body

    async def close(self) -> None:
        self.writer.close()
        with contextlib.suppress(Exception):
            await self.writer.wait_closed()


async def connect(
    rig: Rig,
    host: str,
    *,
    trust: ProxyCA | None = None,
    auth: str | None = None,
    alpn: list[str] | None = None,
) -> Client:
    """CONNECT through the proxy; with `trust`, finish with a TLS handshake against
    that CA's certificate (the client side of Mode B)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", rig.server.bound_port)
    auth = rig.proxy_auth() if auth is None else auth
    writer.write(
        f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n"
        f"Proxy-Authorization: Basic {auth}\r\n\r\n".encode()
    )
    await writer.drain()
    client = Client(reader, writer)
    rig.clients.append(client)
    head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
    client.connect_head = head
    client.connect_status = int(head.split()[1])
    if client.connect_status == 200 and trust is not None:
        ctx = ssl.create_default_context(cadata=trust.cert_pem.decode())
        if alpn:
            ctx.set_alpn_protocols(alpn)
        await writer.start_tls(ctx, server_hostname=host)
    return client


def get(path: str, host: str = CURSOR, extra: str = "") -> bytes:
    return (
        f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
        f"Authorization: Bearer {SENTINEL}\r\n{extra}\r\n"
    ).encode()


@pytest.fixture
async def cursor_lease(db: Database) -> MemorySecretStore:
    store = MemorySecretStore()
    acct = await add_account(db, store, "cur", "cursor", {"accessToken": REAL_TOKEN})
    await add_lease(db, acct, "lease-cur")
    return store


def cursor_resolver(db: Database, store: MemorySecretStore) -> LeaseResolver:
    return LeaseResolver(db, store)


# ---------------------------------------------------------------- MITM and injection


async def test_credential_host_is_terminated_and_the_real_token_injected(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease),
        upstream_opener({CURSOR: up}, up.ca),
    )
    client = await connect(rig, CURSOR, trust=rig.ca, alpn=["h2", "http/1.1"])
    assert client.connect_status == 200
    ssl_obj = client.writer.get_extra_info("ssl_object")
    assert ssl_obj.selected_alpn_protocol() == "http/1.1"  # h2 is never offered
    status, _, body = await client.request(
        get("/aiserver.v1.Chat/Stream", extra="x-api-key: also-sentinel\r\n")
    )
    assert (status, body) == (200, b"ok")
    sent = up.seen.heads[0]
    assert f"Authorization: Bearer {REAL_TOKEN}" in sent
    assert SENTINEL not in up.seen.everything
    assert "also-sentinel" not in up.seen.everything
    assert "Proxy-Authorization" not in sent
    assert f"Host: {CURSOR}" in sent
    obs = rig.observed[-1]
    assert (obs.mode, obs.provider, obs.upstream_host, obs.status_code) == (
        "connect",
        "cursor",
        CURSOR,
        200,
    )
    assert obs.lease_id == "lease-cur"
    await client.close()


async def test_a_second_request_reuses_the_tunnel(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    for _ in range(2):
        status, _, _ = await client.request(get("/agent.v1.Run"))
        assert status == 200
    assert len(up.seen.heads) == 2
    await client.close()


async def test_concurrent_handshakes_share_one_cached_leaf(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    clients = await asyncio.gather(
        *(connect(rig, CURSOR, trust=rig.ca) for _ in range(8))
    )
    leaves = {
        c.writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        for c in clients
    }
    statuses = await asyncio.gather(*(c.request(get("/agent.v1.Run")) for c in clients))
    assert len(leaves) == 1
    assert [s[0] for s in statuses] == [200] * 8
    for c in clients:
        await c.close()


async def test_google_api_key_lease_uses_its_header(
    db: Database, upstream, make_rig
) -> None:
    store = MemorySecretStore()
    acct = await add_account(db, store, "g", "google", {"api_key": "AIza-real"})
    await add_lease(db, acct, "lease-g")
    host = "generativelanguage.googleapis.com"
    up = await upstream(host)
    rig = await make_rig(LeaseResolver(db, store), upstream_opener({host: up}, up.ca))
    client = await connect(rig, host, trust=rig.ca)
    status, _, _ = await client.request(
        get("/v1beta/models/x:generate", host, "x-goog-api-key: sentinel-key\r\n")
    )
    assert status == 200
    sent = up.seen.heads[0]
    assert "x-goog-api-key: AIza-real" in sent and "Authorization" not in sent
    assert "sentinel" not in up.seen.everything.lower()
    await client.close()


@pytest.mark.parametrize(
    ("provider", "host", "path", "want"),
    [
        ("github", "github.com", "/acme/widget.git/info/refs", "Authorization: Basic "),
        (
            "github",
            "api.github.com",
            "/repos/acme/widget/pulls",
            "Authorization: Bearer forge-secret",
        ),
        (
            "gitea",
            "git.example.org",
            "/Acme/Widget/git-upload-pack",
            "Authorization: Basic ",
        ),
        (
            "gitea",
            "git.example.org",
            "/api/v1/repos/acme/widget/pulls",
            "Authorization: token forge-secret",
        ),
    ],
)
async def test_forge_auth_style_per_endpoint(
    upstream, make_rig, provider: str, host: str, path: str, want: str
) -> None:
    up = await upstream(host)
    resolver = FakeResolver(
        forge_grant(provider, "github.com" if provider == "github" else host)
    )
    rig = await make_rig(
        resolver, upstream_opener({host: up}, up.ca), hosts={"git.example.org"}
    )
    client = await connect(rig, host, trust=rig.ca)
    status, _, _ = await client.request(get(path, host))
    assert status == 200
    assert want in up.seen.heads[0]
    if "Basic" in want:
        sent = up.seen.heads[0].split("Basic ")[1].split("\r\n")[0]
        assert base64.b64decode(sent) == b"bot:forge-secret"
    assert SENTINEL not in up.seen.everything
    await client.close()


# ---------------------------------------------------------------- opaque tunnels


async def test_other_hosts_are_tunnelled_byte_for_byte(
    db: Database, cursor_lease: MemorySecretStore, make_rig
) -> None:
    received = bytearray()

    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(4096):
            received.extend(data)
            writer.write(data)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def tunnel(host: str, _port: int):
        assert host == "pypi.example.net"
        return await asyncio.open_connection("127.0.0.1", port)

    async def no_upstream(host: str, _port: int):
        raise AssertionError("an opaque tunnel must not use the credential path")

    rig = await make_rig(cursor_resolver(db, cursor_lease), no_upstream, tunnel)
    client = await connect(rig, "pypi.example.net")
    assert client.connect_status == 200
    payload = bytes(range(256)) * 40 + SENTINEL.encode()
    client.writer.write(payload)
    await client.writer.drain()
    echoed = await client.reader.readexactly(len(payload))
    assert echoed == payload and bytes(received) == payload
    await client.close()
    server.close()
    await server.wait_closed()


async def test_tunnelled_tls_keeps_the_origin_certificate(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream("pypi.example.net")

    async def tunnel(host: str, _port: int):
        return await asyncio.open_connection("127.0.0.1", up.port)

    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({}, up.ca), tunnel
    )
    client = await connect(
        rig, "pypi.example.net", trust=up.ca
    )  # trusts only the origin CA
    der = client.writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    cert = x509.load_der_x509_certificate(der)
    cert.verify_directly_issued_by(up.ca.certificate)
    with pytest.raises(InvalidSignature):
        cert.verify_directly_issued_by(rig.ca.certificate)
    status, _, _ = await client.request(get("/", "pypi.example.net"))
    assert status == 200
    assert SENTINEL in up.seen.everything  # nothing was swapped: not a credential host
    await client.close()


async def test_credential_host_the_ca_does_not_cover_fails_closed_to_a_tunnel(
    db: Database, upstream, make_rig
) -> None:
    store = MemorySecretStore()
    acct = await add_account(
        db,
        store,
        "c",
        "custom",
        {"api_key": "ck-real"},
        config={"base_url": "https://llm.example.test/v1", "label": "x"},
    )
    await add_lease(db, acct, "lease-c")
    up = await upstream("llm.example.test")

    async def tunnel(host: str, _port: int):
        return await asyncio.open_connection("127.0.0.1", up.port)

    rig = await make_rig(LeaseResolver(db, store), upstream_opener({}, up.ca), tunnel)
    client = await connect(rig, "llm.example.test", trust=up.ca)
    status, _, _ = await client.request(get("/v1/x", "llm.example.test"))
    assert status == 200
    assert "ck-real" not in up.seen.everything and SENTINEL in up.seen.everything
    await client.close()


# ---------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        ("/auth/exchange_user_api_key", 403, "path_scope_denied"),
        ("/agent.v1.Run/../auth/exchange_user_api_key", 400, "path_rejected"),
        ("/agent.v1.Run/%2e%2e/auth/exchange_user_api_key", 400, "path_rejected"),
        ("/other", 403, "path_scope_denied"),
    ],
)
async def test_refused_paths_never_reach_upstream(
    db: Database,
    cursor_lease: MemorySecretStore,
    upstream,
    make_rig,
    path: str,
    status: int,
    code: str,
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    got, _, body = await client.request(get(path))
    assert got == status and code.encode() in body
    assert up.seen.heads == []
    assert REAL not in body.decode()
    assert rig.observed[-1].status_code == status
    assert not rig.observed[-1].from_upstream  # the proxy refused, not the upstream
    assert not rig.stats.upstream_rejections
    await client.close()


async def test_other_repository_is_refused_without_a_credential(
    upstream, make_rig
) -> None:
    up = await upstream("github.com")
    rig = await make_rig(
        FakeResolver(forge_grant("github", "github.com")),
        upstream_opener({"github.com": up}, up.ca),
    )
    client = await connect(rig, "github.com", trust=rig.ca)
    status, _, body = await client.request(
        get("/acme/other.git/info/refs", "github.com")
    )
    assert (status, b"repo_scope_denied" in body) == (403, True)
    assert up.seen.heads == []
    await client.close()


async def test_a_guarded_base_is_refused_and_other_branches_relayed(
    upstream, make_rig
) -> None:
    up = await upstream("github.com")
    grant = forge_grant("github", "github.com")
    assert grant.scope.forge is not None
    forge = replace(grant.scope.forge, guarded=frozenset({"main"}))
    grant = replace(grant, scope=replace(grant.scope, forge=forge))
    rig = await make_rig(
        FakeResolver(grant), upstream_opener({"github.com": up}, up.ca)
    )

    async def push(branch: str) -> tuple[int, bytes, bytes]:
        line = f"{'0' * 40} {'a' * 40} refs/heads/{branch}\0 report-status\n".encode()
        data = b"%04x%b0000PACK-bytes" % (len(line) + 4, line)
        client = await connect(rig, "github.com", trust=rig.ca)
        status, _, body = await client.request(
            f"POST /acme/widget.git/git-receive-pack HTTP/1.1\r\nHost: github.com\r\n"
            f"Content-Length: {len(data)}\r\n\r\n".encode()
            + data
        )
        await client.close()
        return status, body, data

    status, body, _ = await push("main")
    assert (status, b"merge_queue_only" in body) == (403, True)
    assert up.seen.heads == []
    status, _, sent = await push("feat/x")
    assert (status, up.seen.bodies) == (200, [sent])


async def test_revoked_lease_fails_closed_on_the_next_request(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    assert (await client.request(get("/agent.v1.Run")))[0] == 200
    await release_lease(db, "lease-cur")  # no event: the cache still holds the grant
    status, _, body = await client.request(get("/agent.v1.Run"))
    assert (status, b"proxy_lease_inactive" in body) == (401, True)
    assert len(up.seen.heads) == 1
    await client.close()
    again = await connect(rig, CURSOR)
    assert (
        again.connect_status == 407
        and "proxy_lease_inactive"
        in again.connect_head + ((await again.reader.read()).decode())
    )
    await again.close()


async def test_one_listener_serves_both_modes_without_crossing_them(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    resolver = cursor_resolver(db, cursor_lease)
    rig = await make_rig(resolver, upstream_opener({CURSOR: up}, up.ca))

    async def no_upstream(*_: Any) -> Any:
        raise AssertionError("Mode A must not reach an upstream for a cursor lease")

    rig.server.reverse = ReverseProxy(
        rig.tokens, resolver, connector=no_upstream
    ).handle
    port = rig.server.bound_port
    assert port

    async def mode_a() -> tuple[int, str]:
        token = f"x-api-key: {rig.tokens.mint('lease-cur')}"
        raw = await exchange(
            port, request_head("GET /proxy/anthropic/v1/m HTTP/1.1", token)
        )
        return status_of(raw), error_of(raw)

    client = await connect(rig, CURSOR, trust=rig.ca)
    assert (await client.request(get("/agent.v1.Run")))[0] == 200
    # The cursor lease's token on a Mode A route gets nothing, on the same port.
    assert await mode_a() == (401, LEASE_INACTIVE)
    await release_lease(db, "lease-cur")
    resolver.evict("lease-cur")  # what the release event does
    assert (await client.request(get("/agent.v1.Run")))[0] == 401
    assert len(up.seen.heads) == 1


async def test_connect_needs_the_derived_credential(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    bad = [
        base64.b64encode(b"agent-p:wrong").decode(),
        base64.b64encode(
            f"other:{rig.tokens.connect_password(AGENT)}".encode()
        ).decode(),
        "",
    ]
    for auth in bad:
        client = await connect(rig, CURSOR, auth=auth)
        assert client.connect_status == 407
        assert "Proxy-Authenticate" in client.connect_head
        await client.close()
    await insert_agent(db, "agent-q")  # a genuine credential but no active lease
    client = await connect(rig, CURSOR, auth=rig.proxy_auth("agent-q"))
    assert client.connect_status == 407
    await client.close()
    assert up.seen.heads == []


async def test_forwarding_failures_are_a_502_not_a_leak(
    db: Database,
    cursor_lease: MemorySecretStore,
    make_rig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def refused(host: str, port: int):
        raise ConnectionRefusedError

    caplog.set_level(logging.WARNING, logger="argus_api.proxy.server")
    rig = await make_rig(cursor_resolver(db, cursor_lease), refused)
    client = await connect(rig, CURSOR, trust=rig.ca)
    status, _, body = await client.request(get("/agent.v1.Run"))
    assert (status, b"upstream_unreachable" in body) == (502, True)
    await client.close()
    obs = rig.observed[-1]
    assert (
        obs.status_code,
        obs.from_upstream,
        obs.proxy_error_code,
        obs.exception_type,
    ) == (502, False, "upstream_unreachable", "ConnectionRefusedError")
    failure = next(
        r
        for r in caplog.records
        if r.getMessage() == "credential proxy upstream failure"
    )
    fields = failure.fields
    assert isinstance(fields, dict)
    assert fields["proxy_error_code"] == "upstream_unreachable"
    assert REAL not in caplog.text and SENTINEL not in caplog.text


async def test_upstream_error_before_response_is_logged(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    async def drop_request(head: str, reader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    up = await upstream(responder=drop_request)
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    status, _, body = await client.request(get("/agent.v1.Run"))
    assert status == 502 and b"upstream_error" in body
    await client.close()
    obs = rig.observed[-1]
    assert obs.proxy_error_code == "upstream_error" and not obs.from_upstream
    assert obs.exception_type in {
        "IncompleteReadError",
        "ConnectionError",
        "ConnectionResetError",
        "TimeoutError",
    }


async def test_plaintext_inside_credential_tunnel_records_495(
    db: Database,
    cursor_lease: MemorySecretStore,
    upstream,
    make_rig,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """495 is recorded when the client never completes TLS against the proxy leaf
    (same path for every credential host, including chatgpt.com)."""
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    caplog.set_level(logging.WARNING, logger="argus_api.proxy.server")
    connect_secret = rig.tokens.connect_password(AGENT)
    auth = rig.proxy_auth()
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", rig.server.bound_port or 0
    )
    writer.write(
        f"CONNECT {CURSOR}:443 HTTP/1.1\r\nHost: {CURSOR}:443\r\n"
        f"Proxy-Authorization: Basic {auth}\r\n\r\n".encode()
    )
    await writer.drain()
    connect_head = await reader.readuntil(b"\r\n\r\n")
    assert connect_head.startswith(b"HTTP/1.1 200")
    writer.write(b"GET / HTTP/1.1\r\nHost: evil\r\n\r\n")
    await writer.drain()
    writer.close()
    await writer.wait_closed()
    with contextlib.suppress(Exception):
        await reader.read()
    if rig.server._connections:
        await asyncio.gather(*rig.server._connections, return_exceptions=True)
    obs = next(o for o in rig.observed if o.status_code == 495)
    assert obs.upstream_host == CURSOR
    assert obs.lease_id == "lease-cur" and obs.provider == "cursor"
    assert obs.proxy_auth_present is True
    assert obs.peer_addr == "127.0.0.1" and obs.peer_port is not None
    assert obs.tls_error_type and not obs.from_upstream
    record = next(
        r
        for r in caplog.records
        if r.getMessage() == "credential proxy request"
        and r.fields.get("status_code") == 495
    )
    assert record.fields["lease_id"] == "lease-cur"
    assert record.fields["tls_error_type"] == obs.tls_error_type
    blob = caplog.text + str(record.fields)
    assert connect_secret not in blob and REAL not in blob and auth not in blob


async def test_tls_handshake_failure_records_tls_error_type(
    db: Database,
    cursor_lease: MemorySecretStore,
    upstream,
    make_rig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Server-side `start_tls` failure records 495 with a sanitized `tls_error_type`."""
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    caplog.set_level(logging.WARNING, logger="argus_api.proxy.server")
    original_start_tls = asyncio.StreamWriter.start_tls

    async def fail_server_tls(
        self: asyncio.StreamWriter,
        sslcontext: ssl.SSLContext,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        if sslcontext.verify_mode == ssl.CERT_NONE:
            exc = ssl.SSLError("handshake failed")
            exc.reason = "UNEXPECTED_MESSAGE"  # type: ignore[attr-defined]  # SSLError.reason is set at runtime by OpenSSL
            raise exc
        return await original_start_tls(self, sslcontext, *args, **kwargs)

    monkeypatch.setattr(asyncio.StreamWriter, "start_tls", fail_server_tls)
    with pytest.raises((ssl.SSLError, ConnectionResetError, OSError)):
        await connect(rig, CURSOR, trust=rig.ca)
    if rig.server._connections:
        await asyncio.gather(*rig.server._connections, return_exceptions=True)
    obs = next(o for o in rig.observed if o.status_code == 495)
    assert obs.tls_error_type == "SSLError:UNEXPECTED_MESSAGE"
    assert obs.lease_id == "lease-cur" and obs.proxy_auth_present is True
    record = next(
        r
        for r in caplog.records
        if r.getMessage() == "credential proxy request"
        and r.fields.get("status_code") == 495
    )
    assert record.fields["tls_error_type"] == "SSLError:UNEXPECTED_MESSAGE"


# ---------------------------------------------------------------- streaming


async def test_sse_and_chunked_responses_are_not_buffered(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    got_first = asyncio.Event()

    async def sse(head: str, reader, writer: asyncio.StreamWriter) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            b"d\r\ndata: first\n\n\r\n"
        )
        await writer.drain()
        await got_first.wait()  # the client must see chunk 1 before chunk 2 exists
        writer.write(b"e\r\ndata: second\n\n\r\n0\r\n\r\n")
        await writer.drain()

    up = await upstream(responder=sse)
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    client.writer.write(get("/agent.v1.Run"))
    await client.writer.drain()
    head = await client.reader.readuntil(b"\r\n\r\n")
    assert b"Transfer-Encoding: chunked" in head
    assert await client.reader.readuntil(b"\r\n") == b"d\r\n"
    assert await client.reader.readexactly(15) == b"data: first\n\n\r\n"
    got_first.set()
    rest = await client.reader.readuntil(b"0\r\n\r\n")
    assert b"data: second" in rest
    await client.close()


async def test_a_large_upload_streams_upstream_before_it_is_complete(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    started = asyncio.Event()
    total = 24 * 1024 * 1024
    piece = b"p" * (1024 * 1024)

    async def counting(head: str, reader, writer: asyncio.StreamWriter) -> None:
        await ok_responder(head, reader, writer)

    up = await upstream(responder=counting)
    # Observe upstream receipt as it happens, ahead of the helper's full read.
    seen_first = asyncio.Event()
    original = up.seen.heads

    class Watch(list):
        def append(self, item: str) -> None:
            super().append(item)
            seen_first.set()

    up.seen.heads = Watch(original)
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    head = (
        f"POST /agent.v1.Push HTTP/1.1\r\nHost: {CURSOR}\r\n"
        f"Authorization: Bearer {SENTINEL}\r\nContent-Length: {total}\r\n\r\n"
    )
    client.writer.write(head.encode() + piece)
    await client.writer.drain()
    await seen_first.wait()  # upstream has the head while 23 MiB are still unsent
    started.set()
    for _ in range(total // len(piece) - 1):
        client.writer.write(piece)
        await client.writer.drain()
    status, _, body = await client.read_response()
    assert (status, body) == (200, b"ok")
    assert len(up.seen.bodies[0]) == total
    assert started.is_set()
    await client.close()


async def test_chunked_request_body_is_relayed_whole(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    status, _, _ = await client.request(
        (
            f"POST /agent.v1.Run HTTP/1.1\r\nHost: {CURSOR}\r\n"
            f"Authorization: Bearer {SENTINEL}\r\nTransfer-Encoding: chunked\r\n\r\n"
            "5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
        ).encode()
    )
    assert status == 200 and up.seen.bodies == [b"hello world"]
    await client.close()


async def test_ambiguous_framing_is_refused(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    status, _, _ = await client.request(
        (
            f"POST /agent.v1.Run HTTP/1.1\r\nHost: {CURSOR}\r\n"
            "Content-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n"
        ).encode()
    )
    assert status == 400 and up.seen.heads == []
    await client.close()


@pytest.mark.parametrize(
    ("target", "want_status"),
    [
        ("127.0.0.1:443", 403),
        ("[::1]:443", 403),
        ("169.254.169.254:443", 403),
        ("localhost:443", 403),
        ("other.example:80", 403),
        ("other.example:0", 400),
    ],
)
async def test_connect_blocks_loopback_metadata_and_non_443_tunnels(
    db: Database,
    cursor_lease: MemorySecretStore,
    make_rig,
    target: str,
    want_status: int,
) -> None:
    called = False

    async def should_not_open(host: str, port: int):
        nonlocal called
        called = True
        raise AssertionError(f"tunnel opened to {host}:{port}")

    rig = await make_rig(
        cursor_resolver(db, cursor_lease),
        should_not_open,
        should_not_open,
    )
    assert rig.server.bound_port is not None
    reader, writer = await asyncio.open_connection("127.0.0.1", rig.server.bound_port)
    raw = f"{AGENT}:{rig.tokens.connect_password(AGENT)}".encode()
    auth = base64.b64encode(raw).decode()
    writer.write(
        f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        f"Proxy-Authorization: Basic {auth}\r\n\r\n".encode()
    )
    await writer.drain()
    head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
    writer.close()
    assert int(head.split(" ", 2)[1]) == want_status
    assert not called


async def test_connect_strips_cookie_and_api_key_and_rejects_negative_chunk(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    status, _, _ = await client.request(
        get(
            "/agent.v1.Run",
            extra="Cookie: session=stolen\r\napi-key: leaked\r\n",
        )
    )
    assert status == 200
    assert "Cookie:" not in up.seen.heads[0]
    assert "api-key:" not in up.seen.heads[0]
    await client.close()

    client2 = await connect(rig, CURSOR, trust=rig.ca)
    bad_status, _, _ = await client2.request(
        (
            f"POST /agent.v1.Run HTTP/1.1\r\nHost: {CURSOR}\r\n"
            f"Authorization: Bearer {SENTINEL}\r\nTransfer-Encoding: chunked\r\n\r\n"
            "-3\r\nabc\r\n0\r\n\r\n"
        ).encode()
    )
    assert bad_status == 502
    await client2.close()


async def test_connect_custom_lease_never_terminates_ca_covered_host(
    db: Database, upstream, make_rig
) -> None:
    store = MemorySecretStore()
    acct = await add_account(
        db,
        store,
        "cust-gem",
        "custom",
        {"api_key": "ck-custom-secret"},
        config={
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "label": "x",
        },
    )
    await add_lease(db, acct, "lease-cust")
    up = await upstream("generativelanguage.googleapis.com")

    async def tunnel(host: str, _port: int):
        return await asyncio.open_connection("127.0.0.1", up.port)

    rig = await make_rig(LeaseResolver(db, store), upstream_opener({}, up.ca), tunnel)
    # Must fall through to opaque tunnel (client trusts upstream CA, not proxy CA).
    client = await connect(rig, "generativelanguage.googleapis.com", trust=up.ca)
    status, _, _ = await client.request(
        get("/v1beta/models", "generativelanguage.googleapis.com")
    )
    assert status == 200
    assert "ck-custom-secret" not in up.seen.everything
    await client.close()


async def test_connect_bad_path_returns_400_bad_request_reason(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    client.writer.write(get("/agent.v1.Run/%20bad"))
    await client.writer.drain()
    head = (await client.reader.readuntil(b"\r\n\r\n")).decode("latin-1")
    assert head.startswith("HTTP/1.1 400 Bad Request\r\n")
    await client.close()


# ---------------------------------------------------------------- WebSocket upgrade

WS_UPGRADE = (
    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
    "Sec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==\r\nSec-WebSocket-Version: 13\r\n"
)


async def ws_echo(head: str, reader, writer: asyncio.StreamWriter) -> None:
    writer.write(
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
        b"Connection: Upgrade\r\nSec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n"
        b"hello"
    )
    await writer.drain()
    while data := await reader.read(1024):
        writer.write(data.upper())
        await writer.drain()


async def test_websocket_upgrade_is_forwarded_and_bytes_pass_both_ways(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream(responder=ws_echo)
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    client.writer.write(get("/agent.v1.Run", extra=WS_UPGRADE))
    await client.writer.drain()
    head = (await client.reader.readuntil(b"\r\n\r\n")).decode("latin-1").lower()
    assert head.startswith("http/1.1 101")
    assert "upgrade: websocket" in head and "sec-websocket-accept:" in head
    assert await client.reader.readexactly(5) == b"hello"  # upstream-first bytes
    client.writer.write(b"ping")
    await client.writer.drain()
    assert await client.reader.readexactly(4) == b"PING"  # client to upstream and back
    sent = up.seen.heads[0]
    assert "Upgrade: websocket" in sent and "Connection: Upgrade" in sent
    assert "Sec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==" in sent
    assert f"Authorization: Bearer {REAL_TOKEN}" in sent
    assert SENTINEL not in up.seen.everything
    await client.close()


@pytest.mark.parametrize("path", ["/other", "/auth/exchange_user_api_key"])
async def test_websocket_upgrade_out_of_scope_is_still_refused(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig, path: str
) -> None:
    up = await upstream(responder=ws_echo)
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    status, _, body = await client.request(get(path, extra=WS_UPGRADE))
    assert status == 403 and b"path_scope_denied" in body
    assert up.seen.heads == []
    await client.close()


async def test_non_upgrade_request_still_drops_upgrade_headers(
    db: Database, cursor_lease: MemorySecretStore, upstream, make_rig
) -> None:
    up = await upstream()
    rig = await make_rig(
        cursor_resolver(db, cursor_lease), upstream_opener({CURSOR: up}, up.ca)
    )
    client = await connect(rig, CURSOR, trust=rig.ca)
    # h2c upgrade is not a WebSocket: stripped as before, connection closes upstream
    status, _, body = await client.request(
        get("/agent.v1.Run", extra="Upgrade: h2c\r\nConnection: Upgrade\r\n")
    )
    assert (status, body) == (200, b"ok")
    sent = up.seen.heads[0].lower()
    assert "upgrade:" not in sent and "connection: close" in sent
    await client.close()
