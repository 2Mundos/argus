"""Pools and instances (worker lifecycle 3.5)."""

import re
from datetime import datetime
from enum import StrEnum
from typing import Literal
from urllib.parse import SplitResult, parse_qs, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from argus_core.agents import AgentRuntime

POOL_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,39}$"

# What a NanoClaw worker is built to do, so a new one claims it without the admin
# listing anything (worker launch spec): push to a project's repository when the
# task holds a repository lease, and materialize task inputs. A capability only
# makes a task claimable; the lease, preflight and isolation stay per task.
NANOCLAW_WORKER_CAPABILITIES = ("repository:write", "task-inputs")
# The native worker is built to do the same (native-worker spec 3.3).
WORKER_CAPABILITIES = ("repository:write", "task-inputs")


def validate_repository_url(raw: str) -> str:
    """An HTTPS `owner/repository` URL without credentials, query or fragment.
    The one rule for a pool's repositories map and a project's repository."""
    parsed = urlsplit(raw)
    parts = [part for part in parsed.path.split("/") if part]
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or len(parts) != 2
    ):
        raise ValueError("repository must be an HTTPS owner/repository URL")
    return raw


class TargetKind(StrEnum):
    DOCKER = "docker"  # local socket or remote host (DOCKER_HOST ssh:// or tcp://)
    KUBERNETES = "kubernetes"
    # Asyncio tasks in the Argus process; only the built-in orchestrator
    # (builtin-orchestrator spec 3.2).
    INPROCESS = "inprocess"


class RuntimeKind(StrEnum):
    PLAIN = "plain"  # any image that speaks the Argus API itself
    NANOCLAW = "nanoclaw"
    WORKER = "worker"  # the native worker (native-worker spec 3.3)
    BUILTIN = "builtin"  # the built-in orchestrator loop (builtin-orchestrator 3.2)


def _docker_host_ok(host: str) -> bool:
    """unix://, ssh://, https://, or tcp:// with TLS query params."""
    parsed = urlsplit(host)
    scheme = parsed.scheme.lower()
    if scheme in ("unix", "ssh", "https"):
        return True
    if scheme != "tcp":
        return False
    qs = {k.lower(): [x.lower() for x in v] for k, v in parse_qs(parsed.query).items()}
    for key in ("tls", "tlsverify"):
        if qs.get(key, [""])[0] in ("1", "true", "yes"):
            return True
    return False


class DockerOptions(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    host: str | None = None  # None: the Argus process's DOCKER_HOST / local socket
    network: str | None = None
    # Further existing networks the container joins after it starts (the NanoClaw
    # host needs an address on the default bridge where its sessions run).
    extra_networks: list[str] = []
    extra_hosts: list[str] = []  # e.g. "host.docker.internal:host-gateway"
    # OCI runtime for the container, e.g. "sysbox-runc". For the nanoclaw runtime
    # it replaces the shared Docker socket with a daemon inside the instance.
    runtime: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_.-]*$")

    @field_validator("host")
    @classmethod
    def host_scheme(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        if not _docker_host_ok(value):
            raise ValueError(
                "docker host must be unix://, ssh://, https://, or tcp:// with"
                " ?tls=true (plain tcp:// is refused)"
            )
        return value

    @field_validator("extra_networks")
    @classmethod
    def extra_networks_valid(cls, value: list[str]) -> list[str]:
        names = [name.strip() for name in value]
        if any(not name for name in names):
            raise ValueError("docker.extra_networks entries must not be empty")
        if len(set(names)) != len(names):
            raise ValueError("docker.extra_networks must not repeat a network")
        return names

    @model_validator(mode="after")
    def extra_networks_not_primary(self) -> "DockerOptions":
        if self.network and self.network.strip() in self.extra_networks:
            raise ValueError("docker.extra_networks must not repeat docker.network")
        return self


IN_CLUSTER = "in-cluster"


class KubernetesOptions(BaseModel):
    """Where and how the `kubernetes` target runs an instance (one Pod each)."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    # Required: a kubeconfig context name, or "in-cluster" when Argus itself runs
    # in the cluster. Argus never falls back to the kubeconfig's current context:
    # a worker pool must not land on whichever cluster happened to be selected.
    context: str = Field(min_length=1)
    namespace: str = Field(
        default="default", pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", max_length=63
    )
    service_account: str | None = None
    image_pull_secrets: list[str] = []
    node_selector: dict[str, str] = {}


# 107 (sun_path limit) - 1 ("/") - 36 (instance uuid) - len("/data/ncl.sock") = 56.
NANOCLAW_MAX_ROOT_LEN = 107 - 1 - 36 - len("/data/ncl.sock")


_ONECLI_HTTP_HOSTS = frozenset(
    {"localhost", "127.0.0.1", "::1", "[::1]", "host.docker.internal"}
)

# Private Docker DNS for the OneCLI admin service on a user-defined network
# (e.g. `onecli-control`). Not reachable from the public internet; HTTP is
# confined to this exact origin (host `onecli`, port 10254).
_ONECLI_DOCKER_SERVICE_HOST = "onecli"
_ONECLI_DOCKER_SERVICE_PORT = 10254

_DOCKER_BUILTIN_NETWORKS = frozenset({"bridge", "default", "host", "none"})


def _parsed_port(parsed: SplitResult) -> int | None:
    try:
        return parsed.port
    except ValueError:
        return None


def _docker_user_defined_network_ok(network: str | None) -> bool:
    name = (network or "").strip()
    if not name:
        return False
    return name.casefold() not in _DOCKER_BUILTIN_NETWORKS


def _onecli_private_docker_service_http_ok(parsed: SplitResult) -> bool:
    """``http://onecli:10254`` (optional trailing ``/``) on the pool Docker network."""
    if parsed.scheme != "http":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    if host != _ONECLI_DOCKER_SERVICE_HOST:
        return False
    if _parsed_port(parsed) != _ONECLI_DOCKER_SERVICE_PORT:
        return False
    path = parsed.path or ""
    if path not in ("", "/"):
        return False
    return not (parsed.query or parsed.fragment)


def onecli_is_private_docker_service_url(url: str) -> bool:
    return _onecli_private_docker_service_http_ok(urlsplit(url))


def onecli_url_ok(url: str) -> bool:
    """https anywhere, or http to loopback / host.docker.internal / private Docker OneCLI."""
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return bool(host)
    if parsed.scheme == "http":
        if host in _ONECLI_HTTP_HOSTS:
            return True
        return _onecli_private_docker_service_http_ok(parsed)
    return False


class NanoclawOptions(BaseModel):
    """The `nanoclaw` runtime (docs/research/2026-10-14.nanoclaw-integration).

    NanoClaw bind-mounts paths from its own filesystem into agent containers, so
    every path here is an absolute path **on the Docker host** and is mounted at
    the identical path inside the NanoClaw host container.
    """

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    # A NanoClaw checkout, built (`pnpm run build`) with the Argus channel installed.
    install_dir: str = Field(pattern=r"^/")
    # Parent of the per-instance working directories (data/, groups/, store/).
    # Short: NanoClaw binds Unix sockets at <root>/<instance id>/data/ncl.sock and
    # the OS limits socket paths to ~107 bytes (longer fails as "EADDRINUSE").
    instances_root: str = Field(pattern=r"^/", max_length=NANOCLAW_MAX_ROOT_LEN)
    # The NanoClaw agent image, already present on that Docker daemon.
    agent_image: str = Field(min_length=1)
    onecli_url: str = "http://host.docker.internal:10254"
    # Absolute path on the Docker host. Unset in sandboxed mode (`docker.runtime`);
    # unset in socket mode means `/var/run/docker.sock`.
    docker_socket: str | None = Field(default=None, pattern=r"^/")
    # A `docker save` archive on the Docker host, loaded into the instance's own
    # daemon when `docker.runtime` is set (that daemon starts without images).
    # Absent: `agent_image` is pulled from its registry.
    agent_image_archive: str | None = Field(default=None, pattern=r"^/")
    # Node-local checkpoint store for unpublished WIP: an absolute path on the
    # Docker host, mounted rw at the same path in every instance of the pool and
    # passed as ARGUS_CHECKPOINT_DIR. Absent: no store (checkpoints disabled).
    checkpoint_dir: str | None = Field(default=None, pattern=r"^/")
    # Node-local task workspace preservation store (task-workspace-recovery.spec.md):
    # shared across instances; ARGUS_WORKSPACE_RECOVERY_DIR. Absent: disabled.
    workspace_recovery_dir: str | None = Field(default=None, pattern=r"^/")
    # The instance stays alive across tasks and claims the next one on the same agent;
    # off: one task per container (the agent leaves after a clean attempt).
    keep_alive: bool = True
    # Explicit project -> HTTPS repository allowlist; values are not secrets.
    repositories: dict[str, str] = {}
    user: str | None = None  # "uid:gid" to run the host container as
    group_add: list[str] = []  # e.g. the docker socket's group id

    @field_validator("onecli_url")
    @classmethod
    def onecli_url_scheme(cls, value: str) -> str:
        if not onecli_url_ok(value):
            raise ValueError(
                "onecli_url must be https://, or http:// to localhost /"
                " 127.0.0.1 / host.docker.internal / http://onecli:10254 on a"
                " private Docker network, without embedded credentials"
            )
        return value

    @model_validator(mode="before")
    @classmethod
    def drop_retired_provider_lists(cls, data: object) -> object:
        """`account_providers` / `executor_providers` were allowlists that narrowed
        account selection. Persisted pools may still carry them; they are dropped
        on read so they can no longer restrict anything (account selection spec)."""
        if isinstance(data, dict):
            return {
                k: v
                for k, v in data.items()
                if k not in ("account_providers", "executor_providers")
            }
        return data

    @model_validator(mode="after")
    def validate_repositories(self) -> "NanoclawOptions":
        for project, raw in self.repositories.items():
            try:
                validate_repository_url(raw)
            except ValueError:
                raise ValueError(
                    "repositories must map project names to HTTPS owner/repository URLs"
                ) from None
            if not project:
                raise ValueError(
                    "repositories must map project names to HTTPS owner/repository URLs"
                )
        return self


class WorkerOptions(BaseModel):
    """The `worker` runtime (native-worker spec 3.3): `apps/worker` starts the agent
    container itself, so there is no NanoClaw checkout, OneCLI URL, Docker socket
    path or image archive to configure. Every path is an absolute path on the Docker
    host, mounted at the identical path inside the worker container."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    # Parent of the per-instance working directories. No length limit: nothing binds
    # a Unix socket below it (NanoClaw's 56-character cap does not apply).
    workspaces_root: str = Field(pattern=r"^/")
    # The task agent image, already present on that Docker daemon.
    agent_image: str = Field(min_length=1)
    # Node-local checkpoint store for unpublished WIP (ARGUS_CHECKPOINT_DIR).
    checkpoint_dir: str | None = Field(default=None, pattern=r"^/")
    # Node-local task workspace preservation store (ARGUS_WORKSPACE_RECOVERY_DIR).
    workspace_recovery_dir: str | None = Field(default=None, pattern=r"^/")
    # The instance stays alive across tasks; off: one task per container.
    keep_alive: bool = True
    # Explicit project -> HTTPS repository allowlist; values are not secrets.
    repositories: dict[str, str] = {}

    @model_validator(mode="after")
    def validate_repositories(self) -> "WorkerOptions":
        for project, raw in self.repositories.items():
            try:
                validate_repository_url(raw)
            except ValueError:
                raise ValueError(
                    "repositories must map project names to HTTPS owner/repository URLs"
                ) from None
            if not project:
                raise ValueError(
                    "repositories must map project names to HTTPS owner/repository URLs"
                )
        return self


class PoolUpsert(BaseModel):
    target: TargetKind = TargetKind.DOCKER
    runtime: RuntimeKind = RuntimeKind.PLAIN
    image: str = Field(min_length=1, max_length=500)
    capabilities: list[str] = []
    agents_per_instance: int = Field(default=1, ge=1, le=50)
    desired_replicas: int = Field(default=0, ge=0)
    max_replicas: int = Field(ge=0, le=1000)
    env: dict[str, str] = {}
    cpus: float | None = Field(default=None, gt=0)
    memory_mb: int | None = Field(default=None, ge=16)
    # When false (default), a tag-only image missing locally is refused; Argus
    # never silently re-pulls a mutable tag that is already present.
    allow_mutable_images: bool = False
    docker: DockerOptions = DockerOptions()
    kubernetes: KubernetesOptions | None = None  # required for the kubernetes target
    nanoclaw: NanoclawOptions | None = None  # required for the nanoclaw runtime
    worker: WorkerOptions | None = None  # required for the worker runtime
    template: str | None = Field(default=None, max_length=40)  # worker launch 3

    @model_validator(mode="after")
    def consistent(self) -> "PoolUpsert":
        if self.desired_replicas > self.max_replicas:
            raise ValueError("desired_replicas cannot exceed max_replicas")
        if (self.target == TargetKind.INPROCESS) != (
            self.runtime == RuntimeKind.BUILTIN
        ):
            raise ValueError(
                "target inprocess and runtime builtin go together, and only together"
            )
        if (
            self.runtime == RuntimeKind.NANOCLAW
            and self.nanoclaw is not None
            and onecli_is_private_docker_service_url(self.nanoclaw.onecli_url)
        ):
            if self.target != TargetKind.DOCKER:
                raise ValueError(
                    "http://onecli:10254 requires target=docker with a user-defined"
                    " docker.network (e.g. onecli-control)"
                )
            if not _docker_user_defined_network_ok(self.docker.network):
                raise ValueError(
                    "http://onecli:10254 requires a user-defined docker.network"
                    " (not bridge, default, host, or none; e.g. onecli-control)"
                )
        if self.target == TargetKind.KUBERNETES:
            if self.kubernetes is None:
                raise ValueError("the kubernetes target needs the `kubernetes` options")
            if self.runtime != RuntimeKind.PLAIN:
                raise ValueError("only the plain runtime runs on the kubernetes target")
        if self.runtime == RuntimeKind.WORKER:
            if self.worker is None:
                raise ValueError("the worker runtime needs the `worker` options")
            if self.agents_per_instance != 1:
                raise ValueError("the worker runtime runs one agent per instance")
            if self.image == self.worker.agent_image:
                raise ValueError(
                    "image and worker.agent_image must differ: "
                    f"image={self.image!r} equals worker.agent_image "
                    "(worker image vs task agent image)"
                )
        elif self.worker is not None:
            raise ValueError("`worker` options need the worker runtime")
        if self.runtime == RuntimeKind.NANOCLAW:
            if self.nanoclaw is None:
                raise ValueError("the nanoclaw runtime needs the `nanoclaw` options")
            if self.agents_per_instance != 1:
                raise ValueError("the nanoclaw runtime runs one agent per instance")
            if self.image == self.nanoclaw.agent_image:
                raise ValueError(
                    "image and nanoclaw.agent_image must differ: "
                    f"image={self.image!r} equals nanoclaw.agent_image "
                    "(host image vs NanoClaw agent image)"
                )
            if self.docker.runtime:
                if self.nanoclaw.user or self.nanoclaw.group_add:
                    raise ValueError(
                        "with docker.runtime the host runs as root inside its sandbox:"
                        " leave nanoclaw.user and nanoclaw.group_add empty"
                    )
                if self.nanoclaw.docker_socket is not None:
                    raise ValueError(
                        "with docker.runtime the host has no Docker socket:"
                        " leave nanoclaw.docker_socket unset"
                    )
        elif self.docker.runtime and self.target == TargetKind.KUBERNETES:
            raise ValueError("docker.runtime applies to the docker target")
        return self


class Deprecation(BaseModel):
    """A notice that something an operator uses is deprecated. Nothing blocks:
    the notice goes away when the operator fixes it (native-worker spec 3.6)."""

    code: str
    message: str
    docs: str  # repository path of the spec that explains the move
    removal: str  # the roadmap phase that removes it


# The one definition API, launcher text and dashboard share. The message holds no
# quote or backslash, so the host launcher can lift it from JSON with sed.
NANOCLAW_DEPRECATION = Deprecation(
    code="nanoclaw_deprecated",
    message=(
        "NanoClaw is deprecated and will be removed in Phase 6."
        " Run `argus worker migrate` to move NanoClaw pools to native workers."
    ),
    docs="docs/specs/native-worker.spec.md",
    removal="Phase 6",
)


def runtime_deprecation(runtime: RuntimeKind | str) -> Deprecation | None:
    return NANOCLAW_DEPRECATION if runtime == RuntimeKind.NANOCLAW else None


class PoolStatus(StrEnum):
    OK = "ok"
    UNREACHABLE = "unreachable"  # the target could not be queried
    FAILING = "failing"  # starts keep failing (e.g. a bad image)


class Pool(PoolUpsert):
    # Responses always carry every field, so the generated client need not
    # treat defaulted ones as optional.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    name: str
    status: PoolStatus
    last_error: str | None
    live_instances: int  # every instance not confirmed terminated
    created_at: datetime
    updated_at: datetime
    version: str  # updated_at as stored; PATCH takes it as expected_version
    # Set only by the server for the internal orchestrator pool; never via upsert.
    system: Literal["orchestrator"] | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def deprecation(self) -> Deprecation | None:
        return runtime_deprecation(self.runtime)


REDACTED = "***"


class PoolPatch(BaseModel):
    """A partial pool update (MCP operations 3.3). Fields left out are kept; name,
    target and runtime cannot change. `env` merges: a value sets a variable,
    null removes it, and variables not named are kept (values are write-only)."""

    model_config = ConfigDict(extra="forbid")

    expected_version: str = Field(min_length=1)
    image: str | None = Field(default=None, min_length=1, max_length=500)
    capabilities: list[str] | None = None
    agents_per_instance: int | None = Field(default=None, ge=1, le=50)
    desired_replicas: int | None = Field(default=None, ge=0)
    max_replicas: int | None = Field(default=None, ge=0, le=1000)
    env: dict[str, str | None] | None = None
    cpus: float | None = Field(default=None, gt=0)
    memory_mb: int | None = Field(default=None, ge=16)
    allow_mutable_images: bool | None = None
    docker: DockerOptions | None = None
    kubernetes: KubernetesOptions | None = None
    nanoclaw: NanoclawOptions | None = None
    worker: WorkerOptions | None = None


class ScaleRequest(BaseModel):
    desired_replicas: int = Field(ge=0)


class ScaleResult(BaseModel):
    pool: Pool
    # Set when an orchestrator asked for more than max_replicas: a human decides.
    decision_id: str | None = None


class InstanceState(StrEnum):
    RESERVED = "reserved"
    RUNNING = "running"
    TERMINATING = "terminating"
    TERMINATED = "terminated"


class InstanceAgent(BaseModel):
    id: str
    name: str
    state: str
    claimed_tasks: int
    capabilities: list[str] = []
    last_heartbeat_at: datetime | None = None
    runtime: AgentRuntime | None = None


class Instance(BaseModel):
    id: str
    pool: str
    provider_ref: str
    state: InstanceState
    draining: bool
    start_attempts: int
    last_error: str | None
    exit_reason: str | None
    agents: list[InstanceAgent]
    created_at: datetime
    running_at: datetime | None
    terminating_at: datetime | None
    terminated_at: datetime | None
    image: str | None = None  # what it was started with
    image_digest: str | None = None  # as the target reported it once running
    agent_image: str | None = None  # NanoClaw agent image it was started with
    # Started with an agent image no pool declares any more: offered no work, and
    # recycled once idle.
    stale: bool = False


class FactSource(StrEnum):
    """How far a runtime fact is proven, weakest first."""

    CONFIGURED = "configured"  # the pool definition says so
    REQUESTED = "requested"  # Argus asked the target for it
    STARTED = "started"  # the target reports it on the running container
    VALIDATED = "validated"  # a registered, heartbeating agent reports it
    UNKNOWN = "unknown"  # no proof either way


class Fact(BaseModel):
    value: str | bool | list[str] | None
    source: FactSource


class InstanceRuntime(BaseModel):
    image: Fact
    image_digest: Fact
    worker_version: Fact
    capabilities: Fact
    engine: Fact
    executor: Fact
    ready: Fact  # an active agent heartbeats: a live process, not a working model


class InspectedInstance(Instance):
    runtime: InstanceRuntime


class CapabilityDrift(BaseModel):
    """An available account whose provider no live pool can serve: every execution
    capability of that provider is on no pool that is wanted or running."""

    provider: str
    accounts: list[str]  # names of the available accounts of the provider
    missing: list[str]  # capability ids, none of them on a live pool


class PoolInspection(BaseModel):
    pool: Pool
    instances: list[InspectedInstance]  # live ones, newest first
    # Fleet-wide, not about this pool alone: empty when nothing has drifted.
    capability_drift: list[CapabilityDrift] = []


class Check(BaseModel):
    """One measured fact about a pool's readiness. `ok` is None when it could not
    be verified from here (`detail` says why); only False blocks a launch."""

    name: str
    ok: bool | None
    detail: str


class TargetCapability(BaseModel):
    kind: TargetKind
    location: str | None  # Docker host / kube context (None: the local default)
    available: bool
    error: str | None
    version: str | None
    runtimes: list[str]  # OCI runtimes the daemon offers
    cpus: float | None
    memory_mb: int | None


class PoolCapability(BaseModel):
    name: str
    target: TargetKind
    runtime: RuntimeKind
    launchable: bool
    free_slots: int
    checks: list[Check]
    blockers: list[str]


class FleetCapabilities(BaseModel):
    public_url_configured: bool
    launcher: bool = False  # started by the host launcher (local workers spec 3.6)
    targets: list[TargetCapability]
    pools: list[PoolCapability]


class LaunchRequest(BaseModel):
    # Exactly one of these is required (worker launch 3). The first is a
    # compare-and-set against desired_replicas that guards double submits; the
    # second opts out of it and accepts the duplicate risk.
    expected_desired_replicas: int | None = Field(default=None, ge=0)
    unconditional: bool = False


class LaunchResult(BaseModel):
    pool: Pool
    requested: bool  # always True on success: the reconciler starts it next pass
    desired_replicas: int


# -- Guided onboarding: templates (worker launch 3) ---------------------------------

TEMPLATE_DEFAULT_MAX_REPLICAS = 3
TEMPLATE_MAX_QUANTITY = 20


class NodeOption(BaseModel):
    id: str  # "local", or a configured Docker host
    label: str
    default: bool
    available: bool
    error: str | None
    version: str | None
    runtimes: list[str]
    cpus: float | None
    memory_mb: int | None
    shares_filesystem: bool  # host paths can be checked from this process


class ImageChoice(BaseModel):
    image: str
    capabilities: list[str]
    source: str  # "label" (on the node's daemon) or "config" (operator list)


class RuntimeImage(BaseModel):
    """An image the operator configured for a NanoClaw template, with what was
    measured about it on the node. `present` is None when it cannot be checked."""

    image: str
    source: str  # "config": the ARGUS_NANOCLAW_* setting named in `setting`
    setting: str
    present: bool | None
    detail: str


class Readiness(BaseModel):
    node: str
    ready: bool
    checks: list[Check]
    missing: list[str]  # what to fix, for every check that is not verified true
    images: list[ImageChoice]  # argus-worker only: the offered images
    # NanoClaw templates only: the Docker image of the runtime host, and the
    # NanoClaw agent image the host starts. Two different images; None if unset.
    host_image: RuntimeImage | None = None
    agent_image: RuntimeImage | None = None


class TemplateDefaults(BaseModel):
    name: str  # suggested, unique among existing pools
    quantity: int
    max_replicas: int
    capabilities: list[str]
    extra_hosts: list[str]


class WorkerTemplate(BaseModel):
    id: str
    name: str
    description: str
    runtime: RuntimeKind
    notes: list[str]  # security and behaviour the user should know
    # Set when using the template accepts a security risk: shown before submit and
    # to be acknowledged by the person choosing it.
    warning: str | None
    setup: list[str]  # what must exist on the node, always shown
    defaults: TemplateDefaults
    readiness: list[Readiness]  # one per node
    ready: bool  # ready on at least one node
    deprecation: Deprecation | None = None


class TemplateCatalog(BaseModel):
    public_url_configured: bool
    launcher: bool = False  # started by the host launcher (local workers spec 3.6)
    default_node: str
    nodes: list[NodeOption]
    templates: list[WorkerTemplate]
    pools: int  # how many pools exist (0: a fresh install)


class AdvancedOptions(BaseModel):
    """Admin-only overrides on top of a template's defaults."""

    capabilities: list[str] | None = None
    env: dict[str, str] | None = None
    extra_hosts: list[str] | None = None
    max_replicas: int | None = Field(default=None, ge=1, le=1000)


class CreateWorkerRequest(BaseModel):
    template: str = Field(min_length=1, max_length=40)
    node: str = Field(default="local", min_length=1, max_length=300)
    # Required: the pool name is the idempotency key, so a retry cannot create a
    # second pool. The catalog suggests a free one.
    name: str = Field(pattern=POOL_NAME_PATTERN)
    quantity: int = Field(default=1, ge=1, le=TEMPLATE_MAX_QUANTITY)
    image: str | None = Field(default=None, max_length=500)  # argus-worker only
    advanced: AdvancedOptions | None = None


class CreateWorkerResult(BaseModel):
    pool: Pool
    requested: int
    desired_replicas: int


class WorkspaceCleanupStatus(StrEnum):
    """Audit status of one instances-root entry (workspace-cleanup.spec.md 3.2)."""

    ELIGIBLE = "eligible"
    PRESERVED = "preserved"
    BLOCKED = "blocked"
    CLEANED = "cleaned"
    FAILED = "failed"


class WorkspaceCleanupEntry(BaseModel):
    root: str
    name: str  # the directory name; the instance id when it is one
    instance_id: str | None
    pool: str | None
    status: WorkspaceCleanupStatus
    reason: str  # a reason code, never free text
    attempts: int
    bytes_estimated: int | None
    bytes_freed: int | None
    archive_path: str | None
    error: str | None  # sanitized: exception class and errno name only
    terminal: bool  # a blocker past its attempt budget: only a manual run retries
    decision: str | None  # the path and the action an operator must take
    last_run_id: str
    first_seen_at: datetime
    updated_at: datetime
    cleaned_at: datetime | None


class WorkspaceCleanupPage(BaseModel):
    total: int
    items: list[WorkspaceCleanupEntry]


class WorkspaceCleanupRun(BaseModel):
    id: str
    trigger: str  # loop | manual | terminated
    actor: str
    dry_run: bool
    low_disk: bool
    status: str  # running | finished | failed | timed_out | interrupted
    started_at: datetime
    finished_at: datetime | None
    scanned: int
    eligible: int
    preserved: int
    blocked: int
    cleaned: int
    failed: int
    bytes_estimated: int
    # statvfs free-space delta around deletions: approximate, not `du`.
    bytes_freed: int
    free_before: int | None
    free_after: int | None
    archive_bytes: int | None  # held by the archive root when the run ended
    skipped: list[str]  # roots or pools skipped as a whole, with a reason code
    error: str | None


class WorkspaceCleanupSettings(BaseModel):
    enabled: bool
    dry_run: bool
    archive_root: str | None
    min_age_hours: int
    interval_s: float
    run_timeout_s: float
    max_instances: int
    max_archive_bytes: int
    prune_archives: bool
    max_attempts: int
    low_disk_bytes: int


class WorkspaceCleanupSummary(BaseModel):
    settings: WorkspaceCleanupSettings
    running: bool
    last_run: WorkspaceCleanupRun | None
    counts: dict[WorkspaceCleanupStatus, int]
    bytes_estimated: int  # over rows that are not cleaned yet
    bytes_freed: int  # over cleaned rows; approximate
    archive_bytes: int | None  # held by the archive root at the last run
    archive_over_cap: bool
    blocked_bytes: int  # held by directories that stay blocked or failed
    problems: list[WorkspaceCleanupEntry]  # latest blocked or failed rows


class WorkspaceCleanupRunRequest(BaseModel):
    dry_run: bool = True  # a real run needs dry_run=false and the admin scope
    wait_s: float = Field(default=5.0, ge=0, le=30)


# -- Storage usage telemetry (storage-usage.spec.md) ---------------------------

StorageScanStatus = Literal["complete", "partial", "error"]


class StorageFamilies(BaseModel):
    """Allocated bytes per cache family; every byte lands in exactly one family."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    venv: int = 0  # .venv and venv directories
    node_modules: int = 0
    git: int = 0  # .git directories
    cache: int = 0  # the other regenerable names (build output, tool caches)
    other: int = 0  # everything else: sources, worker state, logs


class StorageTaskUsage(BaseModel):
    task_id: str
    bytes: int
    families: StorageFamilies
    reclaim_estimate_bytes: int  # regenerable bytes; an estimate, never a free


class StorageWorkerUsage(BaseModel):
    worker: str  # the instance directory name (an instance id)
    bytes: int
    families: StorageFamilies
    reclaim_estimate_bytes: int
    tasks: list[StorageTaskUsage]  # largest first, at most the report limit
    tasks_total: int  # task workspaces found, including those not listed


class StorageRootUsage(BaseModel):
    """One scanned workspaces root, named by its pools, never by its path."""

    runtime: Literal["nanoclaw", "worker"]
    pools: list[str]
    status: StorageScanStatus | Literal["skipped"]
    # Fixed codes only: entry_limit, time_limit, depth_limit, permission_denied,
    # mount_boundary, remote_target, root_invalid, root_missing.
    reasons: list[str]
    bytes: int
    families: StorageFamilies
    reclaim_estimate_bytes: int
    shared_bytes: int  # multiply linked inodes, counted once in the totals
    unrecognized_bytes: int  # entries of the root that are not instance directories
    capacity_bytes: int | None
    available_bytes: int | None
    entries_scanned: int
    errors: int  # entries that could not be read
    workers: list[StorageWorkerUsage]  # largest first, at most the report limit
    workers_total: int


class StorageUsage(BaseModel):
    """The last storage scan. Measurement only: it never deletes anything, and its
    reclaim estimate is not what a cleanup frees (`cleanup_freed_bytes` is)."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    running: bool
    status: StorageScanStatus | Literal["never"]
    scanned_at: datetime | None
    duration_s: float | None
    age_s: float | None
    stale: bool  # never scanned, or older than stale_after_s
    stale_after_s: float
    max_entries: int
    max_seconds: float
    bytes: int
    reclaim_estimate_bytes: int
    available_bytes: int | None  # summed over distinct filesystems
    cleanup_freed_bytes: int  # actual frees recorded by workspace cleanup
    roots: list[StorageRootUsage]


class StorageScanRequest(BaseModel):
    wait_s: float = Field(default=5.0, ge=0, le=30)


# -- native task workspace TTL (task-workspace spec 3.8) ---------------------------

TASK_UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
WORKSPACE_RETENTION_BATCH = 200

WorkspaceRetentionKeep = Literal[
    "disabled", "not_terminal", "leased", "checkpoint_running", "not_expired"
]


class WorkspaceRetentionQuery(BaseModel):
    """Task ids a native worker found under its own `task-workspaces` directory."""

    task_ids: list[str] = Field(max_length=WORKSPACE_RETENTION_BATCH)

    @field_validator("task_ids")
    @classmethod
    def _uuids(cls, value: list[str]) -> list[str]:
        for task_id in value:
            if not re.match(TASK_UUID_PATTERN, task_id):
                raise ValueError("task ids must be canonical lowercase UUIDs")
        return list(dict.fromkeys(value))


class WorkspaceRetentionVerdict(BaseModel):
    """`expired`: the worker may remove the workspace once it proves it clean.
    `keep`: not yet (reason says why). `unknown`: not a task this worker ever
    leased, or not a task of this install; the worker leaves it alone.

    `caches_reclaimable` (task workspace spec 3.8.1), independent of the TTL: the
    task is terminal, unleased, no checkpoint step runs and the newest attempt of
    this worker's name finished its checkpoint step (`saved` or `nothing_to_save`),
    so the worker may regenerate-only caches it proves disposable."""

    task_id: str
    verdict: Literal["expired", "keep", "unknown"]
    reason: WorkspaceRetentionKeep | Literal["expired", "unknown_task"]
    # The task's project repository, for the worker's clean check (expired or
    # caches_reclaimable only).
    repository_url: str | None = None
    caches_reclaimable: bool = False


class WorkspaceRetentionVerdicts(BaseModel):
    retain_days: int  # 0: the TTL is off
    items: list[WorkspaceRetentionVerdict]


WorkspaceRetentionOutcome = Literal[
    "clean", "unpublished", "unreadable", "protected", "remove_failed"
]


class WorkspaceRetentionResult(BaseModel):
    task_id: str = Field(pattern=TASK_UUID_PATTERN)
    outcome: WorkspaceRetentionOutcome


class WorkspaceRetentionReport(BaseModel):
    """What a native worker did with each expired workspace."""

    items: list[WorkspaceRetentionResult] = Field(max_length=WORKSPACE_RETENTION_BATCH)


# -- native dependency and tool cache reclaim (task-workspace spec 3.8.1) ----------

CACHE_RECLAIM_MAX_PATHS = 64

WorkspaceCacheOutcome = Literal[
    "reclaimed", "dry_run", "kept", "unreadable", "remove_failed"
]
WorkspaceCacheSkip = Literal[
    "tracked",
    "not_ignored",
    "symlink",
    "mount",
    "credentials",
    "ambiguous",
    "unreadable",
]


class WorkspaceCacheResult(BaseModel):
    """What the worker did with one terminal task's caches. `paths` are relative to
    the workspace; `bytes` are the allocated bytes removed (or, on `dry_run`, that
    would be); `skipped` counts candidates it kept, by reason."""

    task_id: str = Field(pattern=TASK_UUID_PATTERN)
    outcome: WorkspaceCacheOutcome
    bytes: int = Field(default=0, ge=0)
    paths: list[str] = Field(default_factory=list, max_length=CACHE_RECLAIM_MAX_PATHS)
    skipped: dict[WorkspaceCacheSkip, int] = Field(default_factory=dict)


class WorkspaceCacheReport(BaseModel):
    items: list[WorkspaceCacheResult] = Field(max_length=WORKSPACE_RETENTION_BATCH)
