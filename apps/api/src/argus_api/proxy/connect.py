"""Mode B: the scoped HTTPS CONNECT handler (credential-proxy spec 3.2).

`CONNECT host:port` carries `Proxy-Authorization: Basic <agent id>:<password>`
(`TokenMinter.connect_password`). A host that is no credential target of any of the
agent's active leases, or that the CA may not sign for, is tunnelled as opaque TCP
and nothing is injected. A credential host is terminated with a leaf from the CA;
each request inside the tunnel is re-checked against the agent's active leases and
their scope (`scopes.decide`), the sentinel credential is replaced by the real one
and the request is streamed upstream over verified TLS (HTTP/1.1 only). Bodies
and responses are relayed in bounded pieces, never buffered whole.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import ipaddress
import logging
import re
import socket
import ssl
import time
from collections.abc import Awaitable, Callable
from urllib.parse import quote, urlsplit

from argus_core.custom_accounts import PROVIDER as CUSTOM_PROVIDER

from argus_api.proxy.ca import LeafIssuer, ProxyCA
from argus_api.proxy.merge_guard import GuardRefused, guard
from argus_api.proxy.resolver import (
    LEASE_INACTIVE,
    LeaseGrant,
    LeaseResolver,
    ProxyAuthError,
)
from argus_api.proxy.scopes import (
    GITEA_API_PREFIX,
    GITHUB_API_HOST,
    PATH_SCOPE_DENIED,
    Allow,
    Deny,
    decide,
)
from argus_api.proxy.server import (
    MAX_HEAD_BYTES,
    MalformedRequest,
    Observation,
    ProxyStats,
    Request,
    read_request,
    respond,
)
from argus_api.proxy.tokens import TokenMinter

log = logging.getLogger(__name__)

PIECE = 64 * 1024
IDLE_TIMEOUT_S = 300.0
UPSTREAM_CONNECT_TIMEOUT_S = 30.0
MAX_CHUNK_LINE = 8 * 1024
PROXY_AUTH_REQUIRED = "proxy_auth_required"
TUNNEL_TARGET_DENIED = "tunnel_target_denied"
TLS_HANDSHAKE_FAILED = 495  # not an HTTP answer: the client did not trust the CA
_HEX_SIZE = re.compile(rb"^[0-9a-fA-F]+$")
_TLS_REASON = re.compile(r"^[A-Z][A-Z0-9_]*$")
_REASONS = {400: "Bad Request", 403: "Forbidden"}

Opener = Callable[
    [str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
]

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "upgrade",
    }
)
# Whatever the client sent for authentication is dropped, then the real one added.
_CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "api-key",
        "x-goog-api-key",
        "cookie",
        "proxy-authorization",
    }
)


class TunnelTargetDenied(Exception):
    """Refused opaque CONNECT target (loopback, private, metadata, or non-443)."""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
    )


def _host_is_blocked_literal(host: str) -> bool:
    lowered = host.rstrip(".").lower()
    if lowered in {"localhost", "ip6-localhost", "ip6-loopback"} or lowered.endswith(
        ".localhost"
    ):
        return True
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        return False
    return _is_blocked_ip(ip)


def _client_ssl() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


async def open_verified(
    host: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Upstream TLS with certificate and hostname verification, HTTP/1.1 only."""
    return await asyncio.open_connection(
        host, port, ssl=_client_ssl(), server_hostname=host, limit=MAX_HEAD_BYTES
    )


async def open_plain(
    host: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Resolve `host`, verify every address is public, and connect to the validated
    IP directly to prevent SSRF / loopback pivoting and DNS rebinding."""
    if _host_is_blocked_literal(host):
        raise TunnelTargetDenied("blocked tunnel host")
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError("no addresses for host")
    validated: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        addr = str(sockaddr[0])
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise TunnelTargetDenied("unparseable address") from exc
        if _is_blocked_ip(ip):
            raise TunnelTargetDenied("blocked tunnel address")
        validated.append(addr)
    return await asyncio.open_connection(validated[0], port)


def authority_of(host: str, port: int) -> str:
    host = f"[{host}]" if ":" in host else host
    return host if port == 443 else f"{host}:{port}"


def parse_connect_target(target: str) -> tuple[str, int] | None:
    parts = urlsplit(f"//{target}")
    try:
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname or port is None or not 1 <= port <= 65535 or "@" in target:
        return None
    return parts.hostname.rstrip(".").lower(), port


def _peer(writer: asyncio.StreamWriter) -> tuple[str | None, int | None]:
    peer = writer.get_extra_info("peername")
    if peer is None:
        return None, None
    addr, port = peer[0], peer[1]
    return str(addr), int(port)


def _tls_error_type(exc: BaseException) -> str:
    """Exception class name, or `Class:REASON` when `ssl.SSLError.reason` is safe."""
    name = type(exc).__name__
    if isinstance(exc, ssl.SSLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, str) and _TLS_REASON.fullmatch(reason):
            return f"{name}:{reason}"
    return name


def _observed_grant(grants: list[LeaseGrant], authority: str) -> tuple[str, str]:
    """Lease identity for structured logs after successful CONNECT auth."""
    for grant in grants:
        if grant.provider != CUSTOM_PROVIDER and authority in grant.hosts:
            return grant.lease_id, grant.provider
    if grants:
        return grants[0].lease_id, grants[0].provider
    return "-", "-"


def basic_credentials(header: str | None) -> tuple[str, str] | None:
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        user, sep, password = (
            base64.b64decode(value.strip(), validate=True).decode().partition(":")
        )
    except (binascii.Error, UnicodeDecodeError):
        return None
    return (user, password) if sep else None


def injection(grant: LeaseGrant, authority: str, path: str) -> tuple[str, str]:
    """`(header, value)` carrying the real credential for `path` on `authority`, in
    the form each upstream expects today."""
    cred, scope = grant.credential, grant.scope
    if scope.forge is not None:
        api = authority == GITHUB_API_HOST or path.startswith(GITEA_API_PREFIX + "/")
        if authority == scope.forge.host and not api:
            # Smart HTTP is Basic on both forges; GitHub takes any username.
            username = cred.username or "x-access-token"
            raw = f"{username}:{cred.value}".encode()
            return "Authorization", f"Basic {base64.b64encode(raw).decode()}"
        scheme = "Bearer" if scope.forge.provider == "github" else "token"
        return "Authorization", f"{scheme} {cred.value}"
    if cred.kind == "api_key":
        if grant.provider == "anthropic":
            return "x-api-key", cred.value
        if grant.provider == "google":
            return "x-goog-api-key", cred.value
    return "Authorization", f"Bearer {cred.value}"


class _BadMessage(Exception):
    """A message that cannot be framed safely: `400 bad_request`."""


def _framing(headers: tuple[tuple[str, str], ...]) -> tuple[bool, int | None]:
    """`(chunked, content_length)` of a message; refuses ambiguous framing."""
    lowered = [(k.lower(), v.strip()) for k, v in headers]
    codings = [v.lower() for k, v in lowered if k == "transfer-encoding"]
    lengths = {v for k, v in lowered if k == "content-length"}
    if codings:
        if lengths or codings != ["chunked"]:
            raise _BadMessage("ambiguous framing")
        return True, None
    if len(lengths) > 1:
        raise _BadMessage("conflicting content-length")
    if lengths:
        (value,) = lengths
        if not value.isascii() or not value.isdigit():
            raise _BadMessage("bad content-length")
        return False, int(value)
    return False, None


async def _copy(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, count: int
) -> None:
    while count:
        data = await asyncio.wait_for(reader.read(min(PIECE, count)), IDLE_TIMEOUT_S)
        if not data:
            raise ConnectionError("peer closed mid-body")
        writer.write(data)
        await writer.drain()
        count -= len(data)


async def _read_line(reader: asyncio.StreamReader) -> bytes:
    line = await asyncio.wait_for(reader.readuntil(b"\r\n"), IDLE_TIMEOUT_S)
    if len(line) > MAX_CHUNK_LINE:
        raise _BadMessage("chunk line too long")
    return line


async def _relay_chunked(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Forward chunked framing as it is, piece by piece, to the final chunk."""
    while True:
        line = await _read_line(reader)
        raw_size = line.split(b";", 1)[0].strip()
        if not _HEX_SIZE.fullmatch(raw_size):
            raise _BadMessage("bad chunk size")
        size = int(raw_size, 16)
        writer.write(line)
        if size == 0:
            while True:  # trailers, up to the blank line
                trailer = await _read_line(reader)
                writer.write(trailer)
                if trailer == b"\r\n":
                    await writer.drain()
                    return
        await _copy(reader, writer, size)
        crlf = await _read_line(reader)
        if crlf != b"\r\n":
            raise _BadMessage("missing chunk CRLF")
        writer.write(crlf)
        await writer.drain()


async def _relay_body(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    chunked: bool,
    length: int | None,
) -> None:
    if chunked:
        await _relay_chunked(reader, writer)
    elif length:
        await _copy(reader, writer, length)


async def _relay_to_eof(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    while data := await asyncio.wait_for(reader.read(PIECE), IDLE_TIMEOUT_S):
        writer.write(data)
        await writer.drain()


def _head(first: str, headers: list[tuple[str, str]]) -> bytes:
    lines = [first, *(f"{k}: {v}" for k, v in headers)]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def _is_websocket_upgrade(request: Request) -> bool:
    """A `GET` asking to switch to WebSocket: `Upgrade: websocket` named in
    `Connection`. Anything else keeps `Upgrade` stripped as a hop-by-hop header."""
    tokens = {
        t.strip().lower()
        for k, v in request.headers
        if k.lower() == "connection"
        for t in v.split(",")
    }
    upgrade = (request.header("Upgrade") or "").strip().lower()
    return request.method == "GET" and upgrade == "websocket" and "upgrade" in tokens


def _drop_hop_by_hop(
    headers: tuple[tuple[str, str], ...],
) -> list[tuple[str, str]]:
    named = {
        token.strip().lower()
        for k, v in headers
        if k.lower() == "connection"
        for token in v.split(",")
    }
    return [
        (k, v)
        for k, v in headers
        if k.lower() not in _HOP_BY_HOP and k.lower() not in named
    ]


async def _read_response_head(
    reader: asyncio.StreamReader,
) -> tuple[int, str, tuple[tuple[str, str], ...]]:
    raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), IDLE_TIMEOUT_S)
    lines = raw[:-4].decode("latin-1").split("\r\n")
    try:
        version, code, *reason = lines[0].split(" ", 2)
        status = int(code)
    except ValueError:
        raise _BadMessage("bad status line") from None
    if not version.startswith("HTTP/1."):
        raise _BadMessage("bad status line")
    headers = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not name:
            raise _BadMessage("bad header line")
        headers.append((name, value.strip()))
    return status, (reason[0] if reason else ""), tuple(headers)


class ConnectHandler:
    """The registered `connect` handler. `open_upstream` and `open_tunnel` are the
    network seams (verified TLS to the credential host; plain TCP to any other)."""

    def __init__(
        self,
        tokens: TokenMinter,
        resolver: LeaseResolver,
        ca: ProxyCA,
        issuer: LeafIssuer,
        stats: ProxyStats,
        *,
        open_upstream: Opener = open_verified,
        open_tunnel: Opener = open_plain,
    ) -> None:
        self._tokens = tokens
        self._resolver = resolver
        self._ca = ca
        self._issuer = issuer
        self._stats = stats
        self._open_upstream = open_upstream
        self._open_tunnel = open_tunnel

    async def __call__(
        self,
        request: Request,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> Observation | None:
        started = time.monotonic()
        peer_addr, peer_port = _peer(writer)
        proxy_auth_present = request.header("Proxy-Authorization") is not None
        log_lease_id, log_provider = "-", "-"

        def done(
            status: int,
            host: str = "-",
            *,
            from_upstream: bool = True,
            proxy_error_code: str | None = None,
            exception_type: str | None = None,
            tls_error_type: str | None = None,
        ) -> Observation:
            return Observation(
                log_lease_id,
                log_provider,
                "connect",
                host,
                status,
                int((time.monotonic() - started) * 1000),
                from_upstream=from_upstream,
                proxy_error_code=proxy_error_code,
                exception_type=exception_type,
                peer_addr=peer_addr,
                peer_port=peer_port,
                proxy_auth_present=proxy_auth_present,
                tls_error_type=tls_error_type,
            )

        target = parse_connect_target(request.target)
        if target is None:
            await respond(writer, 400, "Bad Request", "bad_request")
            return done(400)
        host, port = target
        authority = authority_of(host, port)
        creds = basic_credentials(request.header("Proxy-Authorization"))
        agent_id = self._tokens.verify_connect(*creds) if creds else None
        if agent_id is None:
            await self._refuse_407(writer, PROXY_AUTH_REQUIRED)
            return done(407, authority, from_upstream=False)
        try:
            grants = await self._grants(agent_id)
        except ProxyAuthError as exc:
            await self._refuse_407(writer, exc.code)
            return done(407, authority, from_upstream=False)
        log_lease_id, log_provider = _observed_grant(grants, authority)
        if self._is_credential_host(authority, grants):
            return await self._terminate(
                agent_id, host, port, authority, reader, writer, done
            )
        if port != 443 or _host_is_blocked_literal(host):
            await respond(writer, 403, "Forbidden", TUNNEL_TARGET_DENIED)
            return done(403, authority)
        return await self._tunnel(host, port, authority, reader, writer, done)

    @staticmethod
    async def _refuse_407(writer: asyncio.StreamWriter, code: str) -> None:
        body = f'{{"error":"{code}"}}'.encode()
        writer.write(
            b"HTTP/1.1 407 Proxy Authentication Required\r\n"
            b'Proxy-Authenticate: Basic realm="argus"\r\n'
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        with contextlib.suppress(ConnectionError):
            await writer.drain()

    async def _grants(self, agent_id: str) -> list[LeaseGrant]:
        """The agent's resolvable active leases. `ProxyAuthError` when it holds
        none (or none that resolve), naming why."""
        ids = await self._resolver.active_lease_ids(agent_id)
        if not ids:
            raise ProxyAuthError(LEASE_INACTIVE)
        grants: list[LeaseGrant] = []
        first_error: ProxyAuthError | None = None
        for lease_id in ids:
            try:
                grants.append(await self._resolver.resolve(lease_id))
            except ProxyAuthError as exc:
                first_error = first_error or exc
        if not grants and first_error is not None:
            raise first_error
        return grants

    def _is_credential_host(self, authority: str, grants: list[LeaseGrant]) -> bool:
        """A host is terminated only when a non-custom active lease targets it and
        the CA may sign for it; custom accounts are Mode A only (spec 3.3), and a
        host the CA does not cover fails closed to a plain tunnel."""
        return any(
            g.provider != CUSTOM_PROVIDER and authority in g.hosts for g in grants
        ) and self._ca.covers(authority)

    async def _tunnel(
        self,
        host: str,
        port: int,
        authority: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        done: Callable[..., Observation],
    ) -> Observation:
        """Opaque TCP: the bytes pass as they are, no certificate, no injection."""
        try:
            up_reader, up_writer = await asyncio.wait_for(
                self._open_tunnel(host, port), UPSTREAM_CONNECT_TIMEOUT_S
            )
        except TunnelTargetDenied:
            await respond(writer, 403, "Forbidden", TUNNEL_TARGET_DENIED)
            return done(403, authority)
        except (OSError, TimeoutError) as exc:
            await respond(writer, 502, "Bad Gateway", "upstream_unreachable")
            return done(
                502,
                authority,
                from_upstream=False,
                proxy_error_code="upstream_unreachable",
                exception_type=type(exc).__name__,
            )
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        try:
            await writer.drain()
            await asyncio.gather(
                _pipe(reader, up_writer),
                _pipe(up_reader, writer),
                return_exceptions=True,
            )
        finally:
            up_writer.close()
        return done(200, authority)

    async def _terminate(
        self,
        agent_id: str,
        host: str,
        port: int,
        authority: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        done: Callable[..., Observation],
    ) -> Observation | None:
        # Prepare the leaf TLS context BEFORE sending 200 Connection Established
        # so the client's TLS ClientHello cannot arrive into StreamReader while
        # `to_thread` yields.
        ctx = await asyncio.to_thread(self._issuer.server_context, host)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        try:
            await writer.start_tls(ctx)
        except (ssl.SSLError, OSError) as exc:
            return done(
                TLS_HANDSHAKE_FAILED,
                authority,
                from_upstream=False,
                tls_error_type=_tls_error_type(exc),
            )
        while True:
            try:
                request = await asyncio.wait_for(read_request(reader), IDLE_TIMEOUT_S)
            except (TimeoutError, ConnectionError):
                return None
            except MalformedRequest:
                if reader.at_eof():  # the ordinary end of a keep-alive connection
                    return None
                await respond(writer, 400, "Bad Request", "bad_request")
                return None
            if not await self._serve(
                agent_id, host, port, authority, request, reader, writer
            ):
                return None

    async def _serve(
        self,
        agent_id: str,
        host: str,
        port: int,
        authority: str,
        request: Request,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> bool:
        """One request inside the tunnel. True when the connection may be reused."""
        started = time.monotonic()
        grant: LeaseGrant | None = None

        def observe(
            status: int,
            *,
            from_upstream: bool = True,
            proxy_error_code: str | None = None,
            exception_type: str | None = None,
        ) -> None:
            self._stats.observe(
                Observation(
                    grant.lease_id if grant else "-",
                    grant.provider if grant else "-",
                    "connect",
                    authority,
                    status,
                    int((time.monotonic() - started) * 1000),
                    from_upstream=from_upstream,
                    proxy_error_code=proxy_error_code,
                    exception_type=exception_type,
                )
            )

        async def refuse(
            status: int,
            reason: str,
            code: str,
            exc: BaseException | None = None,
        ) -> bool:
            await respond(writer, status, reason, code)
            observe(
                status,
                from_upstream=False,
                proxy_error_code=code if status == 502 else None,
                exception_type=type(exc).__name__ if exc is not None else None,
            )
            return False

        if not request.target.startswith("/"):
            return await refuse(400, "Bad Request", "bad_request")
        path, _, query = request.target.partition("?")
        try:
            grants = await self._grants(agent_id)
        except ProxyAuthError as exc:
            return await refuse(401, "Unauthorized", exc.code)
        candidates = [
            g for g in grants if g.provider != CUSTOM_PROVIDER and authority in g.hosts
        ]
        if not candidates:
            # Every lease that reached this host is gone: fail closed.
            return await refuse(401, "Unauthorized", LEASE_INACTIVE)
        denial: Deny | None = None
        allow: Allow | None = None
        for candidate in candidates:
            decision = decide(candidate.scope, authority, request.method, path)
            if isinstance(decision, Allow):
                grant, allow = candidate, decision
                break
            if isinstance(decision, Deny) and denial is None:
                denial = decision
        if allow is None or grant is None:
            denial = denial or Deny(403, PATH_SCOPE_DENIED)
            return await refuse(
                denial.status, _REASONS.get(denial.status, "Forbidden"), denial.code
            )
        try:
            chunked, length = _framing(request.headers)
        except _BadMessage:
            return await refuse(400, "Bad Request", "bad_request")
        push = None
        if allow.guarded:
            try:
                push = await guard(
                    allow.guarded, allow.path, request.headers, reader, chunked, length
                )
            except GuardRefused as exc:
                return await refuse(exc.status, _REASONS[exc.status], exc.code)
        try:
            up_reader, up_writer = await asyncio.wait_for(
                self._open_upstream(host, port), UPSTREAM_CONNECT_TIMEOUT_S
            )
        except (OSError, TimeoutError) as exc:
            return await refuse(502, "Bad Gateway", "upstream_unreachable", exc)
        header, value = injection(grant, authority, allow.path)
        headers = [
            (k, v)
            for k, v in _drop_hop_by_hop(request.headers)
            if k.lower() not in _CREDENTIAL_HEADERS and k.lower() != "host"
        ]
        upgrade = _is_websocket_upgrade(request) and not chunked and not length
        headers = [
            ("Host", authority),
            *headers,
            (header, value),
            *(
                [("Connection", "Upgrade"), ("Upgrade", "websocket")]
                if upgrade
                else [("Connection", "close")]
            ),
        ]
        encoded_path = quote(allow.path, safe="/:@!$&'()*+,;=-._~")
        target = encoded_path + (f"?{query}" if query else "")
        keep_alive = False
        status = 502
        headers_sent = False
        observe_from_upstream = True
        observe_error_code: str | None = None
        observe_exception: str | None = None

        async def _send_body() -> None:
            try:
                if push is not None:
                    await push.relay(up_writer)
                else:
                    await _relay_body(reader, up_writer, chunked, length)
            except BaseException:
                # Unblock `_relay_response` if client body framing fails or disconnects.
                with contextlib.suppress(Exception):
                    up_writer.close()
                raise

        def _mark_sent() -> None:
            nonlocal headers_sent
            headers_sent = True

        try:
            up_writer.write(_head(f"{request.method} {target} HTTP/1.1", headers))
            await up_writer.drain()
            body = asyncio.create_task(_send_body())
            try:
                status, reusable = await self._relay_response(
                    request,
                    up_reader,
                    writer,
                    body,
                    _mark_sent,
                    reader=reader if upgrade else None,
                    up_writer=up_writer,
                )
            finally:
                if not body.done():
                    body.cancel()
                with contextlib.suppress(BaseException):
                    await body
            keep_alive = (
                reusable
                and body.done()
                and not body.cancelled()
                and body.exception() is None
                and (request.header("Connection") or "").lower() != "close"
            )
        except (
            OSError,
            TimeoutError,
            asyncio.IncompleteReadError,
            _BadMessage,
            asyncio.LimitOverrunError,
        ) as exc:
            if not headers_sent:
                await respond(writer, 502, "Bad Gateway", "upstream_error")
                status = 502
                observe_from_upstream = False
                observe_error_code = "upstream_error"
                observe_exception = type(exc).__name__
        finally:
            up_writer.close()
        observe(
            status,
            from_upstream=observe_from_upstream,
            proxy_error_code=observe_error_code,
            exception_type=observe_exception,
        )
        return keep_alive

    async def _relay_response(
        self,
        request: Request,
        up_reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        body: asyncio.Task[None],
        on_headers_sent: Callable[[], None],
        *,
        reader: asyncio.StreamReader | None = None,
        up_writer: asyncio.StreamWriter | None = None,
    ) -> tuple[int, bool]:
        """Stream the upstream response to the client. Returns `(status, reusable)`:
        whether the client connection stays framed for another request. When `reader`
        is set the request was a WebSocket upgrade: a `101` turns the connection into
        an opaque two-way relay until either side closes."""
        while True:
            status, reason, headers = await _read_response_head(up_reader)
            forwarded = _drop_hop_by_hop(headers)
            if 100 <= status < 200 and status != 101:
                writer.write(_head(f"HTTP/1.1 {status} {reason}", forwarded))
                await writer.drain()
                continue
            break
        if status == 101:
            if reader is None or up_writer is None:
                raise _BadMessage("unsolicited protocol switch")
            forwarded += [("Connection", "Upgrade"), ("Upgrade", "websocket")]
            writer.write(_head(f"HTTP/1.1 {status} {reason}", forwarded))
            await writer.drain()
            on_headers_sent()
            await _relay_both(reader, up_writer, up_reader, writer)
            return status, False
        chunked, length = _framing(headers)
        bodiless = request.method == "HEAD" or status in (204, 304) or status == 101
        to_eof = not bodiless and not chunked and length is None
        if to_eof:
            forwarded.append(("Connection", "close"))
        writer.write(_head(f"HTTP/1.1 {status} {reason}", forwarded))
        await writer.drain()
        on_headers_sent()
        if not bodiless:
            if to_eof:
                await _relay_to_eof(up_reader, writer)
            else:
                await _relay_body(up_reader, writer, chunked, length)
        await writer.drain()
        return status, not to_eof and status != 101


async def _relay_both(
    client: asyncio.StreamReader,
    up_writer: asyncio.StreamWriter,
    upstream: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Copy both ways after a protocol switch; the first side to end closes both."""
    pumps = [
        asyncio.ensure_future(_relay_to_eof(client, up_writer)),
        asyncio.ensure_future(_relay_to_eof(upstream, writer)),
    ]
    try:
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy until EOF, then half-close the far side."""
    try:
        while data := await asyncio.wait_for(reader.read(PIECE), IDLE_TIMEOUT_S):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, TimeoutError):
        writer.close()
