"""The optional credential proxy listener (credential-proxy spec 3.4, 5).

An in-process asyncio server, off unless `ARGUS_CREDENTIAL_PROXY_BIND` is set. It
parses one HTTP/1.1 request head and hands the connection to a registered handler:
`CONNECT` to the connect handler (Mode B), everything else to the reverse handler
(Mode A). Both answer `501 not_implemented` until their module registers itself;
the handler owns the connection from the request head on, so it streams the body
and decides about keep-alive.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from argus_api.ops import LoopStats

log = logging.getLogger(__name__)

MAX_HEAD_BYTES = 64 * 1024
HEAD_TIMEOUT_S = 15.0
MAX_CONNECTIONS = 256

# RFC 9112 field-name token characters.
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

Mode = str  # "reverse" | "connect"


@dataclass(frozen=True)
class Request:
    """A parsed request head. `headers` keeps wire order; values may be secrets."""

    method: str
    target: str
    version: str
    headers: tuple[tuple[str, str], ...] = field(repr=False)

    def header(self, name: str) -> str | None:
        lowered = name.lower()
        return next((v for k, v in self.headers if k.lower() == lowered), None)


@dataclass(frozen=True)
class Observation:
    """The only facts the proxy logs or counts about a request: never headers,
    query strings or bodies."""

    lease_id: str
    provider: str
    mode: str
    upstream_host: str
    status_code: int
    latency_ms: int
    from_upstream: bool = True  # False: the proxy itself refused the request
    proxy_error_code: str | None = None  # wire JSON `error` when the proxy answers
    exception_type: str | None = None  # caught exception class name, no message
    peer_addr: str | None = None
    peer_port: int | None = None
    proxy_auth_present: bool | None = None
    tls_error_type: str | None = None  # sanitized TLS failure class/reason (495)


Handler = Callable[
    [Request, asyncio.StreamReader, asyncio.StreamWriter], Awaitable[Observation | None]
]


LATENCY_BUCKETS_MS = (10, 50, 100, 500, 1000, 5000, 30000, 120000)
MAX_SERIES = 4096  # per family; the oldest series is dropped past this


class Histogram:
    def __init__(self) -> None:
        self.buckets = [0] * len(LATENCY_BUCKETS_MS)
        self.count = 0
        self.total_ms = 0

    def add(self, latency_ms: int) -> None:
        self.count += 1
        self.total_ms += latency_ms
        for i, bound in enumerate(LATENCY_BUCKETS_MS):
            if latency_ms <= bound:
                self.buckets[i] += 1


class ProxyStats:
    """Counters and latency histograms for the readiness and metrics surface, keyed
    like the log record: `(lease_id, provider, mode, upstream_host, status_code)`
    and the latency of each request. Never headers, query strings or bodies."""

    def __init__(self) -> None:
        self.requests: Counter[tuple[str, str, str, str, int]] = Counter()
        self.latency: dict[tuple[str, str, str, str], Histogram] = {}
        self.upstream_rejections: Counter[tuple[str, int]] = Counter()

    def observe(self, obs: Observation) -> None:
        _bounded(self.requests)
        self.requests[
            (obs.lease_id, obs.provider, obs.mode, obs.upstream_host, obs.status_code)
        ] += 1
        key = (obs.lease_id, obs.provider, obs.mode, obs.upstream_host)
        if key not in self.latency:
            _bounded(self.latency)
            self.latency[key] = Histogram()
        self.latency[key].add(obs.latency_ms)
        if obs.from_upstream and obs.status_code in (401, 403, 429):
            _bounded(self.upstream_rejections)
            self.upstream_rejections[(obs.lease_id, obs.status_code)] += 1
        level = (
            logging.WARNING
            if not obs.from_upstream or obs.status_code >= 400
            else logging.INFO
        )
        fields: dict[str, object] = {
            "lease_id": obs.lease_id,
            "provider": obs.provider,
            "mode": obs.mode,
            "upstream_host": obs.upstream_host,
            "status_code": obs.status_code,
            "latency_ms": obs.latency_ms,
            "from_upstream": obs.from_upstream,
        }
        if obs.proxy_error_code is not None:
            fields["proxy_error_code"] = obs.proxy_error_code
        if obs.exception_type is not None:
            fields["exception_type"] = obs.exception_type
        if obs.peer_addr is not None:
            fields["peer_addr"] = obs.peer_addr
        if obs.peer_port is not None:
            fields["peer_port"] = obs.peer_port
        if obs.proxy_auth_present is not None:
            fields["proxy_auth_present"] = obs.proxy_auth_present
        if obs.tls_error_type is not None:
            fields["tls_error_type"] = obs.tls_error_type
        message = (
            "credential proxy upstream failure"
            if obs.status_code == 502 and obs.proxy_error_code is not None
            else "credential proxy request"
        )
        log.log(level, message, extra={"fields": fields})


def _bounded(series: dict) -> None:
    if len(series) >= MAX_SERIES:
        del series[next(iter(series))]


async def respond(
    writer: asyncio.StreamWriter,
    status: int,
    reason: str,
    code: str,
    *,
    challenge: str | None = None,
) -> None:
    """A small JSON error that closes the connection. `challenge` is a
    `WWW-Authenticate` value for a 401."""
    body = f'{{"error":"{code}"}}'.encode()
    extra = f"WWW-Authenticate: {challenge}\r\n" if challenge else ""
    writer.write(
        f"HTTP/1.1 {status} {reason}\r\n{extra}Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )
    with contextlib.suppress(ConnectionError):
        await writer.drain()


async def not_implemented(
    request: Request, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> Observation | None:
    started = time.monotonic()
    await respond(writer, 501, "Not Implemented", "not_implemented")
    mode = "connect" if request.method == "CONNECT" else "reverse"
    return Observation(
        "-", "-", mode, "-", 501, int((time.monotonic() - started) * 1000)
    )


class MalformedRequest(ValueError):
    pass


async def read_request(reader: asyncio.StreamReader) -> Request:
    """One request head. Raises `MalformedRequest` (and nothing else for bad input)."""
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        raise MalformedRequest("incomplete or oversized request head") from exc
    if len(raw) > MAX_HEAD_BYTES:
        raise MalformedRequest("request head too large")
    try:
        lines = raw[:-4].decode("latin-1").split("\r\n")
        method, target, version = lines[0].split(" ")
    except ValueError:
        raise MalformedRequest("bad request line") from None
    # Python up to 3.11 (urllib, pip, requests) sends CONNECT as HTTP/1.0; the
    # requests inside the tunnel are parsed on their own.
    allowed = ("HTTP/1.1", "HTTP/1.0") if method == "CONNECT" else ("HTTP/1.1",)
    if version not in allowed or not method.isalpha() or not method.isupper():
        raise MalformedRequest("unsupported request line")
    if not target or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in target):
        raise MalformedRequest("bad request target")
    headers = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not _HEADER_NAME.fullmatch(name):
            raise MalformedRequest("bad header line")
        cleaned = value.strip()
        if any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F for c in cleaned):
            raise MalformedRequest("bad header value")
        headers.append((name, cleaned))
    return Request(method, target, version, tuple(headers))


class ProxyServer:
    def __init__(
        self,
        host: str,
        port: int,
        *,
        reverse: Handler = not_implemented,
        connect: Handler = not_implemented,
        stats: ProxyStats | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.reverse = reverse
        self.connect = connect
        self.stats = stats or ProxyStats()
        self.bound_port: int | None = None
        self.started = asyncio.Event()
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._on_connect, self.host, self.port, limit=MAX_HEAD_BYTES
        )
        self.bound_port = self._server.sockets[0].getsockname()[1]
        self.started.set()
        log.info("credential proxy listening on %s:%d", self.host, self.bound_port)

    async def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
        # Cancel active connection tasks and close client sockets BEFORE awaiting
        # `server.wait_closed()`: on Python 3.12+, `wait_closed()` blocks until
        # every accepted client transport closes.
        for writer in list(self._writers):
            with contextlib.suppress(Exception):
                writer.transport.abort()
        for task in list(self._connections):
            task.cancel()
        for task in list(self._connections):
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if server is not None:
            await server.wait_closed()

    async def serve(self, stats: LoopStats) -> None:
        """The supervised task: open the socket, then idle until cancelled."""
        try:
            await self.start()
            stats.record(0.0)
            await asyncio.Event().wait()
        finally:
            await self.stop()

    async def _on_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if len(self._connections) >= MAX_CONNECTIONS:
            await respond(writer, 503, "Service Unavailable", "proxy_overloaded")
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
            return
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        self._writers.add(writer)
        try:
            await self._handle(reader, writer)
        except (ConnectionError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("credential proxy connection failed")
        finally:
            self._connections.discard(task)
            self._writers.discard(writer)
            with contextlib.suppress(Exception):
                writer.close()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request = await asyncio.wait_for(read_request(reader), HEAD_TIMEOUT_S)
        except (MalformedRequest, TimeoutError):
            await respond(writer, 400, "Bad Request", "bad_request")
            return
        handler = self.connect if request.method == "CONNECT" else self.reverse
        observation = await handler(request, reader, writer)
        if observation is not None:
            self.stats.observe(observation)
