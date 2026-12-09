"""Task integrations (integrations spec 3.6): fetch each credential the task opted into
for the attempt the worker holds and install it for the session.

Kubernetes: one ephemeral, namespace-pinned kubeconfig in an attempt-local directory the
session container mounts. The model is told the path, never the token; nothing global (no
~/.kube, no process-wide KUBECONFIG) changes. Each cluster is reached only through the
Argus Kubernetes route (`route.py`): the kubeconfig names it as the cluster's `proxy-url`
with a grant for this attempt, and the worker's Credential Proxy path stays as it is for
everything else. No kubeconfig is baked into the image.

MCP: the token stays in the worker's MCP broker (`mcp.py`); the session's MCP config gets
one `argus-integration-<name>` server per integration whose URL is an attempt grant on the
broker, which enforces the tool policy.

A token never reaches a log line, an error, a block reason or the prompt: only integration
names, namespaces, versions and reason codes do. Removing the file and revoking the grants
stops this attempt from using the token; it does not revoke the token upstream.
"""

import asyncio
import contextlib
import errno
import json
import os
import posixpath
import re
import shutil
import stat
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import TypeAdapter, ValidationError

from argus_worker.integrations.types import (
    AttemptRef,
    Authorize,
    IntegrationCredential,
    IntegrationFailureReason,
    IntegrationRoute,
    IntegrationsSource,
    IntegrationState,
    IntegrationTransport,
    KubernetesCredential,
    McpCredential,
    McpRoute,
    McpServerEntry,
    McpTransport,
    Refused,
    SessionMcp,
)

# Below the agent group directory; the session container sees it under /workspace/agent.
TASK_INTEGRATIONS_DIR = "task-integrations"
KUBECONFIG_FILE = "kubeconfig"
CONTAINER_GROUP_DIR = "/workspace/agent"
MCP_SERVER_PREFIX = "argus-integration-"

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# DNS-1123 label, as the API validates it; anything else is not installed.
_NAMESPACE = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_BASE64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_TOOL = re.compile(r"[A-Za-z0-9_./-]{1,128}")
MAX_CHANGED = 3  # re-reads after a rotation raced the fetch

# Harness providers the worker installs for without fetching first. The kubeconfig is
# CLI-level and goes to every harness; MCP servers reach the Codex harness only as
# Streamable HTTP (`http`) entries, so for `openai` the broker refuses a legacy HTTP+SSE
# server before it grants anything. A delegated executor is confined only for Claude.
ENGINE_PROVIDERS = frozenset({"anthropic", "local", "custom", "openai"})
EXECUTOR_PROVIDERS = frozenset({"anthropic"})
CODEX_PROVIDER = "openai"
# Codex's `config.toml` has no representation for a legacy HTTP+SSE server.
CODEX_MCP_TRANSPORTS: tuple[Literal["http", "sse"], ...] = ("http",)

# API refusals that mean "this worker may not have it", never "try again".
_INVALID_CODES = frozenset({"integration_not_selected", "config_invalid"})


class IntegrationError(Exception):
    def __init__(self, reason: IntegrationFailureReason, message: str) -> None:
        super().__init__(message)
        self.reason: IntegrationFailureReason = reason
        self.message = message


class _Changed(Exception):
    """A rotation or config edit landed between the status read and the fetch."""

    code = "integration_changed"


def _api_code(err: BaseException) -> str | None:
    code = getattr(err, "code", None)
    return code if isinstance(code, str) else None


def _api_status(err: BaseException) -> int | None:
    status = getattr(err, "status", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def failure(err: BaseException) -> IntegrationError:
    if isinstance(err, IntegrationError):
        return err
    # Network errors subclass OSError in Python; classify them before local fs OSError.
    if isinstance(err, ConnectionError | TimeoutError):
        return IntegrationError("env_integration_unavailable", "Argus unreachable")
    # A local filesystem error: its errno name only (its message names paths).
    if isinstance(err, OSError):
        name = errno.errorcode.get(err.errno or 0, "error")
        return IntegrationError(
            "env_integration_invalid", f"could not install the kubeconfig: {name}"
        )
    code = _api_code(err)
    if code == "integration_engine_unsupported":
        return IntegrationError("env_integration_unsupported", f"Argus refused: {code}")
    if code in _INVALID_CODES:
        return IntegrationError("env_integration_invalid", f"Argus refused: {code}")
    # The API's code is safe to repeat (a fixed identifier); its message and anything else
    # are not, so only the code or the HTTP status is kept.
    status = _api_status(err)
    if code:
        what = f"Argus refused: {code}"
    elif status:
        what = f"Argus answered {status}"
    else:
        what = "Argus unreachable"
    return IntegrationError("env_integration_unavailable", what)


def task_integrations_path(group_dir: Path | str, task_id: str) -> Path:
    if not _UUID.fullmatch(task_id):
        raise IntegrationError("env_integration_invalid", "bad task id")
    return Path(group_dir) / TASK_INTEGRATIONS_DIR / task_id


# -- the attempt directory (every step relative to a held directory fd) ------------------


def _hold(name: str | Path, what: str, dir_fd: int | None = None) -> int:
    """Open `name` as a directory without following a final link."""
    try:
        return os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )
    except OSError as err:
        if err.errno in (errno.ELOOP, errno.ENOTDIR):
            raise IntegrationError(
                "env_integration_invalid", f"the {what} is not a real directory"
            ) from err
        raise


def _private_dir(parent: int, name: str, what: str, create: bool = True) -> int:
    """A private real directory `name` in `parent`: created 0700, never a link, never
    shared."""
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent)
    fd = _hold(name, what, parent)
    st = os.fstat(fd)
    why = None
    if st.st_uid != os.getuid():
        why = f"the {what} is not owned by the worker user"
    elif st.st_mode & 0o077:
        why = f"the {what} is not private"
    if why:
        os.close(fd)
        raise IntegrationError("env_integration_invalid", why)
    return fd


def _write_atomic(dirfd: int, leaf: str, data: str) -> None:
    """Write `data` to `leaf` through a fresh exclusive sibling, fsync and a rename."""
    tmp = f".{leaf}.{uuid.uuid4()}.tmp"
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=dirfd,
    )
    try:
        os.write(fd, data.encode())
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.rename(tmp, leaf, src_dir_fd=dirfd, dst_dir_fd=dirfd)


def _remove(dirfd: int, name: str) -> None:
    """Remove an entry of a held directory; a link is removed, never followed."""
    try:
        st = os.lstat(name, dir_fd=dirfd)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(name, dir_fd=dirfd)
    else:
        os.unlink(name, dir_fd=dirfd)


def _empty_dir(dirfd: int) -> None:
    for name in os.listdir(dirfd):
        _remove(dirfd, name)


def _with_dirs[T](
    group_dir: Path | str,
    task_id: str | None,
    create: bool,
    fn: Callable[[int, int | None], T],
) -> T | None:
    held: list[int] = []
    try:
        held.append(_hold(group_dir, "group directory"))
        held.append(
            _private_dir(
                held[0], TASK_INTEGRATIONS_DIR, "task integrations root", create
            )
        )
        if task_id:
            held.append(
                _private_dir(held[1], task_id, "task integrations directory", create)
            )
        return fn(held[1], held[2] if len(held) > 2 else None)
    except FileNotFoundError:
        if not create:
            return None
        raise
    finally:
        for fd in held:
            os.close(fd)


# -- credentials -------------------------------------------------------------------------


def _check_credential(c: IntegrationCredential, want: IntegrationState) -> None:
    def bad(why: str) -> IntegrationError:
        return IntegrationError(
            "env_integration_invalid", f"integration {want.name}: {why}"
        )

    if (
        c.integration_id != want.integration_id
        or c.secret_version != want.secret_version
        or c.kind != want.kind
    ):
        raise bad("the delivered credential is not the one selected")
    if not _NAME.fullmatch(c.name):
        raise bad("unsafe name")
    if not c.token or re.search(r"\s", c.token):
        raise bad("unusable token")
    if isinstance(c, McpCredential):
        if not _plain_https(c.url, fragment_ok=False):
            raise bad("url is not a plain https URL")
        if c.tool_policy == "allowlist" and not c.tools:
            raise bad("an allowlist with no tools")
        if c.tools and any(not _TOOL.fullmatch(t) for t in c.tools):
            raise bad("unsafe tool name")
        return
    if not _NAMESPACE.fullmatch(c.namespace):
        raise bad("namespace is not a DNS-1123 label")
    if not _plain_https(c.server, fragment_ok=True):
        raise bad("server is not a plain https URL")
    if c.ca_data is not None and not _BASE64.fullmatch(c.ca_data):
        raise bad("ca_data is not base64")


def _plain_https(url: str, *, fragment_ok: bool) -> bool:
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname:
        return False
    if parts.username or parts.password:
        return False
    return fragment_ok or not (parts.fragment or url.endswith("#"))


def render_kubeconfig(
    creds: Sequence[KubernetesCredential], proxies: Mapping[str, str]
) -> str:
    """One context per integration, pinned to its namespace; the first is current. TLS is
    verified against `ca_data` when given, else the system store; never skipped. Each
    cluster goes through its route grant (`proxy-url`), never a process-wide proxy."""
    if any(not proxies.get(c.integration_id) for c in creds):
        raise IntegrationError(
            "env_integration_route_unavailable", "a cluster has no route"
        )
    config = {
        "apiVersion": "v1",
        "kind": "Config",
        "preferences": {},
        "clusters": [
            {
                "name": c.name,
                "cluster": {
                    "server": c.server,
                    **({"certificate-authority-data": c.ca_data} if c.ca_data else {}),
                    "proxy-url": proxies[c.integration_id],
                },
            }
            for c in creds
        ],
        "users": [{"name": c.name, "user": {"token": c.token}} for c in creds],
        "contexts": [
            {
                "name": c.name,
                "context": {
                    "cluster": c.name,
                    "user": c.name,
                    "namespace": c.namespace,
                },
            }
            for c in creds
        ],
        "current-context": creds[0].name if creds else "",
    }
    return json.dumps(config, indent=2, ensure_ascii=False) + "\n"


def _holder(
    source: IntegrationsSource, task_id: str, attempt: int
) -> Callable[[KubernetesCredential | McpCredential], Authorize]:
    """Does Argus still deliver `c` to the attempt, at its versions? (The status call
    checks the lease.)"""

    def hold(c: KubernetesCredential | McpCredential) -> Authorize:
        async def check() -> bool:
            return any(
                s.integration_id == c.integration_id
                and s.readiness == "ready"
                and s.secret_version == c.secret_version
                and s.config_version == c.config_version
                for s in await source.status(task_id, attempt)
            )

        return check

    return hold


def mcp_server_name(name: str) -> str:
    """The session's MCP server name of an integration."""
    return f"{MCP_SERVER_PREFIX}{name}"


def integration_mcp_hosts(mcp_servers_json: str | None) -> list[str]:
    """The hosts of a session's `argus-integration-*` MCP servers (its JSON
    `mcp_servers`): the broker, which the session reaches direct. Through the proxy the
    grant URL would be proxy-visible and the call refused."""
    try:
        servers = json.loads(mcp_servers_json or "{}")
    except ValueError:
        return []
    if not isinstance(servers, dict):
        return []
    hosts: dict[str, None] = {}
    for name, entry in servers.items():
        url = entry.get("url") if isinstance(entry, dict) else None
        if not name.startswith(MCP_SERVER_PREFIX) or not isinstance(url, str):
            continue
        try:
            host = urlsplit(url).hostname
        except ValueError:
            continue
        if host:
            hosts[host] = None
    return list(hosts)


def with_integration_servers(
    existing: object, servers: Mapping[str, McpServerEntry]
) -> dict[str, Any]:
    """`existing` MCP servers with every `argus-integration-*` one replaced by
    `servers`."""
    kept = (
        {k: v for k, v in existing.items() if not k.startswith(MCP_SERVER_PREFIX)}
        if isinstance(existing, dict)
        else {}
    )
    return kept | {k: {"type": v.type, "url": v.url} for k, v in servers.items()}


# -- results -----------------------------------------------------------------------------


@dataclass(frozen=True)
class InstalledIntegration:
    """Non-secret, safe to log and to tell the model."""

    integration_id: str
    kind: Literal["kubernetes", "mcp"]
    name: str
    namespace: str | None
    tool_policy: Literal["allowlist", "all", "unknown"] | None
    secret_version: int
    config_version: int
    expires_at: str | None
    access: str
    # MCP: the session's server name and the tools it may call (None: every listed one).
    server: str | None = None
    tools: tuple[str, ...] | None = None


@dataclass(frozen=True)
class InstalledIntegrations:
    task_id: str
    attempt: int
    # Host path of the attempt directory, and the kubeconfig path the session sees
    # (None: no Kubernetes).
    dir: Path
    kubeconfig: str | None
    integrations: tuple[InstalledIntegration, ...]
    # The harness engine's provider, so a re-grant keeps its transport limits.
    engine_provider: str | None = None


@dataclass(frozen=True)
class Installed:
    installed: InstalledIntegrations | None
    ok: Literal[True] = True


IntegrationsResult = Installed | Refused


@dataclass(frozen=True)
class IntegrationTransports:
    transport: IntegrationTransport | None = None  # absent: Kubernetes fails closed
    mcp: McpTransport | None = None  # absent: MCP fails closed
    session_mcp: SessionMcp | None = None


@dataclass(frozen=True)
class Recheck:
    state: Literal["kept", "refreshed", "removed"]
    installed: InstalledIntegrations | None
    why: str | None = None


def _kube(creds: Sequence[IntegrationCredential]) -> list[KubernetesCredential]:
    return [c for c in creds if isinstance(c, KubernetesCredential)]


def _mcp(creds: Sequence[IntegrationCredential]) -> list[McpCredential]:
    return [c for c in creds if isinstance(c, McpCredential)]


def _describe(
    task_id: str,
    attempt: int,
    directory: Path,
    leaf: str,
    creds: Sequence[IntegrationCredential],
    engine_provider: str | None,
) -> InstalledIntegrations:
    items: list[InstalledIntegration] = []
    for c in creds:
        mcp = isinstance(c, McpCredential)
        items.append(
            InstalledIntegration(
                integration_id=c.integration_id,
                kind=c.kind,
                name=c.name,
                namespace=c.namespace if isinstance(c, KubernetesCredential) else None,
                tool_policy=c.tool_policy if isinstance(c, McpCredential) else None,
                secret_version=c.secret_version,
                config_version=c.config_version,
                expires_at=c.expires_at,
                access=c.access,
                server=mcp_server_name(c.name) if mcp else None,
                tools=(
                    tuple(c.tools) if isinstance(c, McpCredential) and c.tools else None
                ),
            )
        )
    return InstalledIntegrations(
        task_id=task_id,
        attempt=attempt,
        dir=directory,
        kubeconfig=(
            posixpath.join(
                CONTAINER_GROUP_DIR,
                TASK_INTEGRATIONS_DIR,
                task_id,
                leaf,
                KUBECONFIG_FILE,
            )
            if _kube(creds)
            else None
        ),
        integrations=tuple(items),
        engine_provider=engine_provider,
    )


# -- Argus as the source ------------------------------------------------------------------

_STATES: TypeAdapter[list[IntegrationState]] = TypeAdapter(list[IntegrationState])
_CREDENTIAL: TypeAdapter[IntegrationCredential] = TypeAdapter(IntegrationCredential)


class ClientSource:
    """`IntegrationsSource` over `ArgusClient`. A malformed answer is refused without
    quoting it (a credential answer holds a token)."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def status(self, task_id: str, attempt: int) -> list[IntegrationState]:
        data = await self._client.integrations_status(task_id, attempt)
        try:
            return _STATES.validate_python(data)
        except ValidationError:
            raise IntegrationError(
                "env_integration_unavailable", "Argus sent an unusable status"
            ) from None

    async def credential(
        self, task_id: str, integration_id: str, attempt: int, version: int
    ) -> KubernetesCredential | McpCredential:
        data = await self._client.integrations_credential(
            task_id, integration_id, attempt, version
        )
        try:
            return _CREDENTIAL.validate_python(data)
        except ValidationError:
            raise IntegrationError(
                "env_integration_invalid", "Argus sent an unusable credential"
            ) from None


async def _fetch_all(
    source: IntegrationsSource, task_id: str, attempt: int
) -> list[IntegrationCredential]:
    """Every selected integration at its current version, or a typed refusal."""
    rounds = 0
    while True:
        states = await source.status(task_id, attempt)
        blocked = [s for s in states if s.readiness != "ready"]
        if blocked:
            listed = ", ".join(f"{s.name} ({s.readiness})" for s in blocked)
            raise IntegrationError(
                "env_integration_unavailable", f"not deliverable: {listed}"
            )
        try:
            creds: list[IntegrationCredential] = []
            for s in states:
                c = await source.credential(
                    task_id, s.integration_id, attempt, s.secret_version
                )
                # A config edit landed after the status read: read it again, as for a
                # rotation.
                if c.config_version != s.config_version:
                    raise _Changed
                _check_credential(c, s)
                creds.append(c)
            return creds
        except Exception as err:
            # A rotation landed between the status read and the fetch: read it again.
            rounds += 1
            if _api_code(err) != "integration_changed" or rounds >= MAX_CHANGED:
                raise


async def _open_mcp(
    broker: McpTransport | None,
    session: SessionMcp | None,
    source: IntegrationsSource,
    creds: Sequence[McpCredential],
    task_id: str,
    attempt: int,
    engine_provider: str | None,
) -> None:
    """Grant this attempt a broker URL for every MCP server and probe each, then point
    the session's MCP config at them; or refuse. No broker or no session config fails
    closed."""
    if broker is None or session is None:
        raise IntegrationError(
            "env_integration_route_unavailable", "no MCP broker is configured"
        )
    holds = _holder(source, task_id, attempt)
    opened = await broker.open(
        AttemptRef(task_id, attempt),
        [
            McpRoute(
                integration_id=c.integration_id,
                name=c.name,
                url=c.url,
                tools=c.tools,
                tool_policy=c.tool_policy,
                token=c.token,
                expires_at=c.expires_at,
                authorize=holds(c),
                transports=CODEX_MCP_TRANSPORTS
                if engine_provider == CODEX_PROVIDER
                else None,
            )
            for c in creds
        ],
    )
    if isinstance(opened, Refused):
        raise IntegrationError(opened.reason, opened.error)
    servers: dict[str, McpServerEntry] = {}
    for c in creds:
        entry = opened.servers.get(c.integration_id)
        if entry is None:
            raise IntegrationError(
                "env_integration_route_unavailable", f"{c.name}: no grant"
            )
        servers[mcp_server_name(c.name)] = entry
    await session.set(servers)


async def _open_routes(
    transport: IntegrationTransport | None,
    source: IntegrationsSource,
    creds: Sequence[KubernetesCredential],
    task_id: str,
    attempt: int,
) -> dict[str, str]:
    """Grant this attempt a route to every cluster and prove each end to end, or refuse.
    Each grant asks Argus again, for every new tunnel, whether the attempt still holds
    that integration at that version. No transport at all fails closed."""
    if not creds:
        return {}
    if transport is None:
        raise IntegrationError(
            "env_integration_route_unavailable", "no Kubernetes route is configured"
        )
    holds = _holder(source, task_id, attempt)
    opened = await transport.open(
        AttemptRef(task_id, attempt),
        [
            IntegrationRoute(
                integration_id=c.integration_id,
                name=c.name,
                server=c.server,
                ca_data=c.ca_data,
                authorize=holds(c),
            )
            for c in creds
        ],
    )
    if isinstance(opened, Refused):
        raise IntegrationError(opened.reason, opened.error)
    return opened.proxies


async def _revoke_all(task_id: str, transports: IntegrationTransports) -> None:
    """Cut every grant of the task and take its servers out of the session's MCP
    config."""
    if transports.transport:
        transports.transport.revoke(task_id)
    if transports.mcp:
        transports.mcp.revoke(task_id)
    if transports.session_mcp:
        await transports.session_mcp.set({})


async def _quietly(task_id: str, transports: IntegrationTransports) -> None:
    with contextlib.suppress(Exception):
        await _revoke_all(task_id, transports)


def _install_files(
    group_dir: Path,
    task_id: str,
    leaf: str,
    clusters: Sequence[KubernetesCredential],
    proxies: Mapping[str, str],
) -> None:
    def write(_root: int, task: int | None) -> None:
        assert task is not None
        _empty_dir(task)
        os.mkdir(leaf, 0o700, dir_fd=task)
        if not clusters:
            return
        fd = _private_dir(task, leaf, "attempt directory", create=False)
        try:
            _write_atomic(fd, KUBECONFIG_FILE, render_kubeconfig(clusters, proxies))
        finally:
            os.close(fd)

    _with_dirs(group_dir, task_id, True, write)


async def install_task_integrations(
    *,
    group_dir: Path | str,
    task_id: str,
    attempt: int,
    selected: Sequence[str] | None,
    engine_provider: str | None,
    executor_provider: str | None,
    source: IntegrationsSource,
    transports: IntegrationTransports | None = None,
) -> IntegrationsResult:
    """Before the session starts: install the attempt's kubeconfig and MCP servers, or
    say why they cannot be. A task with no integrations installs nothing; any previous
    attempt's directory is removed either way, so attempts never share one."""
    group = Path(group_dir)
    tr = transports or IntegrationTransports()
    try:
        if not selected:
            if _UUID.fullmatch(task_id):
                await remove_task_integrations(group, task_id)
            if tr.session_mcp:
                await tr.session_mcp.set({})
            return Installed(None)
        task_integrations_path(group, task_id)
        for role, provider in (
            ("engine", engine_provider),
            ("executor", executor_provider),
        ):
            if role == "executor" and provider is None:
                continue
            allowed = ENGINE_PROVIDERS if role == "engine" else EXECUTOR_PROVIDERS
            want = (
                "a harness engine (anthropic, local, custom or openai)"
                if role == "engine"
                else "a Claude executor"
            )
            if not provider or provider not in allowed:
                raise IntegrationError(
                    "env_integration_unsupported",
                    f"Task integrations need {want}; this worker's {role} is "
                    f"{provider or 'unknown'}",
                )
        creds = await _fetch_all(source, task_id, attempt)
        if not creds:
            raise IntegrationError(
                "env_integration_unavailable",
                "none of the selected integrations is deliverable to this task",
            )
        # Before anything is written: a cluster with no proven route never gets a
        # kubeconfig.
        clusters = _kube(creds)
        proxies = await _open_routes(tr.transport, source, clusters, task_id, attempt)
        leaf = f"{attempt}-{uuid.uuid4()}"
        await asyncio.to_thread(_install_files, group, task_id, leaf, clusters, proxies)
        servers = _mcp(creds)
        if servers:
            await _open_mcp(
                tr.mcp,
                tr.session_mcp,
                source,
                servers,
                task_id,
                attempt,
                engine_provider,
            )
        elif tr.session_mcp:
            await tr.session_mcp.set({})
        directory = task_integrations_path(group, task_id) / leaf
        return Installed(
            _describe(task_id, attempt, directory, leaf, creds, engine_provider)
        )
    except Exception as err:
        e = failure(err)
        await _quietly(task_id, tr)
        if _UUID.fullmatch(task_id):
            with contextlib.suppress(Exception):
                await remove_task_integrations(group, task_id)
        return Refused(e.reason, e.message)


def _refresh_files(
    group_dir: Path,
    task_id: str,
    leaf: str,
    clusters: Sequence[KubernetesCredential],
    proxies: Mapping[str, str],
) -> bool:
    def write(_root: int, task: int | None) -> bool:
        assert task is not None
        fd = _private_dir(task, leaf, "attempt directory", create=False)
        try:
            if clusters:
                _write_atomic(fd, KUBECONFIG_FILE, render_kubeconfig(clusters, proxies))
        finally:
            os.close(fd)
        return True

    return bool(_with_dirs(group_dir, task_id, False, write))


async def recheck_task_integrations(
    group_dir: Path | str,
    installed: InstalledIntegrations,
    source: IntegrationsSource,
    transports: IntegrationTransports | None = None,
) -> Recheck:
    """On every heartbeat while the attempt runs: anything no longer deliverable
    (revoked, expired, the store down, the selection or the lease gone) removes the file
    and the MCP servers; a rotation or config edit replaces them. A transient failure to
    reach Argus keeps them: the lease ends the attempt, and removes them, if that
    persists (new tunnels and MCP requests already fail closed: each asks Argus).
    Removal revokes the grants and cuts their tunnels, requests and streams; a rotation
    re-grants (cutting the old version's) and probes again before it replaces anything. A
    kept install renews the attempt's MCP grants, which otherwise lapse within minutes."""
    group = Path(group_dir)
    tr = transports or IntegrationTransports()
    task_id, attempt = installed.task_id, installed.attempt
    try:
        states = await source.status(task_id, attempt)
    except Exception as err:
        s = _api_status(err)
        if s is not None and 400 <= s < 500 and s not in (408, 429):
            await _revoke_all(task_id, tr)
            await remove_task_integrations(group, task_id)
            return Recheck("removed", None, _api_code(err) or f"HTTP {s}")
        return Recheck("kept", installed)
    had = {i.integration_id: i for i in installed.integrations}
    gone = [s for s in states if s.readiness != "ready" or s.integration_id not in had]
    if gone or len(states) != len(had):
        await _revoke_all(task_id, tr)
        await remove_task_integrations(group, task_id)
        why = ", ".join(f"{s.name} ({s.readiness})" for s in gone)
        return Recheck("removed", None, why or "selection changed")

    def same(s: IntegrationState) -> bool:
        i = had[s.integration_id]
        return (
            i.secret_version == s.secret_version
            and i.config_version == s.config_version
        )

    if all(same(s) for s in states):
        if tr.mcp:
            tr.mcp.renew(task_id, attempt)
        return Recheck("kept", installed)
    try:
        creds = await _fetch_all(source, task_id, attempt)
        clusters = _kube(creds)
        proxies = await _open_routes(tr.transport, source, clusters, task_id, attempt)
        leaf = installed.dir.name
        wrote = await asyncio.to_thread(
            _refresh_files, group, task_id, leaf, clusters, proxies
        )
        if not wrote:
            raise IntegrationError("env_integration_invalid", "attempt directory gone")
        servers = _mcp(creds)
        if servers:
            await _open_mcp(
                tr.mcp,
                tr.session_mcp,
                source,
                servers,
                task_id,
                attempt,
                installed.engine_provider,
            )
        return Recheck(
            "refreshed",
            _describe(
                task_id, attempt, installed.dir, leaf, creds, installed.engine_provider
            ),
        )
    except Exception as err:
        await _quietly(task_id, tr)
        await remove_task_integrations(group, task_id)
        return Recheck("removed", None, failure(err).message)


def _remove_task(group_dir: Path, task_id: str) -> None:
    def rm(root: int, _task: int | None) -> None:
        _remove(root, task_id)

    _with_dirs(group_dir, None, False, rm)


async def remove_task_integrations(group_dir: Path | str, task_id: str) -> None:
    """Remove the task's integration directory (every attempt's). Idempotent."""
    task_integrations_path(group_dir, task_id)
    await asyncio.to_thread(_remove_task, Path(group_dir), task_id)


def _sweep(group_dir: Path) -> None:
    root = group_dir / TASK_INTEGRATIONS_DIR
    try:
        st = root.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        root.unlink()
        return
    _with_dirs(group_dir, None, False, lambda r, _t: _empty_dir(r))


async def sweep_task_integrations(group_dir: Path | str) -> None:
    """At worker start: no attempt runs yet, so nothing installed before may survive."""
    await asyncio.to_thread(_sweep, Path(group_dir))


def integration_lines(installed: InstalledIntegrations) -> list[str]:
    """The prompt's non-secret hint: where the kubeconfig is, which MCP tools exist, how
    to use them."""
    lines: list[str] = []
    k = installed.kubeconfig
    clusters = [i for i in installed.integrations if i.kind == "kubernetes"]
    if k and clusters:
        lines.append("Kubernetes access (this attempt only):")
        for i in clusters:
            mode = "read-only" if i.access == "read_only" else "read-write"
            expiry = f", credential expires {i.expires_at}" if i.expires_at else ""
            lines.append(f"- {i.name}: namespace {i.namespace}, {mode}{expiry}")
        lines += [
            f"Run kubectl as `kubectl --kubeconfig {k} ...` (or `KUBECONFIG={k} "
            "kubectl ...`); delegated",
            "Claude runs get it as KUBECONFIG. Each context is pinned to its namespace; "
            "use `--context <name>`",
            "to pick another. Never print, copy or commit the kubeconfig (`cat`, "
            "`kubectl config view --raw`):",
            "it holds a live token. It is removed when the attempt ends or the "
            "integration is revoked.",
            "Each cluster is reached through its own Argus route (the kubeconfig's "
            "proxy-url), with",
            "end-to-end TLS. A proxy, x509 or certificate error from kubectl is an "
            "environment problem,",
            "not one to work around: never edit the proxy-url, server or CA, pass "
            "--server,",
            "--insecure-skip-tls-verify or --certificate-authority, or change "
            "HTTPS_PROXY or NO_PROXY;",
            "stop and reply FAIL: with the kubectl error.",
        ]
    servers = [i for i in installed.integrations if i.kind == "mcp" and i.server]
    if servers:
        if lines:
            lines.append("")
        lines.append(
            "MCP integrations (this attempt only, through an Argus broker that holds "
            "the credential):"
        )
        for i in servers:
            tools = (
                "tools " + ", ".join(f"`mcp__{i.server}__{t}`" for t in i.tools)
                if i.tools
                else "every tool it lists"
            )
            expiry = f"; credential expires {i.expires_at}" if i.expires_at else ""
            lines.append(f"- {i.name}: MCP server `{i.server}`, {tools}{expiry}")
        lines += [
            "Only these tools work, and only tool calls (no resources or prompts). A "
            "call Argus denies",
            '("denied by Argus policy") is final: do not retry it or reach the server '
            "another way.",
            "These servers reach only this session: a delegated run does not inherit "
            "them,",
            "so call their tools here instead of delegating that work.",
            "If the tools are missing or every call fails, stop and reply FAIL: with "
            "the error.",
        ]
    return lines


__all__ = [
    "CODEX_MCP_TRANSPORTS",
    "KUBECONFIG_FILE",
    "MCP_SERVER_PREFIX",
    "TASK_INTEGRATIONS_DIR",
    "ClientSource",
    "Installed",
    "InstalledIntegration",
    "InstalledIntegrations",
    "IntegrationError",
    "IntegrationTransports",
    "IntegrationsResult",
    "Recheck",
    "failure",
    "install_task_integrations",
    "integration_lines",
    "integration_mcp_hosts",
    "mcp_server_name",
    "recheck_task_integrations",
    "remove_task_integrations",
    "render_kubeconfig",
    "sweep_task_integrations",
    "task_integrations_path",
    "with_integration_servers",
]
