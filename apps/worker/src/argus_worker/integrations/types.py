"""Shared types of the task-integration modules (integrations spec 3.6).

The wire models (`IntegrationState`, the two credential shapes) mirror
`GET /tasks/{id}/integrations/status` and
`POST /tasks/{id}/integrations/{iid}/credential`. A credential carries a token: it is
never logged, never in an error text and never in the prompt; only integration names,
namespaces, versions and the fixed reason codes are.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, Field

IntegrationFailureReason = Literal[
    "env_integration_unavailable",
    "env_integration_unsupported",
    "env_integration_invalid",
    "env_integration_gateway_intercepts",
    "env_integration_route_unavailable",
]

Readiness = Literal[
    "ready",
    "revoked",
    "expired",
    "tools_unknown",
    "unvalidated",
    "secret_missing",
    "store_unavailable",
]

# One session MCP entry's transport: `http` is Streamable HTTP, `sse` legacy HTTP+SSE.
McpTransportKind = Literal["http", "sse"]


class IntegrationState(BaseModel):
    """`GET /tasks/{id}/integrations/status` row: non-secret."""

    integration_id: str
    kind: Literal["kubernetes", "mcp"]
    name: str
    namespace: str | None = None  # Kubernetes only
    # MCP only: `unknown` is never ready.
    tool_policy: Literal["allowlist", "all", "unknown"] | None = None
    secret_version: int
    # Raised by an admin's config edit: reinstall, as for a new secret_version.
    config_version: int
    expires_at: str | None = None
    readiness: Readiness


class KubernetesCredential(BaseModel):
    kind: Literal["kubernetes"] = "kubernetes"
    integration_id: str
    name: str
    server: str
    namespace: str
    ca_data: str | None = None
    access: Literal["read_only", "read_write"]
    token: str = Field(repr=False)
    secret_version: int
    config_version: int
    expires_at: str | None = None


class McpCredential(BaseModel):
    kind: Literal["mcp"] = "mcp"
    integration_id: str
    name: str
    url: str
    # The allowlist; None with `all` (an admin's explicit read_write choice).
    tools: list[str] | None = None
    tool_policy: Literal["allowlist", "all"]
    access: Literal["read_only", "read_write"]
    token: str = Field(repr=False)
    secret_version: int
    config_version: int
    expires_at: str | None = None


IntegrationCredential = Annotated[
    KubernetesCredential | McpCredential, Field(discriminator="kind")
]

Authorize = Callable[[], Awaitable[bool]]


@dataclass(frozen=True)
class AttemptRef:
    task_id: str
    attempt: int


@dataclass(frozen=True)
class IntegrationRoute:
    """A cluster the kubeconfig would name: what the route grants and probes. Non-secret.
    `authorize` is asked by every new tunnel: does Argus still deliver this to the
    attempt, at this version?"""

    integration_id: str
    name: str
    server: str
    ca_data: str | None
    authorize: Authorize


@dataclass(frozen=True)
class RouteOk:
    proxies: dict[str, str]  # integration id -> proxy URL (carries the grant secret)
    ok: Literal[True] = True


@dataclass(frozen=True)
class Refused:
    reason: IntegrationFailureReason
    error: str
    ok: Literal[False] = False


RouteResult = RouteOk | Refused


class IntegrationTransport(Protocol):
    """The Kubernetes route. `open` replaces every grant of the task with one per route
    for this attempt and proves each end to end; `revoke` drops the task's grants (only
    `attempt`'s, if given) and closes their tunnels."""

    async def open(
        self, who: AttemptRef, routes: Sequence[IntegrationRoute]
    ) -> RouteResult: ...

    def revoke(self, task_id: str, attempt: int | None = None) -> None: ...


@dataclass(frozen=True)
class McpServerEntry:
    type: McpTransportKind
    url: str


@dataclass(frozen=True)
class McpRoute:
    """An MCP server the broker grants; holds the token, which never leaves the broker.
    `transports`: the session transports the harness can consume (None: any)."""

    integration_id: str
    name: str
    url: str
    tools: list[str] | None
    tool_policy: Literal["allowlist", "all"]
    token: str = field(repr=False)
    expires_at: str | None
    authorize: Authorize
    transports: tuple[McpTransportKind, ...] | None = None


@dataclass(frozen=True)
class McpOpenOk:
    servers: dict[str, McpServerEntry]  # integration id -> session entry
    ok: Literal[True] = True


McpOpenResult = McpOpenOk | Refused


class McpTransport(Protocol):
    """The MCP broker. `open` replaces the task's grants with one per route for this
    attempt (a re-open of the same attempt keeps each server's URL) and probes each
    server; `renew` extends the attempt's short-lived grants; `revoke` drops them and
    cuts their requests and streams."""

    async def open(
        self, who: AttemptRef, routes: Sequence[McpRoute]
    ) -> McpOpenResult: ...

    def renew(self, task_id: str, attempt: int) -> None: ...

    def revoke(self, task_id: str, attempt: int | None = None) -> None: ...


class SessionMcp(Protocol):
    """The session's MCP config: `set` replaces every `argus-integration-*` server with
    `servers` (keyed by server name) and keeps every other; `{}` removes them. Grant
    URLs are secrets: an implementation never logs them."""

    async def set(self, servers: dict[str, McpServerEntry]) -> None: ...


class SessionServers:
    """`SessionMcp` of the native worker: the grants the session reads before each turn,
    when its engine writes them into the container."""

    def __init__(self) -> None:
        self.servers: dict[str, McpServerEntry] = {}

    async def set(self, servers: dict[str, McpServerEntry]) -> None:
        self.servers = dict(servers)


class IntegrationsSource(Protocol):
    async def status(self, task_id: str, attempt: int) -> list[IntegrationState]: ...

    async def credential(
        self, task_id: str, integration_id: str, attempt: int, version: int
    ) -> KubernetesCredential | McpCredential: ...
