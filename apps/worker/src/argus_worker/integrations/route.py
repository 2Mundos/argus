"""The Kubernetes route of task integrations (integrations spec 3.6, "Route"): an
Argus-owned CONNECT broker in the worker process, the only way a session's kubectl
reaches a cluster. The Credential Proxy terminates TLS on its own CONNECT path, so it
cannot carry a cluster-pinned kubeconfig; this route never terminates TLS: it splices the
bytes, and kubectl verifies the cluster's CA and hostname itself.

Each grant is minted by the worker after Argus delivered the credential for the attempt it
holds, and lives only in this process's memory: a random secret (the kubeconfig's
`proxy-url` userinfo) bound to one task, attempt, integration and the exact `host:port` of
its server, dialled only at the addresses resolved when it was granted. Every new tunnel
asks Argus again (`authorize`) whether the attempt still holds that integration at that
version. Nothing a session sends (headers, flags, environment) names a task or widens a
grant; an unknown secret is `407`, any other destination `403`. A revoked grant closes its
tunnels at once; every tunnel also closes after `TUNNEL_MAX_MS`, and kubectl reconnects
through a fresh authorization.

Before the kubeconfig is written, `open` proves the route: a CONNECT through the listener
with the grant and a TLS handshake verified against the integration's CA (the bundled
public roots when it has none, never the process's extra CAs) with hostname checking. No
token and no HTTP request is sent. Failures name the integration and a fixed code only,
never a grant or a token.
"""

import asyncio
import base64
import binascii
import contextlib
import hashlib
import ipaddress
import json
import re
import secrets
import socket
import ssl
import subprocess
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from argus_worker.integrations.types import (
    AttemptRef,
    Authorize,
    IntegrationFailureReason,
    IntegrationRoute,
    Refused,
    RouteOk,
    RouteResult,
)

ROUTE_PROBE_TIMEOUT_MS = 10_000
TUNNEL_MAX_MS = 15 * 60_000  # the longest a tunnel lives; a revocation closes it sooner
HEADER_TIMEOUT_S = 10.0
DIAL_TIMEOUT_S = 10.0
MAX_CONNECT_HEADER = 16 * 1024
USER = "argus"

_INTERNAL_V4 = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
)
_INTERNAL_V6 = tuple(
    ipaddress.ip_network(n) for n in ("::/128", "::1/128", "fe80::/10", "ff00::/8")
)


def internal_address(ip: str) -> bool:
    """Loopback, link-local (cloud metadata), unspecified, multicast or reserved: never
    dialled. As the API's `internal_address`: IPv4-mapped IPv6 forms match the IPv4
    rules; anything that is not an IP literal counts as internal."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    nets = _INTERNAL_V4 if isinstance(addr, ipaddress.IPv4Address) else _INTERNAL_V6
    return any(addr in n for n in nets)


Lookup = Callable[[str], Awaitable[Sequence[str]]]


async def system_lookup(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as err:
        raise LookupError("ENOTFOUND") from err
    return list(dict.fromkeys(str(i[4][0]) for i in infos))


class RouteRefusal(Exception):
    def __init__(self, reason: IntegrationFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason: IntegrationFailureReason = reason
        self.message = message


_CODE = re.compile(r"[A-Z0-9_]{1,64}")
_VERIFY_CODES = {
    10: "CERT_HAS_EXPIRED",
    18: "DEPTH_ZERO_SELF_SIGNED_CERT",
    19: "SELF_SIGNED_CERT_IN_CHAIN",
    20: "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
    21: "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
    62: "ERR_TLS_CERT_ALTNAME_INVALID",
    64: "ERR_TLS_CERT_ALTNAME_INVALID",
}


def _err_code(err: BaseException) -> str:
    """A fixed, safe identifier for an error: its errno name or code, never its text."""
    if isinstance(err, ssl.SSLCertVerificationError):
        return _VERIFY_CODES.get(err.verify_code or 0, "CERT_UNTRUSTED")
    if isinstance(err, ssl.SSLError):
        reason = (err.reason or "").upper()
        return reason if _CODE.fullmatch(reason) else "ERR_SSL"
    if isinstance(err, OSError) and err.errno:
        import errno as _errno

        return _errno.errorcode.get(err.errno, "error")
    code = getattr(err, "code", None)
    if isinstance(code, str) and _CODE.fullmatch(code):
        return code
    if isinstance(err, LookupError) and _CODE.fullmatch(str(err)):
        return str(err)
    return "error"


def _key_of(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host else host


@dataclass(frozen=True)
class _Target:
    host: str
    port: int
    authority: str


def _target(server: str) -> _Target | None:
    """The server's host (brackets stripped), port and CONNECT authority; None if
    unusable."""
    try:
        u = urlsplit(server)
        port = u.port or 443
    except ValueError:
        return None
    if u.scheme != "https" or not u.hostname or u.username or u.password:
        return None
    host = u.hostname.lower()
    return _Target(host, port, f"{_bracket(host)}:{port}")


def _secret_of(headers: Sequence[str]) -> str | None:
    """The secret from `Proxy-Authorization: Basic`, as Go sends a proxy URL's
    userinfo."""
    for h in headers:
        if re.match(r"proxy-authorization:", h, re.IGNORECASE):
            m = re.fullmatch(r"[^:]+:\s*Basic\s+([A-Za-z0-9+/=]+)\s*", h, re.IGNORECASE)
            if not m:
                return None
            try:
                plain = base64.b64decode(m.group(1)).decode("utf-8", "replace")
            except (binascii.Error, ValueError):
                return None
            _, colon, rest = plain.partition(":")
            return rest or None if colon else None
    return None


_STATUS_TEXT = {
    403: "Forbidden",
    405: "Method Not Allowed",
    407: "Proxy Authentication Required",
    502: "Bad Gateway",
}


def _answer(writer: asyncio.StreamWriter, status: int) -> None:
    auth = f'Proxy-Authenticate: Basic realm="{USER}"\r\n' if status == 407 else ""
    writer.write(
        f"HTTP/1.1 {status} {_STATUS_TEXT[status]}\r\n{auth}Connection: close\r\n"
        "Content-Length: 0\r\n\r\n".encode()
    )
    with contextlib.suppress(Exception):
        writer.write_eof()
    writer.close()


async def _dial(
    addresses: Sequence[str], port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    """The first pinned address that accepts within the dial timeout."""
    for host in addresses:
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(host, port), DIAL_TIMEOUT_S
            )
        except (OSError, TimeoutError):
            continue
    return None


def _abort(writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(Exception):
        writer.transport.abort()


async def _connect_tunnel(
    listener: tuple[str, int], authority: str, secret: str
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """CONNECT through the route to `authority`; the tunnel streams or a failure whose
    text is safe to show."""
    try:
        reader, writer = await asyncio.open_connection(*listener)
    except OSError as err:
        raise RouteRefusal(
            "env_integration_route_unavailable",
            f"the route is unreachable ({_err_code(err)})",
        ) from None
    try:
        auth = base64.b64encode(f"{USER}:{secret}".encode()).decode()
        writer.write(
            f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n"
            f"Proxy-Authorization: Basic {auth}\r\n\r\n".encode()
        )
        await writer.drain()
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:
            raise _Why(
                "the route closed the connection before answering CONNECT"
            ) from None
        except asyncio.LimitOverrunError:
            raise _Why("the route sent an oversized CONNECT answer") from None
        except OSError as err:
            raise _Why(f"the route is unreachable ({_err_code(err)})") from None
        status = re.match(rb"HTTP/1\.[01] (\d{3})", head)
        if not status:
            raise _Why("the route sent no HTTP answer to CONNECT")
        if status.group(1) != b"200":
            raise _Why(
                f"the route refused the CONNECT (HTTP {status.group(1).decode()})"
            )
        return reader, writer
    except BaseException:
        _abort(writer)
        raise


class _Why(RouteRefusal):
    def __init__(self, message: str) -> None:
        super().__init__("env_integration_route_unavailable", message)


def _tls_context(ca_data: str | None) -> ssl.SSLContext:
    """Verified against the cluster's CA, or the bundled public roots when it has none;
    never the process's extra CAs (`SSL_CERT_FILE` may hold the proxy's own)."""
    if ca_data:
        pem = base64.b64decode(ca_data).decode("utf-8", "replace")
        ctx = ssl.create_default_context(cadata=pem)
    else:
        try:
            import certifi

            ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            ctx = ssl.create_default_context()
    # kubectl (Go) does not enforce OpenSSL's strict X.509 profile; a real cluster CA
    # without an authority key identifier must still verify.
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


async def _probe(
    listener: tuple[str, int],
    secret: str,
    route: IntegrationRoute,
    where: _Target,
    timeout_ms: int,
) -> RouteRefusal | None:
    """None when the grant reaches the cluster end to end through the listener, else
    why."""
    timeout_s = timeout_ms / 1000
    try:
        async with asyncio.timeout(timeout_s):
            _reader, writer = await _connect_tunnel(listener, where.authority, secret)
    except TimeoutError:
        return RouteRefusal(
            "env_integration_route_unavailable",
            f"{route.name}: the route did not open a tunnel within {timeout_ms} ms",
        )
    except RouteRefusal as err:
        return RouteRefusal(
            "env_integration_route_unavailable", f"{route.name}: {err.message}"
        )
    try:
        async with asyncio.timeout(timeout_s):
            await writer.start_tls(
                _tls_context(route.ca_data), server_hostname=where.host
            )
        return None
    except TimeoutError:
        return RouteRefusal(
            "env_integration_route_unavailable",
            f"{route.name}: no TLS handshake through the route within {timeout_ms} ms",
        )
    except (ssl.SSLError, OSError, ValueError) as err:
        c = _err_code(err)
        what = (
            "the certificate presented through the route does not name the server "
            f"({c}); something intercepts TLS"
            if c == "ERR_TLS_CERT_ALTNAME_INVALID"
            else "the certificate presented through the route is not trusted by the "
            f"integration's CA ({c}); something intercepts TLS or the CA is wrong"
        )
        return RouteRefusal(
            "env_integration_gateway_intercepts", f"{route.name}: {what}"
        )
    finally:
        _abort(writer)


@dataclass(eq=False)
class _Grant:
    key: str
    task_id: str
    attempt: int
    authority: str  # `host:port` exactly as kubectl asks for it, lowercased
    addresses: list[str]
    port: int
    authorize: Authorize
    tunnels: set[asyncio.StreamWriter] = field(default_factory=set)


async def _pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while data := await src.read(65536):
            dst.write(data)
            await dst.drain()
        if dst.can_write_eof():
            dst.write_eof()
    except (OSError, RuntimeError):
        pass


class KubernetesRoute:
    """The route over one listener. `open` fences every earlier grant of the task,
    grants and proves each cluster; `revoke` and `close` cut tunnels at once."""

    def __init__(
        self,
        *,
        bind_host: Callable[[], Awaitable[str | None]],
        port: int = 0,
        lookup: Lookup = system_lookup,
        tunnel_max_ms: int = TUNNEL_MAX_MS,
        probe_timeout_ms: int = ROUTE_PROBE_TIMEOUT_MS,
    ) -> None:
        self._bind_host = bind_host
        self._port = port
        self._lookup = lookup
        self._tunnel_max_s = tunnel_max_ms / 1000
        self._probe_timeout_ms = probe_timeout_ms
        self._grants: dict[str, _Grant] = {}
        self._conns: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None
        self._listening: asyncio.Task[tuple[str, int]] | None = None

    # -- grants ----------------------------------------------------------------------

    def _drop(self, grant: _Grant) -> None:
        self._grants.pop(grant.key, None)
        for w in list(grant.tunnels):
            _abort(w)
        grant.tunnels.clear()

    def revoke(self, task_id: str, attempt: int | None = None) -> None:
        for g in list(self._grants.values()):
            if g.task_id == task_id and (attempt is None or g.attempt == attempt):
                self._drop(g)

    # -- the listener ----------------------------------------------------------------

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._conns.add(writer)
        try:
            await self._serve(reader, writer)
        except Exception:
            _abort(writer)
        finally:
            self._conns.discard(writer)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT_S
            )
        except (
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            OSError,
        ):
            _abort(writer)
            return
        request_line, *headers = head[:-4].decode("latin1").split("\r\n")
        connect = re.fullmatch(r"CONNECT (\S+) HTTP/1\.[01]", request_line)
        if not connect:
            return _answer(writer, 405)
        secret = _secret_of(headers)
        grant = self._grants.get(_key_of(secret)) if secret else None
        if grant is None:
            return _answer(writer, 407)
        if connect.group(1).lower() != grant.authority:
            return _answer(writer, 403)
        try:
            allowed = await grant.authorize()
        except Exception:
            allowed = False
        if (
            not allowed
            or self._grants.get(grant.key) is not grant
            or writer.is_closing()
        ):
            return _answer(writer, 403)
        up = await _dial(grant.addresses, grant.port)
        if up is None:
            return _answer(writer, 502)
        up_reader, up_writer = up
        if self._grants.get(grant.key) is not grant or writer.is_closing():
            _abort(up_writer)
            return _answer(writer, 403)
        grant.tunnels.add(writer)
        timer = asyncio.get_running_loop().call_later(
            self._tunnel_max_s, _abort, writer
        )
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            # Bytes after the CONNECT head stay in `reader` and are pumped first.
            pumps = [
                asyncio.create_task(_pump(reader, up_writer)),
                asyncio.create_task(_pump(up_reader, writer)),
            ]
            try:
                await asyncio.wait(pumps, return_when=asyncio.FIRST_EXCEPTION)
                await asyncio.gather(*pumps)
            finally:
                for p in pumps:
                    p.cancel()
        except OSError:
            pass
        finally:
            timer.cancel()
            grant.tunnels.discard(writer)
            _abort(up_writer)
            _abort(writer)

    async def _start(self) -> tuple[str, int]:
        host = await self._bind_host()
        if not host:
            raise RouteRefusal(
                "env_integration_route_unavailable",
                "this worker has no docker bridge address for the Kubernetes route",
            )
        port = self._port
        if port < 0 or port > 65535:
            raise RouteRefusal(
                "env_integration_route_unavailable",
                "ARGUS_INTEGRATION_ROUTE_PORT is not a port number",
            )
        server = await asyncio.start_server(
            self._handle, host, port, limit=MAX_CONNECT_HEADER
        )
        self._server = server
        return host, int(server.sockets[0].getsockname()[1])

    async def _listen(self) -> tuple[str, int]:
        if self._listening is None:
            self._listening = asyncio.ensure_future(self._start())
        try:
            return await asyncio.shield(self._listening)
        except RouteRefusal:
            self._listening = None
            raise
        except Exception as err:
            self._listening = None
            raise RouteRefusal(
                "env_integration_route_unavailable",
                f"the Kubernetes route cannot listen ({_err_code(err)})",
            ) from None

    async def _grant_one(
        self, who: AttemptRef, route: IntegrationRoute, listener: tuple[str, int]
    ) -> str:
        where = _target(route.server)
        if where is None:
            raise RouteRefusal(
                "env_integration_invalid", f"{route.name}: the server is not a URL"
            )
        try:
            ipaddress.ip_address(where.host)
            addresses = [where.host]
        except ValueError:
            try:
                addresses = list(await self._lookup(where.host))
            except Exception as err:
                raise RouteRefusal(
                    "env_integration_route_unavailable",
                    f"{route.name}: the server does not resolve ({_err_code(err)})",
                ) from None
        if not addresses or any(internal_address(a) for a in addresses):
            raise RouteRefusal(
                "env_integration_route_unavailable",
                f"{route.name}: the server resolves to a loopback or link-local "
                "address",
            )
        secret = secrets.token_urlsafe(32)
        grant = _Grant(
            key=_key_of(secret),
            task_id=who.task_id,
            attempt=who.attempt,
            authority=where.authority,
            addresses=addresses,
            port=where.port,
            authorize=route.authorize,
        )
        self._grants[grant.key] = grant
        refused = await _probe(listener, secret, route, where, self._probe_timeout_ms)
        if refused:
            raise refused
        return f"http://{USER}:{secret}@{_bracket(listener[0])}:{listener[1]}"

    async def open(
        self, who: AttemptRef, routes: Sequence[IntegrationRoute]
    ) -> RouteResult:
        # A new attempt (or a rotation) fences every earlier grant of the task first.
        self.revoke(who.task_id)
        try:
            listener = await self._listen()
            proxies: dict[str, str] = {}
            for route in routes:
                proxies[route.integration_id] = await self._grant_one(
                    who, route, listener
                )
            return RouteOk(proxies)
        except Exception as err:
            self.revoke(who.task_id)
            e = (
                err
                if isinstance(err, RouteRefusal)
                else RouteRefusal(
                    "env_integration_route_unavailable",
                    f"route error ({_err_code(err)})",
                )
            )
            return Refused(e.reason, e.message)

    async def close(self) -> None:
        """Stop listening and close every tunnel."""
        for g in list(self._grants.values()):
            self._drop(g)
        for w in list(self._conns):
            _abort(w)
        server, self._server, self._listening = self._server, None, None
        if server:
            server.close()
            await server.wait_closed()


# -- where the route listens ---------------------------------------------------------------


@dataclass(frozen=True)
class NicAddress:
    """One address of a network interface, as `os.networkInterfaces()` lists it."""

    address: str
    family: Literal["IPv4", "IPv6"] = "IPv4"
    internal: bool = False


Interfaces = Callable[[], Mapping[str, Sequence[NicAddress]]]

_IPV4 = re.compile(
    r"(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}"
)
_IFNAME = re.compile(r"[A-Za-z0-9_.@-]{1,15}")


def system_interfaces() -> dict[str, list[NicAddress]]:
    """The host's interfaces from `ip -j addr`; empty when that is unavailable (the
    route then has no address and fails closed)."""
    import shutil

    ip_bin = shutil.which("ip")
    if not ip_bin:
        return {}
    try:
        out = subprocess.run(  # noqa: S603 — fixed ip binary from which()
            [ip_bin, "-j", "addr"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout
        data = json.loads(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    found: dict[str, list[NicAddress]] = {}
    for nic in data if isinstance(data, list) else []:
        name = nic.get("ifname")
        if not isinstance(name, str):
            continue
        loop = "LOOPBACK" in (nic.get("flags") or [])
        for a in nic.get("addr_info") or []:
            fam = {"inet": "IPv4", "inet6": "IPv6"}.get(a.get("family"))
            if fam and isinstance(a.get("local"), str):
                found.setdefault(name, []).append(
                    NicAddress(a["local"], fam, loop)  # ty: ignore[invalid-argument-type]
                )
    return found


def docker_bridge_ipv4(interfaces: Interfaces = system_interfaces) -> str | None:
    """IPv4 address of docker0 (the bridge gateway session containers reach the host
    at)."""
    for a in interfaces().get("docker0") or []:
        if a.family == "IPv4" and not a.internal:
            return a.address
    return None


def route_bind_address(
    spec: str, interfaces: Interfaces = system_interfaces
) -> str | None:
    """The operator's `ARGUS_INTEGRATION_ROUTE_BIND` (an IPv4 literal or
    `if:<interface>`), resolved against this process's interfaces when the route starts
    listening: the one IPv4 address it names on a local non-internal interface, else
    None. A wildcard, loopback, link-local, multicast or reserved address, IPv6, a host
    name, an unknown interface, an address not assigned here, or an interface with
    several candidates is None."""
    ifname = spec[3:] if spec.startswith("if:") else None
    if ifname is None:
        if not _IPV4.fullmatch(spec) or internal_address(spec):
            return None
    elif not _IFNAME.fullmatch(ifname):
        return None
    found: dict[str, None] = {}
    for name, addrs in interfaces().items():
        if ifname is not None and name != ifname:
            continue
        for a in addrs:
            if (
                a.family == "IPv4"
                and not a.internal
                and not internal_address(a.address)
                and (ifname is not None or a.address == spec)
            ):
                found[a.address] = None
    return next(iter(found)) if len(found) == 1 else None


def kubernetes_route_from_env(
    env: Mapping[str, str], interfaces: Interfaces = system_interfaces
) -> KubernetesRoute:
    """The production route, on `ARGUS_INTEGRATION_ROUTE_PORT` or any free port. It
    listens at `ARGUS_INTEGRATION_ROUTE_BIND` when the operator's host environment sets
    it (the topology where sessions run on an outer daemon), with no fallback; otherwise
    on the docker bridge, the address the session containers of this process reach it at,
    or nowhere. Nothing a session or a task sends sets either; nothing turns the checks
    off."""
    raw = (env.get("ARGUS_INTEGRATION_ROUTE_PORT") or "").strip()
    bind = env.get("ARGUS_INTEGRATION_ROUTE_BIND")

    async def bridge() -> str | None:
        return docker_bridge_ipv4(interfaces)

    async def explicit() -> str | None:
        assert bind is not None
        host = route_bind_address(bind.strip(), interfaces)
        if host:
            return host
        raise RouteRefusal(
            "env_integration_route_unavailable",
            "ARGUS_INTEGRATION_ROUTE_BIND does not name one IPv4 address of a local "
            "non-internal interface",
        )

    port = (int(raw) if re.fullmatch(r"\d{1,5}", raw) else -1) if raw else 0
    return KubernetesRoute(bind_host=bridge if bind is None else explicit, port=port)


__all__ = [
    "ROUTE_PROBE_TIMEOUT_MS",
    "TUNNEL_MAX_MS",
    "Interfaces",
    "KubernetesRoute",
    "NicAddress",
    "RouteRefusal",
    "docker_bridge_ipv4",
    "internal_address",
    "kubernetes_route_from_env",
    "route_bind_address",
    "system_interfaces",
    "system_lookup",
]
