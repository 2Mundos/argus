"""Runtimes: *what* runs in the container and how it is wired to Argus (3.5)."""

from argus_core.fleet import Pool

from argus_api.fleet.targets import (
    INSTANCE_LABEL,
    MANAGED_LABEL,
    POOL_LABEL,
    RUNTIME_TMPFS,
    ContainerSpec,
    KubernetesPlacement,
    Mount,
    TargetError,
)

DEFAULT_DOCKER_SOCKET = "/var/run/docker.sock"
# What a built-in instance gets as ARGUS_URL: it never uses a URL.
BUILTIN_URL = "inprocess"
# Creating a new `worker` pool from scratch is host-launcher-only; once set up,
# the host worker supervisor reconciles desired_replicas for it
# (host-worker-supervisor.spec.md).
WORKER_LAUNCH_HOST_ONLY = "worker_launch_host_only"
WORKER_LAUNCH_HOST_ONLY_MESSAGE = (
    "worker pools must be initialized by the host launcher: run"
    " `argus worker setup` on the machine running Argus"
)


WORKER_DESCENDANT_LABEL = "argus.worker.instance"


def descendant_label(pool: Pool) -> str | None:
    """The label key under which a runtime's own child containers can be recognised."""
    return WORKER_DESCENDANT_LABEL if pool.runtime == "worker" else None


def agent_name(pool_name: str, instance_id: str, assigned: str | None = None) -> str:
    """Display name for an instance's agent."""
    return assigned if assigned else f"{pool_name}-{instance_id[:8]}"


def descendant_owner(pool: Pool, label_value: str) -> str | None:
    """Map a descendant's label value to the owning instance's id prefix (8 chars)."""
    if pool.runtime != "worker":
        return None
    v = label_value.strip()
    return v[:8] if v else None


def container_spec(
    pool: Pool,
    instance_id: str,
    bootstrap_tokens: list[str],
    argus_url: str,
    model_policy: str | None = None,
    *,
    worker_name: str | None = None,
    git_identity: tuple[str, str] | None = None,
) -> ContainerSpec:
    """Build the container for one instance.

    `plain`: the image reads ARGUS_* and speaks the Argus API itself.
    `worker`: never: the host launcher runs it (TargetError).
    `builtin`: the in-process orchestrator loop; its env names only who it is and
    how to register, and it reaches the app through an ASGI transport
    (builtin-orchestrator spec 3.2).
    """
    _ = model_policy, worker_name, git_identity
    if pool.runtime == "builtin":
        return ContainerSpec(
            instance_id=instance_id,
            image=pool.image,
            env={
                "ARGUS_URL": BUILTIN_URL,
                "ARGUS_BOOTSTRAP_TOKENS": ",".join(bootstrap_tokens),
                "ARGUS_INSTANCE_ID": instance_id,
                "ARGUS_POOL": pool.name,
                "ARGUS_AGENT_ROLE": "orchestrator",
            },
            labels={
                MANAGED_LABEL: "true",
                POOL_LABEL: pool.name,
                INSTANCE_LABEL: instance_id,
            },
        )
    env = {
        **pool.env,
        "ARGUS_URL": argus_url,
        "ARGUS_BOOTSTRAP_TOKENS": ",".join(bootstrap_tokens),
        "ARGUS_INSTANCE_ID": instance_id,
        "ARGUS_POOL": pool.name,
        # The host's persona and MCP wiring depend on it (internal orchestrator 3.1).
        **(
            {"ARGUS_AGENT_ROLE": "orchestrator"}
            if pool.system == "orchestrator"
            else {}
        ),
        "ARGUS_CAPABILITIES": ",".join(pool.capabilities),
    }
    mounts: list[Mount] = []
    user: str | None = None
    group_add: list[str] = []
    tmpfs = dict(RUNTIME_TMPFS)
    pids_limit = 2048
    ports: dict[str, tuple[str, int | None]] = {}
    if pool.runtime == "worker":
        raise TargetError(WORKER_LAUNCH_HOST_ONLY_MESSAGE)
    if pool.runtime != "plain":
        raise TargetError(f"runtime {pool.runtime!r} is not supported")
    return ContainerSpec(
        instance_id=instance_id,
        image=pool.image,
        env=env,
        labels={
            MANAGED_LABEL: "true",
            POOL_LABEL: pool.name,
            INSTANCE_LABEL: instance_id,
        },
        cpus=pool.cpus,
        memory_mb=pool.memory_mb,
        network=pool.docker.network,
        extra_networks=list(pool.docker.extra_networks),
        extra_hosts=pool.docker.extra_hosts,
        ports=ports,
        mounts=mounts,
        user=user,
        group_add=group_add,
        runtime=pool.docker.runtime,
        tmpfs=tmpfs,
        pids_limit=pids_limit,
        allow_mutable_images=pool.allow_mutable_images,
        kubernetes=(
            KubernetesPlacement(
                namespace=pool.kubernetes.namespace,
                service_account=pool.kubernetes.service_account,
                image_pull_secrets=list(pool.kubernetes.image_pull_secrets),
                node_selector=dict(pool.kubernetes.node_selector),
            )
            if pool.target == "kubernetes" and pool.kubernetes
            else None
        ),
    )


def target_location(pool: Pool) -> tuple[str | None, str | None]:
    """(host/context, namespace) that select this pool's target client."""
    if pool.target == "inprocess":
        return None, None
    if pool.target == "kubernetes" and pool.kubernetes:
        return pool.kubernetes.context, pool.kubernetes.namespace
    return pool.docker.host, None
