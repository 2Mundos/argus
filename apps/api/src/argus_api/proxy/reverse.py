"""Mode A, the direct reverse proxy (credential-proxy spec 3.2).

A client with an explicit base URL (`ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`, an
OpenAI-compatible `base_url`, a Git `insteadOf`) sends its requests here with the
opaque lease token where the credential would go. The handler verifies the token,
resolves the active lease, checks host, path and repository scope with `scopes.py`,
and only then forwards over verified TLS with the real secret. The client never
chooses the upstream host: it is fixed by the route (or by the leased account), so a
refused request never carries a credential. No TLS is intercepted.

One request per connection (`Connection: close` both ways). Bodies and responses are
relayed in bounded pieces, never buffered whole, so SSE, chunked and large bodies
stream through.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import re
import ssl
import time
from collections.abc import Awaitable, Callable
from urllib.parse import quote, urlsplit

from argus_core.custom_accounts import PROVIDER as CUSTOM_PROVIDER
from pydantic import ValidationError

from argus_api.proxy.merge_guard import GuardRefused, guard
from argus_api.proxy.resolver import (
    LEASE_INACTIVE,
    LeaseGrant,
    LeaseResolver,
    ProxyAuthError,
)
from argus_api.proxy.scopes import (
    PATH_SCOPE_DENIED,
    Allow,
    Deny,
    PassThrough,
    decide,
    origin_of,
)
from argus_api.proxy.server import Observation, Request, respond
from argus_api.proxy.tokens import TokenMinter

CHUNK = 64 * 1024
CONNECT_TIMEOUT_S = 10.0
IDLE_TIMEOUT_S = 900.0  # between two reads: an SSE stream may be quiet a long time
MAX_HEAD_BYTES = 64 * 1024
MAX_CHUNK_LINE = 8 * 1024

ANTHROPIC_ROUTE = "/proxy/anthropic"
OPENAI_ROUTE = "/proxy/openai"
_LEASE_ROUTE = re.compile(r"/proxy/(custom|forge)/([A-Za-z0-9-]{1,64})(/.*)?")
_FIXED = {
    ANTHROPIC_ROUTE: ("anthropic", "api.anthropic.com"),
    OPENAI_ROUTE: ("openai", "api.openai.com"),
}

# Headers the proxy never forwards: hop-by-hop ones, and every way a client could
# present a credential of its own (the opaque token included).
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
_CLIENT_AUTH = frozenset(
    {"authorization", "x-api-key", "api-key", "x-goog-api-key", "cookie"}
)

NOT_FOUND = "proxy_route_not_found"
BAD_REQUEST = "bad_request"
UPSTREAM_UNAVAILABLE = "upstream_unavailable"

Connector = Callable[
    [str, str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
]


async def connect_upstream(
    scheme: str, host: str, port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open the upstream connection; https verifies the certificate and name."""
    tls = ssl.create_default_context() if scheme == "https" else None
    return await asyncio.wait_for(
        asyncio.open_connection(
            host, port, ssl=tls, server_hostname=host if tls else None, limit=CHUNK
        ),
        CONNECT_TIMEOUT_S,
    )


class _Refused(Exception):
    def __init__(self, status: int, reason: str, code: str) -> None:
        super().__init__(code)
        self.status, self.reason, self.code = status, reason, code


_HEX_SIZE = re.compile(rb"^[0-9a-fA-F]+$")

_REASONS = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    502: "Bad Gateway",
}


# Git (libcurl) sends the credentials in a remote URL only after a 401 names a
# scheme it supports; without one, a Gitea clone through `/proxy/forge/` fails.
_CHALLENGE = 'Basic realm="argus"'


def _refuse(status: int, code: str) -> _Refused:
    return _Refused(status, _REASONS[status], code)


def presented_token(request: Request) -> str | None:
    """The opaque token the client put where its credential goes: `x-api-key`, a
    Bearer, or either half of a Basic pair (Git clients)."""
    if key := request.header("x-api-key"):
        return key.strip()
    auth = request.header("authorization")
    if not auth:
        return None
    scheme, _, value = auth.partition(" ")
    value = value.strip()
    if scheme.lower() == "bearer":
        return value
    if scheme.lower() == "basic":
        try:
            user, _, password = base64.b64decode(value).decode().partition(":")
        except ValueError:
            return None
        return password or user
    return None


def _split_route(path: str) -> tuple[str, str | None, str]:
    """`(route, path_lease_id, rest)` of a raw path: `rest` is what follows the
    route, handed to `decide` unparsed."""
    for prefix in _FIXED:
        if path == prefix or path.startswith(prefix + "/"):
            return prefix, None, path[len(prefix) :]
    match = _LEASE_ROUTE.fullmatch(path)
    if match:
        return f"/proxy/{match[1]}", match[2], match[3] or "/"
    raise _refuse(404, NOT_FOUND)


def _route_ok(route: str, grant: LeaseGrant) -> bool:
    """Is the lease one the route may serve? A mismatch is an inactive lease for
    this route: the credential is not injected anywhere else."""
    if route == ANTHROPIC_ROUTE:
        return grant.provider == "anthropic"
    if route == OPENAI_ROUTE:
        return grant.provider == "openai"
    if route == "/proxy/custom":
        return grant.provider == CUSTOM_PROVIDER
    return grant.scope.forge is not None


def _upstream(route: str, grant: LeaseGrant) -> tuple[str, str]:
    """`(scheme, authority)` the route reaches for this lease, never from the request."""
    if route in (ANTHROPIC_ROUTE, OPENAI_ROUTE):
        return "https", _FIXED[route][1]
    if route == "/proxy/custom":
        assert grant.scope.base_url is not None
        return origin_of(grant.scope.base_url)
    assert grant.scope.forge is not None
    return "http", grant.scope.forge.host


def _auth_header(route: str, grant: LeaseGrant) -> tuple[str, str]:
    credential = grant.credential
    if route == "/proxy/forge":
        username = credential.username or "argus"
        raw = base64.b64encode(f"{username}:{credential.value}".encode()).decode()
        return "Authorization", f"Basic {raw}"
    if route == ANTHROPIC_ROUTE and credential.kind == "api_key":
        return "x-api-key", credential.value
    return "Authorization", f"Bearer {credential.value}"


def _split_authority(scheme: str, authority: str) -> tuple[str, int]:
    parts = urlsplit(f"//{authority}")
    return parts.hostname or authority, parts.port or (443 if scheme == "https" else 80)


def _request_framing(request: Request) -> tuple[int | None, bool]:
    """`(content_length, chunked)`; a request that could be framed two ways is refused."""
    lengths = {v.strip() for k, v in request.headers if k.lower() == "content-length"}
    encodings = [
        v.strip().lower()
        for k, v in request.headers
        if k.lower() == "transfer-encoding"
    ]
    if len(lengths) > 1 or (lengths and encodings):
        raise _refuse(400, BAD_REQUEST)
    if encodings:
        if encodings != ["chunked"]:
            raise _refuse(400, BAD_REQUEST)
        return None, True
    if not lengths:
        return None, False
    (value,) = lengths
    if not value.isdigit():
        raise _refuse(400, BAD_REQUEST)
    return int(value), False


async def _read(reader: asyncio.StreamReader, n: int) -> bytes:
    return await asyncio.wait_for(reader.read(n), IDLE_TIMEOUT_S)


async def _read_line(reader: asyncio.StreamReader) -> bytes:
    try:
        line = await asyncio.wait_for(reader.readuntil(b"\r\n"), IDLE_TIMEOUT_S)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        raise ConnectionError("bad chunk framing") from exc
    if len(line) > MAX_CHUNK_LINE:
        raise ConnectionError("chunk line too long")
    return line


async def _copy_exact(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, length: int
) -> None:
    while length:
        data = await _read(reader, min(CHUNK, length))
        if not data:
            raise ConnectionError("body ended early")
        writer.write(data)
        await writer.drain()
        length -= len(data)


async def _copy_chunked(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Relay chunked framing as it is, piece by piece, through the trailers."""
    while True:
        line = await _read_line(reader)
        raw_size = line.split(b";", 1)[0].strip()
        if not _HEX_SIZE.fullmatch(raw_size):
            raise ConnectionError("bad chunk size")
        size = int(raw_size, 16)
        writer.write(line)
        if size == 0:
            while (trailer := await _read_line(reader)) != b"\r\n":
                writer.write(trailer)
            writer.write(b"\r\n")
            await writer.drain()
            return
        await _copy_exact(reader, writer, size)
        crlf = await _read_line(reader)
        if crlf != b"\r\n":
            raise ConnectionError("missing chunk CRLF")
        writer.write(crlf)
        await writer.drain()


async def _copy_until_eof(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    while data := await _read(reader, CHUNK):
        writer.write(data)
        await writer.drain()


async def _read_head(reader: asyncio.StreamReader) -> list[str]:
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), IDLE_TIMEOUT_S)
    except (
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        TimeoutError,
    ) as exc:
        raise _refuse(502, UPSTREAM_UNAVAILABLE) from exc
    if len(raw) > MAX_HEAD_BYTES:
        raise _refuse(502, UPSTREAM_UNAVAILABLE)
    return raw[:-4].decode("latin-1").split("\r\n")


def _connection_nominated(
    headers: list[tuple[str, str]] | tuple[tuple[str, str], ...],
) -> set[str]:
    return {
        token.strip().lower()
        for k, v in headers
        if k.lower() == "connection"
        for token in v.split(",")
        if token.strip()
    }


def _response_headers(lines: list[str]) -> list[tuple[str, str]]:
    parsed: list[tuple[str, str]] = []
    for line in lines:
        name, sep, value = line.partition(":")
        if not sep or not name:
            raise _refuse(502, UPSTREAM_UNAVAILABLE)
        parsed.append((name, value.strip()))
    drop = _HOP_BY_HOP | _connection_nominated(parsed)
    return [(k, v) for k, v in parsed if k.lower() not in drop]


def _response_framing(headers: list[tuple[str, str]]) -> tuple[bool, int | None]:
    encodings = [
        v.strip().lower() for k, v in headers if k.lower() == "transfer-encoding"
    ]
    lengths = {v.strip() for k, v in headers if k.lower() == "content-length"}
    if encodings:
        if lengths or not any("chunked" in e for e in encodings):
            raise _refuse(502, UPSTREAM_UNAVAILABLE)
        return True, None
    if len(lengths) > 1:
        raise _refuse(502, UPSTREAM_UNAVAILABLE)
    if lengths:
        (raw,) = lengths
        if not raw.isascii() or not raw.isdigit():
            raise _refuse(502, UPSTREAM_UNAVAILABLE)
        return False, int(raw)
    return False, None


async def _relay_response(
    upstream: asyncio.StreamReader,
    client: asyncio.StreamWriter,
    method: str,
    seen: dict[str, str | int],
) -> int:
    """Forward the upstream response (interim ones too) and return its final status."""
    while True:
        lines = await _read_head(upstream)
        parts = lines[0].split(" ", 2)
        try:
            status = int(parts[1])
        except (IndexError, ValueError):
            raise _refuse(502, UPSTREAM_UNAVAILABLE) from None
        headers = _response_headers(lines[1:])
        if 100 <= status < 200 and status != 101:
            out = [lines[0]] + [f"{k}: {v}" for k, v in headers]
            client.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
            await client.drain()
            continue
        chunked, length = _response_framing(headers)
        out = [lines[0]] + [f"{k}: {v}" for k, v in headers]
        out.append("Connection: close")
        client.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
        await client.drain()
        # Only mark headers sent once the final status head has been written.
        seen["status"] = status
        seen["upstream"] = 1
        break
    if method == "HEAD" or status in (101, 204, 304):
        return status
    if chunked:
        await _copy_chunked(upstream, client)
    elif length is not None:
        await _copy_exact(upstream, client, length)
    else:
        await _copy_until_eof(upstream, client)
    return status


class ReverseProxy:
    """The reverse handler: register `handle` on the listener's `reverse` slot."""

    def __init__(
        self,
        tokens: TokenMinter,
        resolver: LeaseResolver,
        *,
        connector: Connector = connect_upstream,
    ) -> None:
        self._tokens = tokens
        self._resolver = resolver
        self._connector = connector

    async def handle(
        self,
        request: Request,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> Observation:
        started = time.monotonic()
        seen: dict[str, str | int] = {
            "lease": "-",
            "provider": "-",
            "host": "-",
            "status": 0,
            "upstream": 0,
        }
        proxy_error_code: str | None = None
        exception_type: str | None = None
        try:
            seen["status"] = await self._serve(request, reader, writer, seen)
            seen["upstream"] = 1
        except _Refused as refused:
            seen["status"] = refused.status
            await respond(
                writer,
                refused.status,
                refused.reason,
                refused.code,
                challenge=_CHALLENGE if refused.status == 401 else None,
            )
            if refused.status == 502:
                proxy_error_code = refused.code
                cause = refused.__cause__
                if cause is not None:
                    exception_type = type(cause).__name__
        except ProxyAuthError as exc:
            seen["status"] = exc.status
            await respond(
                writer, exc.status, "Unauthorized", exc.code, challenge=_CHALLENGE
            )
        except (ValueError, ValidationError) as exc:
            if seen["status"] == 0:
                seen["status"] = 502
                await respond(writer, 502, "Bad Gateway", UPSTREAM_UNAVAILABLE)
                proxy_error_code = UPSTREAM_UNAVAILABLE
                exception_type = type(exc).__name__
        except (OSError, TimeoutError, ConnectionError) as exc:
            # Upstream trouble before the response began is a 502; after that the
            # client just sees the stream end.
            if seen["status"] == 0:
                seen["status"] = 502
                await respond(writer, 502, "Bad Gateway", UPSTREAM_UNAVAILABLE)
                proxy_error_code = UPSTREAM_UNAVAILABLE
                exception_type = type(exc).__name__
        return Observation(
            str(seen["lease"]),
            str(seen["provider"]),
            "reverse",
            str(seen["host"]),
            int(seen["status"]),
            int((time.monotonic() - started) * 1000),
            from_upstream=bool(seen["upstream"]),
            proxy_error_code=proxy_error_code,
            exception_type=exception_type,
        )

    async def _serve(
        self,
        request: Request,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        seen: dict[str, str | int],
    ) -> int:
        raw_path, _, query = request.target.partition("?")
        route, path_lease, rest = _split_route(raw_path)
        token = presented_token(request)
        lease_id = self._tokens.verify(token) if token else None
        if lease_id is None or (path_lease is not None and path_lease != lease_id):
            raise ProxyAuthError(LEASE_INACTIVE)
        seen["lease"] = lease_id
        grant = await self._resolver.resolve(lease_id)
        seen["provider"] = grant.provider
        if not _route_ok(route, grant):
            raise ProxyAuthError(LEASE_INACTIVE)
        scheme, authority = _upstream(route, grant)
        seen["host"] = authority
        decision = decide(grant.scope, authority, request.method, rest)
        if isinstance(decision, Deny):
            raise _refuse(decision.status, decision.code)
        if isinstance(decision, PassThrough):
            raise _refuse(403, PATH_SCOPE_DENIED)
        assert isinstance(decision, Allow)
        length, chunked = _request_framing(request)
        push = None
        if decision.guarded:
            try:
                push = await guard(
                    decision.guarded,
                    decision.path,
                    request.headers,
                    reader,
                    chunked,
                    length,
                )
            except GuardRefused as exc:
                raise _refuse(exc.status, exc.code) from exc
        target = quote(decision.path, safe="/:@!$&'()*+,;=-._~")
        if query:
            target += "?" + query
        head = self._head(request, route, grant, authority, target, length, chunked)
        host, port = _split_authority(scheme, authority)
        upstream_reader, upstream_writer = await self._connector(scheme, host, port)
        try:
            upstream_writer.write(head)
            if (request.header("expect") or "").lower() == "100-continue":
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                await writer.drain()
            if push is not None:
                await push.relay(upstream_writer)
            elif chunked:
                await _copy_chunked(reader, upstream_writer)
            elif length:
                await _copy_exact(reader, upstream_writer, length)
            await upstream_writer.drain()
            status = await _relay_response(
                upstream_reader, writer, request.method, seen
            )
        finally:
            upstream_writer.close()
            with contextlib.suppress(Exception):
                await upstream_writer.wait_closed()
        return status

    @staticmethod
    def _head(
        request: Request,
        route: str,
        grant: LeaseGrant,
        authority: str,
        target: str,
        length: int | None,
        chunked: bool,
    ) -> bytes:
        drop = (
            _HOP_BY_HOP
            | _connection_nominated(request.headers)
            | _CLIENT_AUTH
            | {"host", "expect"}
        )
        lines = [f"{request.method} {target} HTTP/1.1", f"Host: {authority}"]
        lines += [f"{k}: {v}" for k, v in request.headers if k.lower() not in drop]
        name, value = _auth_header(route, grant)
        lines += [f"{name}: {value}", "Connection: close"]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
