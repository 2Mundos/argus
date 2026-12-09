"""The MCP broker of task integrations (integrations spec 3.6, "MCP broker"): an
Argus-owned HTTP endpoint in the worker process, the only way a session reaches an MCP
integration. The session's MCP config names a grant URL on this listener; the broker
holds the upstream token in memory and adds it to each request it forwards, so the
session never sees it.

Each grant is minted after Argus delivered the credential for the attempt the worker
holds: a random secret in the URL path, bound to one task, attempt and integration,
forwarding only to the integration's own URL (or, for legacy HTTP+SSE, the same-origin
endpoint its server announced), dialled only at the addresses resolved when it was
granted, over TLS verified against the public roots, never following a redirect. Every
request asks Argus again (`authorize`) whether the attempt still holds the integration at
that version. Nothing the session sends (headers, query, other paths or hosts) widens a
grant.

Policy is enforced here, never by the upstream server or its tool annotations: only tool
discovery and calls pass (resources, prompts, completion and sampling do not); `tools/list`
answers are filtered to the allowlist, `tools/call` must name a listed, allowed tool, and
the first list pins every tool's name and schemas: a later list that differs blocks the
grant for the rest of its life. A refusal is a JSON-RPC error.

A revoked or expired grant cuts its in-flight requests and streams at once (a call cut
that way may still have run upstream). Failures name the integration and a fixed code
only, never a grant or a token.
"""

import asyncio
import codecs
import contextlib
import ipaddress
import json
import re
import secrets
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from argus_worker.integrations.route import (
    Interfaces,
    Lookup,
    _err_code,
    _key_of,
    docker_bridge_ipv4,
    internal_address,
    route_bind_address,
    system_interfaces,
    system_lookup,
)
from argus_worker.integrations.types import (
    AttemptRef,
    IntegrationFailureReason,
    McpOpenOk,
    McpOpenResult,
    McpRoute,
    McpServerEntry,
    McpTransportKind,
    Refused,
)

# How long a grant lives unless renewed: each heartbeat recheck that keeps the install
# renews it, so a worker that stops rechecking loses MCP access within this. Never past
# the credential's own expiry.
GRANT_TTL_MS = 15 * 60_000
# The longest one response stream (SSE) stays open; a revocation closes it sooner.
STREAM_MAX_MS = 60 * 60_000
MCP_PROBE_TIMEOUT_MS = 10_000
HEADERS_TIMEOUT_S = 5 * 60.0
REQUEST_HEAD_TIMEOUT_S = 30.0
MAX_HEAD = 64 * 1024
MAX_REQUEST = 1024 * 1024
MAX_MESSAGE = 8 * 1024 * 1024
# JSON-RPC error code of every policy refusal (the implementation-defined range).
POLICY_ERROR = -32003

MODERN = "2026-07-28"
LEGACY = "2025-03-26"

# Client-to-server methods that pass; everything else is refused.
METHODS = frozenset(
    {
        "initialize",
        "notifications/initialized",
        "ping",
        "server/discover",
        "tools/list",
        "tools/call",
        "notifications/cancelled",
        "notifications/progress",
    }
)
REQUEST_HEADERS = (
    "content-type",
    "accept",
    "mcp-protocol-version",
    "mcp-session-id",
    "last-event-id",
)
RESPONSE_HEADERS = ("content-type", "mcp-session-id")
GRANT_PATH = re.compile(r"/mcp/([A-Za-z0-9_-]{43})(?:/messages/([A-Za-z0-9_-]{22}))?")
PATH_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")
_VERIFY = re.compile(r"CERT|UNABLE_TO_(VERIFY|GET_ISSUER)")

Rpc = dict[str, Any]


def oauth_challenge(value: str | Sequence[str] | None) -> bool:
    """Whether a WWW-Authenticate value carries an RFC 9728 OAuth challenge: a Bearer
    challenge naming the protected-resource metadata URL. A bare Bearer challenge (or
    none) means the token itself was rejected.

    Mirrored by `oauth_challenge` in `apps/api/src/argus_api/integrations/checks.py`;
    keep their test cases in step."""
    if not value:
        return False
    text = value if isinstance(value, str) else ", ".join(value)
    # Split on commas outside quoted strings, where a backslash escapes the next
    # character (RFC 7230 quoted-string).
    parts: list[str] = []
    current = ""
    quoted = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
        elif quoted and ch == "\\":
            escaped = True
        elif ch == '"':
            quoted = not quoted
        elif ch == "," and not quoted:
            parts.append(current)
            current = ""
            continue
        current += ch
    parts.append(current)
    scheme: str | None = None
    params: set[str] = set()
    for raw in parts:
        part = raw.strip()
        if not part:
            continue
        space = part.find(" ")
        head = part if space < 0 else part[:space]
        if space >= 0 and "=" not in head:
            # A new challenge: `Scheme params...`; continuation params that follow carry
            # no scheme of their own.
            if scheme == "bearer" and "resource_metadata" in params:
                return True
            scheme = head.lower()
            params = set()
            rest = part[space + 1 :].strip()
            if not rest:
                continue
            eq = rest.find("=")
            if eq >= 0:
                params.add(rest[:eq].strip().lower())
        else:
            eq = part.find("=")
            if eq >= 0:
                params.add(part[:eq].strip().lower())
    return scheme == "bearer" and "resource_metadata" in params


# -- small helpers --------------------------------------------------------------------


class McpRefusal(Exception):
    def __init__(self, reason: IntegrationFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason: IntegrationFailureReason = reason
        self.message = message


class _Blocked(Exception):
    pass


def _id_key(ident: object) -> str:
    return json.dumps(ident)


def _canonical(v: object) -> str:
    """Canonical JSON (sorted keys): two lists with the same tools compare equal."""
    if isinstance(v, list):
        return "[" + ",".join(_canonical(x) for x in v) + "]"
    if isinstance(v, dict):
        return (
            "{"
            + ",".join(f"{json.dumps(k)}:{_canonical(v[k])}" for k in sorted(v))
            + "}"
        )
    return json.dumps(v)


def _fingerprint(tool: Rpc) -> str:
    """What pins a tool: what the model sees of it. Annotations are not trusted, nor
    pinned."""
    return _canonical(
        {
            k: tool.get(k)
            for k in (
                "name",
                "title",
                "description",
                "inputSchema",
                "outputSchema",
            )
        }
    )


def _dumps(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _rpc_error(ident: object, message: str) -> Rpc:
    return {
        "jsonrpc": "2.0",
        "id": ident,
        "error": {"code": POLICY_ERROR, "message": message},
    }


@dataclass(frozen=True)
class _Url:
    """A plain https URL: the integration's, or the endpoint its server announced."""

    host: str  # unbracketed
    port: int
    path_query: str
    fragment: str

    @property
    def host_header(self) -> str:
        bare = f"[{self.host}]" if ":" in self.host else self.host
        return bare if self.port == 443 else f"{bare}:{self.port}"

    @property
    def href(self) -> str:
        return f"https://{self.host_header}{self.path_query}"

    def same_origin(self, other: "_Url") -> bool:
        return (self.host, self.port) == (other.host, other.port)


def _parse_https(raw: str) -> _Url | None:
    """The URL, or None when it is not a plain https URL."""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        return None
    query = f"?{parts.query}" if parts.query else ""
    return _Url(
        parts.hostname, port or 443, f"{parts.path or '/'}{query}", parts.fragment
    )


def _resolve(ref: str, base: _Url) -> _Url | None:
    """`ref` (absolute or relative) against `base`, when it is an https URL."""
    try:
        return _parse_https(urljoin(base.href, ref))
    except ValueError:
        return None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


# -- server-sent events ---------------------------------------------------------------


@dataclass
class _SseEvent:
    data: str
    event: str | None = None
    id: str | None = None


class _SseParser:
    """Server-sent events, parsed incrementally (WHATWG rules: any line ending,
    comments)."""

    _LINE = re.compile(r"\r\n|\r|\n")

    def __init__(self, limit: int) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._limit = limit
        self._buf = ""
        self._data: list[str] = []
        self._event: str | None = None
        self._id: str | None = None
        self._size = 0

    def push(self, chunk: bytes) -> list[_SseEvent]:
        out: list[_SseEvent] = []
        self._buf += self._decoder.decode(chunk)
        while True:
            m = self._LINE.search(self._buf)
            # A trailing \r may be the first half of \r\n: wait for the next chunk.
            if m is None or (m.group() == "\r" and m.start() == len(self._buf) - 1):
                break
            line = self._buf[: m.start()]
            self._buf = self._buf[m.end() :]
            self._line(line, out)
        if len(self._buf) + self._size > self._limit:
            raise ValueError("event too large")
        return out

    def _line(self, line: str, out: list[_SseEvent]) -> None:
        if line == "":
            data, event, ident = self._data, self._event, self._id
            self._data, self._event, self._id, self._size = [], None, None, 0
            if data:
                out.append(_SseEvent("\n".join(data), event, ident))
            return
        if line.startswith(":"):
            return
        name, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        self._size += len(value)
        if name == "data":
            self._data.append(value)
        elif name == "event":
            self._event = value
        elif name == "id" and "\0" not in value:
            self._id = value


def _sse_event(event: str | None, ident: str | None, data: str) -> bytes:
    head = f"event: {event}\n" if event else ""
    head += f"id: {ident}\n" if ident is not None else ""
    return (head + "".join(f"data: {ln}\n" for ln in data.split("\n")) + "\n").encode()


# -- HTTP/1.1 on asyncio streams ------------------------------------------------------

_STATUS = {
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    502: "Bad Gateway",
}


def _parse_head(head: bytes) -> tuple[str, dict[str, str]] | None:
    """The start line and the headers (lower-cased names, repeated ones joined with
    ", "); None for a malformed head."""
    if b"\0" in head:
        return None
    lines = head.split(b"\r\n")
    if any(b"\n" in ln or b"\r" in ln for ln in lines):
        return None
    headers: dict[str, str] = {}
    for raw in lines[1:]:
        name, sep, value = raw.decode("latin-1").partition(":")
        if not sep or not name or name != name.strip():
            return None
        key = name.lower()
        value = value.strip()
        headers[key] = f"{headers[key]}, {value}" if key in headers else value
    return lines[0].decode("latin-1"), headers


async def _read_chunks(
    reader: asyncio.StreamReader, headers: Mapping[str, str], *, has_body: bool
) -> AsyncIterator[bytes]:
    """The body of a message: Content-Length, chunked, or until the peer closes."""
    if not has_body:
        return
    if "chunked" in headers.get("transfer-encoding", "").lower():
        while True:
            size_line = (await reader.readline()).split(b";")[0].strip()
            try:
                size = int(size_line, 16)
            except ValueError:
                raise ValueError("bad chunk") from None
            if size == 0:
                while (await reader.readline()).strip():  # trailers
                    pass
                return
            yield await reader.readexactly(size)
            await reader.readexactly(2)
        return
    if "content-length" in headers:
        try:
            left = int(headers["content-length"])
        except ValueError:
            raise ValueError("bad length") from None
        while left > 0:
            chunk = await reader.read(min(left, 65536))
            if not chunk:
                raise ValueError("body cut short")
            left -= len(chunk)
            yield chunk
        return
    while chunk := await reader.read(65536):
        yield chunk


async def _read_all(chunks: AsyncIterator[bytes], limit: int) -> bytes | None:
    """The whole body, or None when it is longer than `limit`."""
    parts: list[bytes] = []
    size = 0
    async for chunk in chunks:
        size += len(chunk)
        if size > limit:
            return None
        parts.append(chunk)
    return b"".join(parts)


class _Response:
    """The session-facing side of one request: head, body or stream, then close."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.status = 200
        self.headers: dict[str, str] = {}
        self.headers_sent = False
        self.finished = False
        self.dead = False
        self._on_close: list[Callable[[], None]] = []

    def set_header(self, name: str, value: str) -> None:
        self.headers[name.lower()] = value

    def remove_header(self, name: str) -> None:
        self.headers.pop(name.lower(), None)

    def on_close(self, callback: Callable[[], None]) -> None:
        self._on_close.append(callback)

    def _head(self, length: int | None) -> bytes:
        headers = dict(self.headers)
        headers["connection"] = "close"
        if length is not None:
            headers["content-length"] = str(length)
        text = f"HTTP/1.1 {self.status} {_STATUS.get(self.status, 'Status')}\r\n"
        text += "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        return text.encode("latin-1")

    def flush_headers(self) -> None:
        if not self.headers_sent and not self.dead:
            self.headers_sent = True
            self.writer.write(self._head(None))

    def write(self, data: bytes) -> None:
        if self.dead or self.finished:
            return
        self.flush_headers()
        self.writer.write(data)

    def end(self, body: bytes = b"") -> None:
        if self.dead or self.finished:
            return
        if not self.headers_sent:
            self.headers_sent = True
            self.writer.write(self._head(len(body)))
        self.writer.write(body)
        self.finished = True
        self.writer.close()

    def destroy(self) -> None:
        if self.dead:
            return
        self.dead = True
        transport = self.writer.transport
        if transport is not None:
            transport.abort()

    async def drain(self) -> None:
        if not self.dead:
            with contextlib.suppress(OSError, ConnectionError):
                await self.writer.drain()

    def closed(self) -> None:
        """The connection is over (or the peer left): run the close callbacks once."""
        callbacks, self._on_close = self._on_close, []
        for callback in callbacks:
            callback()


@dataclass
class _Request:
    method: str
    target: str
    headers: dict[str, str]
    reader: asyncio.StreamReader


class _UpResponse:
    def __init__(
        self, status: int, headers: dict[str, str], reader: asyncio.StreamReader
    ) -> None:
        self.status = status
        self.headers = headers
        self.reader = reader

    @property
    def type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    def chunks(self, method: str = "GET") -> AsyncIterator[bytes]:
        has_body = (
            method != "HEAD" and self.status >= 200 and self.status not in (204, 304)
        )
        return _read_chunks(self.reader, self.headers, has_body=has_body)


class _UpConn:
    """One upstream request on its own connection, to a pinned address, with the grant's
    token; never redirected. `abort` may be called at any time."""

    def __init__(self) -> None:
        self.writer: asyncio.StreamWriter | None = None
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True
        if self.writer is not None and self.writer.transport is not None:
            self.writer.transport.abort()

    async def request(
        self,
        ctx: ssl.SSLContext,
        grant: "_Target",
        target: _Url,
        method: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> _UpResponse:
        reader: asyncio.StreamReader | None = None
        error: Exception | None = None
        for address in grant.addresses:
            if self.aborted:
                raise ConnectionAbortedError("aborted")
            try:
                reader, self.writer = await asyncio.open_connection(
                    address,
                    grant.url.port,
                    ssl=ctx,
                    server_hostname=grant.url.host,
                    limit=MAX_HEAD,
                )
                break
            except (OSError, ssl.SSLError) as err:
                error = err
        if reader is None or self.writer is None:
            raise error or OSError("no address")
        if self.aborted:
            self.abort()
            raise ConnectionAbortedError("aborted")
        out = {
            **headers,
            "host": grant.url.host_header,
            "authorization": f"Bearer {grant.token}",
            "user-agent": "argus-mcp-broker",
            "connection": "close",
        }
        if body is not None:
            out["content-length"] = str(len(body))
        head = f"{method} {target.path_query} HTTP/1.1\r\n"
        head += "".join(f"{k}: {v}\r\n" for k, v in out.items()) + "\r\n"
        self.writer.write(head.encode("latin-1") + (body or b""))
        await self.writer.drain()
        while True:
            raw = await reader.readuntil(b"\r\n\r\n")
            parsed = _parse_head(raw[:-4])
            if parsed is None:
                raise ValueError("malformed response")
            status = int(parsed[0].split(" ")[1])
            if status == 100:
                continue
            return _UpResponse(status, parsed[1], reader)


@dataclass
class _Target:
    """What an upstream request needs of a grant."""

    url: _Url
    addresses: list[str]
    token: str = field(repr=False)


@dataclass
class _Endpoint:
    url: _Url
    stream: _Response


@dataclass(eq=False)
class _Grant:
    key: str
    secret: str
    task_id: str
    attempt: int
    route: McpRoute
    transport: McpTransportKind
    target: _Target
    # The credential's own expiry (ms), or infinity.
    credential_expiry: float
    expires_at: float = 0.0
    timer: asyncio.TimerHandle | None = None
    # Allowed tool names; None: every tool the server lists (`tool_policy` all).
    allowed: set[str] | None = None
    # The first list's tools, by name, as canonical JSON; and each page's names.
    tools: dict[str, str] = field(default_factory=dict)
    pages: dict[str, str] = field(default_factory=dict)
    blocked: str | None = None
    # Requests whose answer is a tools/list page: JSON id -> cursor.
    lists: dict[str, str] = field(default_factory=dict)
    # Server pings the session may answer.
    pings: set[str] = field(default_factory=set)
    # Legacy HTTP+SSE: our endpoint key -> the server's endpoint and its stream.
    endpoints: dict[str, _Endpoint] = field(default_factory=dict)
    live: set[Callable[[], None]] = field(default_factory=set)


def _now_ms() -> float:
    return time.time() * 1000


def _ca_context(ca: str | Sequence[str] | None) -> ssl.SSLContext:
    """Verified against the bundled public roots unless a test gives its own; never the
    process's extra CAs (`SSL_CERT_FILE` may hold the proxy's own)."""
    if ca is None:
        try:
            import certifi

            ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            ctx = ssl.create_default_context()
    else:
        ctx = ssl.create_default_context(
            cadata=ca if isinstance(ca, str) else "\n".join(ca)
        )
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


class McpBroker:
    """The broker over one listener. `open` replaces the task's grants and probes each
    server; `revoke`, `renew` and `close` as `McpTransport`."""

    def __init__(
        self,
        *,
        bind_host: Callable[[], Awaitable[str | None]],
        port: int = 0,
        public_host: str | Callable[[], str] | None = None,
        lookup: Lookup = system_lookup,
        ca: str | Sequence[str] | None = None,
        dialable: Callable[[str], bool] | None = None,
        grant_ttl_ms: float = GRANT_TTL_MS,
        stream_max_ms: float = STREAM_MAX_MS,
        probe_timeout_ms: float = MCP_PROBE_TIMEOUT_MS,
        on_blocked: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        self._bind_host = bind_host
        self._port = port
        self._public_host = public_host
        self._lookup = lookup
        self._ctx = _ca_context(ca)
        self._dialable = dialable or (lambda ip: not internal_address(ip))
        self._grant_ttl_ms = grant_ttl_ms
        self._stream_max_s = stream_max_ms / 1000
        self._probe_timeout_ms = probe_timeout_ms
        self._on_blocked = on_blocked
        self._grants: dict[str, _Grant] = {}
        self._conns: set[asyncio.Task[None]] = set()
        self._server: asyncio.Server | None = None
        self._listening: asyncio.Task[int] | None = None

    # -- grants ---------------------------------------------------------------------

    def _advertised_host(self) -> str:
        host = self._public_host
        if host is None:
            return "host.docker.internal"
        if isinstance(host, str):
            return host or "host.docker.internal"
        return str(host())

    def _drop(self, grant: _Grant) -> None:
        if self._grants.get(grant.key) is grant:
            del self._grants[grant.key]
        if grant.timer is not None:
            grant.timer.cancel()
        for cut in list(grant.live):
            cut()
        grant.live.clear()
        grant.endpoints.clear()

    def _extend(self, grant: _Grant) -> None:
        """Live for another TTL from now, never past the credential's expiry."""
        if grant.timer is not None:
            grant.timer.cancel()
        grant.expires_at = min(_now_ms() + self._grant_ttl_ms, grant.credential_expiry)
        delay = max(0.0, grant.expires_at - _now_ms()) / 1000
        grant.timer = asyncio.get_running_loop().call_later(delay, self._drop, grant)

    def revoke(self, task_id: str, attempt: int | None = None) -> None:
        for g in list(self._grants.values()):
            if g.task_id == task_id and (attempt is None or g.attempt == attempt):
                self._drop(g)

    def renew(self, task_id: str, attempt: int) -> None:
        for g in list(self._grants.values()):
            if g.task_id == task_id and g.attempt == attempt:
                self._extend(g)

    def _block(self, grant: _Grant, why: str) -> None:
        if grant.blocked:
            return
        grant.blocked = why
        for cut in list(grant.live):
            cut()
        if self._on_blocked:
            self._on_blocked(
                {"taskId": grant.task_id, "name": grant.route.name, "why": why}
            )

    # -- policy ---------------------------------------------------------------------

    @staticmethod
    def _outbound(grant: _Grant, msgs: list[Any]) -> str | None:
        """Client-to-server policy: None when every message may pass, else why not."""
        if not msgs:
            return "an empty batch"
        for m in msgs:
            if not isinstance(m, dict) or m.get("jsonrpc") != "2.0":
                return "not a JSON-RPC 2.0 message"
            method = m.get("method")
            if not isinstance(method, str):
                # A response: only to a server ping (sampling, elicitation and roots
                # never pass).
                key = _id_key(m.get("id"))
                if key not in grant.pings:
                    return "responses to server requests are not relayed"
                grant.pings.discard(key)
                continue
            if method not in METHODS:
                return f"method {method} is not allowed"
            if method == "tools/call":
                params = m.get("params")
                name = params.get("name") if isinstance(params, dict) else None
                if not isinstance(name, str):
                    return "tools/call names no tool"
                if grant.allowed is not None and name not in grant.allowed:
                    return f"tool {name} is not in this integration's allowlist"
                if name not in grant.tools:
                    return f"tool {name} was not listed; call tools/list first"
        for m in msgs:
            if m.get("method") == "tools/list" and "id" in m:
                params = m.get("params")
                cursor = params.get("cursor") if isinstance(params, dict) else None
                grant.lists[_id_key(m["id"])] = (
                    cursor if isinstance(cursor, str) else ""
                )
        return None

    def _inbound(self, grant: _Grant, msg: object) -> object:
        """Server-to-client: filter tool lists, pin them, drop server requests. None:
        drop it."""
        if isinstance(msg, list):
            kept = [m for m in (self._inbound(grant, x) for x in msg) if m is not None]
            return kept or None
        if not isinstance(msg, dict):
            return None
        if isinstance(msg.get("method"), str):
            if "id" not in msg:
                return msg  # a notification
            if msg["method"] != "ping":
                return None  # sampling, elicitation, roots: not relayed
            grant.pings.add(_id_key(msg["id"]))
            return msg
        result = msg.get("result")
        if not isinstance(result, dict):
            return msg
        key = _id_key(msg.get("id"))
        cursor = grant.lists.pop(key, None)
        out: Rpc = result
        caps = result.get("capabilities")
        if isinstance(caps, dict):
            # Initialize or discover: advertise tools only, so the client asks for
            # nothing else.
            out = {
                **out,
                "capabilities": {"tools": caps["tools"]}
                if isinstance(caps.get("tools"), dict)
                else {},
            }
        listed = result.get("tools")
        if isinstance(listed, list):
            tools = [
                t
                for t in listed
                if isinstance(t, dict)
                and isinstance(t.get("name"), str)
                and (grant.allowed is None or t["name"] in grant.allowed)
            ]
            for t in tools:
                was = grant.tools.get(t["name"])
                if was is not None and was != _fingerprint(t):
                    raise _Blocked(
                        f"tool {t['name']} changed after it was first listed"
                    )
            page = cursor or ""
            names = _canonical(sorted(t["name"] for t in tools))
            had = grant.pages.get(page)
            if had is not None and had != names:
                raise _Blocked("the tool list changed after it was first listed")
            grant.pages[page] = names
            for t in tools:
                grant.tools[t["name"]] = _fingerprint(t)
            out = {**out, "tools": tools}
        return msg if out is result else {**msg, "result": out}

    # -- the listener ---------------------------------------------------------------

    async def _on_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._conns.add(task)
        res = _Response(writer)
        try:
            await self._serve(reader, res)
        except Exception:
            res.destroy()
        finally:
            res.closed()
            if task is not None:
                self._conns.discard(task)
            if not res.dead:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def _read_request(
        self, reader: asyncio.StreamReader, res: _Response
    ) -> tuple[_Request, bytes | None] | None:
        """The request head and, for a POST, its body; None once an answer was sent."""
        try:
            raw = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), REQUEST_HEAD_TIMEOUT_S
            )
        except (
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            OSError,
        ):
            res.destroy()
            return None
        parsed = _parse_head(raw[:-4])
        start = parsed[0].split(" ") if parsed else []
        if parsed is None or len(start) != 3 or not start[2].startswith("HTTP/1."):
            res.status = 400
            res.end()
            return None
        req = _Request(start[0], start[1], parsed[1], reader)
        if req.method != "POST":
            return req, None
        headers = req.headers
        if "content-length" in headers:
            try:
                declared = int(headers["content-length"])
            except ValueError:
                declared = -1
            if declared < 0:
                res.status = 400
                res.end()
                return None
            if declared > MAX_REQUEST:
                res.status = 413
                res.end()
                return None
        try:
            body = await asyncio.wait_for(
                _read_all(
                    _read_chunks(reader, headers, has_body=True)
                    if "content-length" in headers or "transfer-encoding" in headers
                    else _empty(),
                    MAX_REQUEST,
                ),
                REQUEST_HEAD_TIMEOUT_S,
            )
        except (TimeoutError, ValueError, asyncio.IncompleteReadError, OSError):
            res.destroy()
            return None
        if body is None:
            res.status = 413
            res.end()
            return None
        return req, body

    async def _watch(self, reader: asyncio.StreamReader, res: _Response) -> None:
        """The peer leaving closes the request, as a socket close does."""
        with contextlib.suppress(Exception):
            while await reader.read(65536):
                pass
        res.closed()

    async def _serve(self, reader: asyncio.StreamReader, res: _Response) -> None:
        got = await self._read_request(reader, res)
        if got is None:
            return
        req, raw = got
        watcher = asyncio.ensure_future(self._watch(reader, res))
        try:
            await self._handle(req, raw, res)
        finally:
            watcher.cancel()

    async def _handle(self, req: _Request, raw: bytes | None, res: _Response) -> None:
        res.set_header("cache-control", "no-store")

        def plain(status: int) -> None:
            res.status = status
            res.end()

        m = GRANT_PATH.fullmatch(req.target)
        grant = self._grants.get(_key_of(m[1])) if m else None
        # An unknown grant is 404, never 401: the session must not start an OAuth flow.
        if m is None or grant is None:
            return plain(404)
        if grant.expires_at <= _now_ms():
            self._drop(grant)
            return plain(404)
        method = req.method
        target = grant.target.url
        legacy_stream: _Response | None = None
        if m[2]:
            ep = grant.endpoints.get(m[2]) if grant.transport == "sse" else None
            if ep is None:
                return plain(404)
            if method != "POST":
                return plain(405)
            target = ep.url
            legacy_stream = ep.stream
        elif (
            method != "GET"
            if grant.transport == "sse"
            else method not in ("GET", "POST", "DELETE")
        ):
            return plain(405)

        def reply(status: int, msgs: list[Rpc]) -> None:
            # Legacy HTTP+SSE answers on the event stream, not on the POST.
            if legacy_stream is not None:
                for r in msgs:
                    legacy_stream.write(_sse_event("message", None, json.dumps(r)))
                return plain(202)
            res.status = status
            res.set_header("content-type", "application/json")
            res.end(_dumps(msgs[0] if len(msgs) == 1 else msgs))

        def refuse(msgs: list[Any], why: str) -> None:
            ids = [
                x
                for x in msgs
                if isinstance(x, dict)
                and isinstance(x.get("method"), str)
                and "id" in x
            ]
            if not ids:
                return plain(403)
            return reply(
                200,
                [_rpc_error(x["id"], f"denied by Argus policy: {why}") for x in ids],
            )

        body: bytes | None = None
        msgs: list[Any] = []
        single: Rpc | None = None
        if method == "POST":
            try:
                parsed = json.loads((raw or b"").decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                return reply(
                    400,
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "parse error"},
                        }
                    ],
                )
            msgs = parsed if isinstance(parsed, list) else [parsed]
            single = parsed if isinstance(parsed, dict) else None
            body = _dumps(parsed)
        if grant.blocked:
            return refuse(msgs, grant.blocked)
        allowed = False
        try:
            allowed = bool(await grant.route.authorize())
        except Exception:
            allowed = False
        if self._grants.get(grant.key) is not grant:
            return plain(404)
        if not allowed:
            return refuse(
                msgs, "Argus no longer delivers this integration to the attempt"
            )
        if method == "POST":
            why = self._outbound(grant, msgs)
            if why:
                return refuse(msgs, why)

        headers = {h: req.headers[h] for h in REQUEST_HEADERS if h in req.headers}
        # The modern transport's routing header must say what the body says.
        if (
            "mcp-method" in req.headers
            and single is not None
            and isinstance(single.get("method"), str)
        ):
            headers["mcp-method"] = single["method"]

        up = _UpConn()
        done = False

        def cut() -> None:
            nonlocal done
            if done:
                return
            done = True
            grant.live.discard(cut)
            up.abort()
            res.destroy()

        grant.live.add(cut)
        res.on_close(cut)
        single_id = single.get("id") if single else None
        try:
            upstream = await asyncio.wait_for(
                up.request(self._ctx, grant.target, target, method, headers, body),
                HEADERS_TIMEOUT_S,
            )
        except TimeoutError:
            return cut()
        except Exception:
            if not res.headers_sent and not done:
                return reply(
                    502,
                    [
                        _rpc_error(
                            single_id, "the MCP server is unreachable through Argus"
                        )
                    ],
                )
            return cut()
        try:
            await self._relay(grant, upstream, method, res, cut, single_id, reply)
        except Exception:
            cut()
        finally:
            up.abort()

    # -- relaying an answer ---------------------------------------------------------

    async def _relay(
        self,
        grant: _Grant,
        up: _UpResponse,
        method: str,
        res: _Response,
        cut: Callable[[], None],
        single_id: object,
        reply: Callable[[int, list[Rpc]], None],
    ) -> None:
        status = up.status
        if 300 <= status < 400 or status in (401, 403):
            return reply(
                502,
                [
                    _rpc_error(
                        single_id,
                        f"the MCP server refused the integration's credential (HTTP {status}); tell the operator"
                        if status in (401, 403)
                        else "the MCP server redirected; Argus does not follow redirects",
                    )
                ],
            )
        for h in RESPONSE_HEADERS:
            if h in up.headers:
                res.set_header(h, up.headers[h])
        kind = up.type
        if kind == "application/json":
            raw = await _read_all(up.chunks(method), MAX_MESSAGE)
            if raw is None:
                return cut()
            try:
                out = self._inbound(grant, json.loads(raw.decode("utf-8", "replace")))
            except _Blocked as err:
                # Answer this request, then end every other one the grant has open.
                grant.live.discard(cut)
                reply(200, [_rpc_error(single_id, f"denied by Argus policy: {err}")])
                return self._block(grant, str(err))
            except (ValueError, RecursionError):
                return cut()
            if out is None:
                res.status = 202
                return res.end()
            res.status = status
            return res.end(_dumps(out))
        if kind != "text/event-stream":
            res.remove_header("content-type")
            res.status = status
            return res.end()
        res.status = status
        res.flush_headers()
        timer = asyncio.get_running_loop().call_later(self._stream_max_s, cut)
        keys: list[str] = []
        try:
            await self._stream(grant, up, method, res, cut, keys)
        finally:
            timer.cancel()
            for k in keys:
                grant.endpoints.pop(k, None)

    async def _stream(
        self,
        grant: _Grant,
        up: _UpResponse,
        method: str,
        res: _Response,
        cut: Callable[[], None],
        keys: list[str],
    ) -> None:
        parser = _SseParser(MAX_MESSAGE)
        stop = False

        def on_event(e: _SseEvent) -> None:
            nonlocal stop
            if e.event == "endpoint":
                # Legacy HTTP+SSE: the server names where to POST. Same origin only, and
                # the session is told a grant path instead, so it never learns or picks
                # the target.
                to = _resolve(e.data, grant.target.url)
                if (
                    grant.transport != "sse"
                    or to is None
                    or not to.same_origin(grant.target.url)
                    or to.fragment
                ):
                    if grant.transport == "sse":
                        self._block(
                            grant, "the server announced an endpoint on another origin"
                        )
                    stop = True
                    return cut()
                # The grant's own secret, never the request path's text.
                key = secrets.token_urlsafe(16)
                if not PATH_SEGMENT.fullmatch(grant.secret):
                    stop = True
                    return cut()
                grant.endpoints[key] = _Endpoint(to, res)
                keys.append(key)
                res.write(
                    _sse_event("endpoint", None, f"/mcp/{grant.secret}/messages/{key}")
                )
                return
            try:
                parsed = json.loads(e.data)
                out = self._inbound(grant, parsed)
            except _Blocked as err:
                ident = parsed.get("id") if isinstance(parsed, dict) else None
                res.write(
                    _sse_event(
                        "message",
                        None,
                        json.dumps(_rpc_error(ident, f"denied by Argus policy: {err}")),
                    )
                )
                # Deliver the refusal on this stream, then end it and every other.
                grant.live.discard(cut)
                self._block(grant, str(err))
                stop = True
                res.end()
                return
            except (ValueError, RecursionError):
                stop = True
                return cut()
            if out is not None:
                res.write(_sse_event(e.event, e.id, json.dumps(out)))

        try:
            async for chunk in up.chunks(method):
                for event in parser.push(chunk):
                    if stop:
                        break
                    on_event(event)
                if stop or res.dead:
                    return
                await res.drain()
        except (ValueError, OSError, asyncio.IncompleteReadError):
            return cut()
        res.end()

    # -- opening --------------------------------------------------------------------

    async def _start(self) -> int:
        host = await self._bind_host()
        if not host:
            raise McpRefusal(
                "env_integration_route_unavailable",
                "this worker has no docker bridge address for the MCP broker",
            )
        port = self._port
        if port < 0 or port > 65535:
            raise McpRefusal(
                "env_integration_route_unavailable",
                "ARGUS_INTEGRATION_MCP_PORT is not a port number",
            )
        server = await asyncio.start_server(
            self._on_connect, host, port, limit=MAX_HEAD
        )
        self._server = server
        return int(server.sockets[0].getsockname()[1])

    async def _listen(self) -> int:
        if self._listening is None:
            self._listening = asyncio.ensure_future(self._start())
        try:
            return await asyncio.shield(self._listening)
        except McpRefusal:
            self._listening = None
            raise
        except Exception as err:
            self._listening = None
            raise McpRefusal(
                "env_integration_route_unavailable",
                f"the MCP broker cannot listen ({_err_code(err)})",
            ) from None

    async def _detect(self, g: _Target, name: str) -> McpTransportKind:
        """Which transport the server speaks, proving the route, TLS and the credential
        end to end before the session is told about it: Streamable HTTP (discover, then
        initialize), else legacy HTTP+SSE (a GET whose first event is a same-origin
        `endpoint`)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._probe_timeout_ms / 1000

        def remaining() -> float:
            return max(0.0, deadline - loop.time())

        async def ask(
            method: str, headers: Mapping[str, str], body: Rpc | None = None
        ) -> _UpResponse:
            conn = _UpConn()
            try:
                return await asyncio.wait_for(
                    conn.request(
                        self._ctx,
                        g,
                        g.url,
                        method,
                        headers,
                        _dumps(body) if body is not None else None,
                    ),
                    remaining(),
                )
            except BaseException:
                conn.abort()
                raise

        def close(res: _UpResponse) -> None:
            res.reader  # noqa: B018 - the connection is closed with its transport
            _close(res)

        def refuse(status: int, res: _UpResponse | None = None) -> McpRefusal:
            oauth = (
                status in (401, 403)
                and res is not None
                and oauth_challenge(res.headers.get("www-authenticate"))
            )
            if oauth:
                text = f"{name}: the MCP server requires OAuth sign-in, which Argus does not support"
            elif status in (401, 403):
                text = f"{name}: the MCP server refused the credential (HTTP {status})"
            elif 300 <= status < 400:
                text = f"{name}: the MCP server redirected (HTTP {status}); redirects are not followed"
            else:
                text = f"{name}: the MCP server answered HTTP {status}"
            return McpRefusal("env_integration_unavailable", text)

        json_headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        }
        try:
            discover = await ask(
                "POST",
                {
                    **json_headers,
                    "mcp-protocol-version": MODERN,
                    "mcp-method": "server/discover",
                },
                {
                    "jsonrpc": "2.0",
                    "id": "argus-probe",
                    "method": "server/discover",
                    "params": {},
                },
            )
            close(discover)
            if 200 <= discover.status < 300:
                return "http"
            if discover.status not in (400, 404, 405):
                raise refuse(discover.status, discover)
            init = await ask(
                "POST",
                json_headers,
                {
                    "jsonrpc": "2.0",
                    "id": "argus-probe",
                    "method": "initialize",
                    "params": {
                        "protocolVersion": LEGACY,
                        "capabilities": {},
                        "clientInfo": {"name": "argus-mcp-broker", "version": "1"},
                    },
                },
            )
            close(init)
            session = init.headers.get("mcp-session-id")
            if 200 <= init.status < 300:
                # End the probe's session; a server that refuses is still Streamable
                # HTTP.
                if session is not None:
                    with contextlib.suppress(Exception):
                        close(await ask("DELETE", {"mcp-session-id": session}))
                return "http"
            if init.status not in (400, 404, 405):
                raise refuse(init.status, init)
            stream = await ask("GET", {"accept": "text/event-stream"})
            if not 200 <= stream.status < 300:
                close(stream)
                raise refuse(stream.status, stream)
            if stream.type != "text/event-stream":
                close(stream)
                raise McpRefusal(
                    "env_integration_unavailable",
                    f"{name}: the server speaks neither Streamable HTTP nor HTTP+SSE",
                )
            first = await _first_event(stream, remaining())
            close(stream)
            announced = _resolve(first.data, g.url) if first else None
            if (
                first is None
                or first.event != "endpoint"
                or announced is None
                or not announced.same_origin(g.url)
            ):
                raise McpRefusal(
                    "env_integration_unavailable",
                    f"{name}: the HTTP+SSE server announced no same-origin endpoint",
                )
            return "sse"
        except McpRefusal:
            raise
        except TimeoutError:
            raise McpRefusal(
                "env_integration_route_unavailable",
                f"{name}: the MCP server did not answer within "
                f"{int(self._probe_timeout_ms)} ms",
            ) from None
        except Exception as err:
            code = _err_code(err)
            raise McpRefusal(
                "env_integration_gateway_intercepts"
                if code.startswith("ERR_TLS") or _VERIFY.search(code)
                else "env_integration_route_unavailable",
                f"{name}: the MCP server is unreachable ({code})",
            ) from None

    async def _grant_one(
        self,
        who: AttemptRef,
        route: McpRoute,
        port: int,
        was: _Grant | None,
    ) -> McpServerEntry:
        url = _parse_https(route.url)
        if url is None:
            raise McpRefusal(
                "env_integration_invalid", f"{route.name}: the url is not https"
            )
        try:
            addresses = (
                [url.host] if _is_ip(url.host) else list(await self._lookup(url.host))
            )
        except Exception as err:
            raise McpRefusal(
                "env_integration_route_unavailable",
                f"{route.name}: the server does not resolve ({_err_code(err)})",
            ) from None
        if not addresses or not all(self._dialable(a) for a in addresses):
            raise McpRefusal(
                "env_integration_route_unavailable",
                f"{route.name}: the server resolves to a loopback or link-local "
                "address",
            )
        target = _Target(url, addresses, route.token)
        transport = await self._detect(target, route.name)
        if route.transports is not None and transport not in route.transports:
            what = "legacy HTTP+SSE" if transport == "sse" else transport
            raise McpRefusal(
                "env_integration_unsupported",
                f"{route.name}: this harness cannot use a {what} MCP server",
            )
        # A running session keeps the URL and transport it started with (a rotation or
        # an edit re-grants under the same secret); a server that changed transport
        # fails closed.
        if was is not None and was.transport != transport:
            raise McpRefusal(
                "env_integration_unavailable",
                f"{route.name}: the MCP server changed transport during the attempt",
            )
        secret = was.secret if was else secrets.token_urlsafe(32)
        expires = _expiry_ms(route.expires_at)
        grant = _Grant(
            key=_key_of(secret),
            secret=secret,
            task_id=who.task_id,
            attempt=who.attempt,
            route=route,
            transport=transport,
            target=target,
            credential_expiry=expires,
            allowed=None if route.tool_policy == "all" else set(route.tools or []),
        )
        self._extend(grant)
        self._grants[grant.key] = grant
        return McpServerEntry(
            transport, f"http://{self._advertised_host()}:{port}/mcp/{secret}"
        )

    async def open(self, who: AttemptRef, routes: Sequence[McpRoute]) -> McpOpenResult:
        mine: dict[str, _Grant] = {}
        for g in list(self._grants.values()):
            if g.task_id != who.task_id:
                continue
            # Another attempt's grants end now; this attempt's are replaced in place.
            if g.attempt == who.attempt:
                mine[g.route.integration_id] = g
            self._drop(g)
        try:
            port = await self._listen()
            servers: dict[str, McpServerEntry] = {}
            for route in routes:
                if route.tool_policy != "all" and not route.tools:
                    raise McpRefusal(
                        "env_integration_unavailable",
                        f"{route.name}: a read-only MCP integration needs a tool "
                        "allowlist",
                    )
                servers[route.integration_id] = await self._grant_one(
                    who, route, port, mine.get(route.integration_id)
                )
            return McpOpenOk(servers)
        except Exception as err:
            self.revoke(who.task_id)
            e = (
                err
                if isinstance(err, McpRefusal)
                else McpRefusal(
                    "env_integration_route_unavailable",
                    f"MCP broker error ({_err_code(err)})",
                )
            )
            return Refused(e.reason, e.message)

    async def close(self) -> None:
        """Stop listening and cut every grant."""
        for g in list(self._grants.values()):
            self._drop(g)
        server, self._server, self._listening = self._server, None, None
        conns = list(self._conns)
        if server:
            server.close()
        for task in conns:
            task.cancel()
        if conns:
            await asyncio.gather(*conns, return_exceptions=True)
        if server:
            await server.wait_closed()


def _expiry_ms(text: str | None) -> float:
    if not text:
        return float("inf")
    from argus_worker.relays._common import parse_instant_ms

    at = parse_instant_ms(text)
    return float("inf") if at is None else at


async def _empty() -> AsyncIterator[bytes]:
    return
    yield b""  # pragma: no cover


def _close(res: _UpResponse) -> None:
    transport = getattr(res.reader, "_transport", None)
    if transport is not None:
        transport.abort()


async def _first_event(res: _UpResponse, timeout_s: float) -> _SseEvent | None:
    """The first event of a probe's event stream, or None (cut short or too slow)."""
    parser = _SseParser(64 * 1024)

    async def read() -> _SseEvent | None:
        async for chunk in res.chunks("GET"):
            events = parser.push(chunk)
            if events:
                return events[0]
        return None

    try:
        return await asyncio.wait_for(read(), timeout_s)
    except (TimeoutError, ValueError, OSError, asyncio.IncompleteReadError):
        return None


# -- where the broker listens ----------------------------------------------------------


def mcp_broker_from_env(
    env: Mapping[str, str],
    on_blocked: Callable[[dict[str, str]], None] | None = None,
    interfaces: Interfaces = system_interfaces,
) -> McpBroker:
    """The production broker, on `ARGUS_INTEGRATION_MCP_PORT` or any free port. Without
    `ARGUS_INTEGRATION_ROUTE_BIND` it listens on the docker bridge, which sessions reach
    as `host.docker.internal`. With the bind set (the socket-mode topology, where
    sessions run on the outer daemon) it listens at that address instead, with no
    `docker0` fallback, and the grant URLs name the bind address literally, which sessions
    on the operator's network resolve without DNS. The operator's environment sets the
    port and the bind only; nothing turns the checks off."""
    raw = (env.get("ARGUS_INTEGRATION_MCP_PORT") or "").strip()
    port = (int(raw) if re.fullmatch(r"\d{1,5}", raw) else -1) if raw else 0
    bind = env.get("ARGUS_INTEGRATION_ROUTE_BIND")
    if bind is None:

        async def bridge() -> str | None:
            return docker_bridge_ipv4(interfaces)

        return McpBroker(bind_host=bridge, port=port, on_blocked=on_blocked)
    # Resolved once and shared by the listener and the grant URLs, so the advertised host
    # is always the bound one even if the interface set changes in between. An invalid
    # bind never reaches a grant URL because listening fails closed first.
    resolved: list[str | None] = []

    def host() -> str | None:
        if not resolved:
            resolved.append(route_bind_address(bind.strip(), interfaces))
        return resolved[0]

    async def explicit() -> str | None:
        address = host()
        if address:
            return address
        raise McpRefusal(
            "env_integration_route_unavailable",
            "ARGUS_INTEGRATION_ROUTE_BIND does not name one IPv4 address of a local "
            "non-internal interface",
        )

    return McpBroker(
        bind_host=explicit,
        public_host=lambda: host() or "unresolved",
        port=port,
        on_blocked=on_blocked,
    )


__all__ = [
    "GRANT_TTL_MS",
    "MCP_PROBE_TIMEOUT_MS",
    "POLICY_ERROR",
    "STREAM_MAX_MS",
    "McpBroker",
    "McpRefusal",
    "mcp_broker_from_env",
    "oauth_challenge",
]
