"""Targets: *where* containers run (worker lifecycle 3.5).

Every call may fail or hang; callers treat failures as "unknown", never as
confirmation. Containers are named `argus-<instance id>`, which makes `start`
idempotent: a retried or ambiguous start finds the container instead of
creating a second one.
"""

import asyncio
import builtins
import contextlib
import json
import logging
import os
import platform
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

# Deadlines (worker lifecycle 3.5). Both values are proposed by the spec, not
# measured in this deployment.
PROVIDER_OP_TIMEOUT_S = 30.0  # list, logs, image checks, probes, mount sources
START_TIMEOUT_S = 120.0  # Target.start; stop gets its grace on top of the ordinary one

log = logging.getLogger(__name__)

MANAGED_LABEL = "argus.managed"
POOL_LABEL = "argus.pool"
INSTANCE_LABEL = "argus.instance_id"

# Default hardening for every container Argus starts (worker lifecycle 3.8).
RUNTIME_TMPFS: dict[str, str] = {
    "/tmp": "rw,nosuid,nodev,size=64m",  # noqa: S108 — container scratch, not host temp
    "/var/tmp": "rw,nosuid,nodev,size=16m",  # noqa: S108
    "/run": "rw,nosuid,nodev,size=16m",
}
# Sandboxed NanoClaw runs an inner dockerd on a read-only root; give it scratch.
SANDBOX_TMPFS: dict[str, str] = {
    **RUNTIME_TMPFS,
    "/var/lib/docker": "rw,nosuid,nodev,size=2g",
    "/var/log": "rw,nosuid,nodev,size=64m",
    "/var/run": "rw,nosuid,nodev,size=16m",
}


class TargetError(Exception):
    """The provider could not be reached or refused the call."""


def container_name(instance_id: str) -> str:
    return f"argus-{instance_id}"


# `deploy/argus` puts it on the Argus container it starts.
LAUNCHER_LABEL = "io.argus.launcher"
# ContainerSpec.ports host address: the default bridge gateway of the daemon.
HOST_GATEWAY = "host-gateway"


@dataclass(frozen=True)
class Mount:
    host: str
    container: str
    mode: Literal["ro", "rw"] = "rw"
    # `uid:gid`: create the host directory with this owner before starting.
    # Docker would otherwise create a missing source as root.
    create_owner: str | None = None


@dataclass(frozen=True)
class KubernetesPlacement:
    namespace: str
    service_account: str | None = None
    image_pull_secrets: list[str] = field(default_factory=list)
    node_selector: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ContainerSpec:
    instance_id: str
    image: str
    env: dict[str, str]
    labels: dict[str, str]
    cpus: float | None = None
    memory_mb: int | None = None
    network: str | None = None
    # Docker target: further networks the container joins after it is created.
    extra_networks: list[str] = field(default_factory=list)
    extra_hosts: list[str] = field(default_factory=list)
    # Published ports, Docker target only: "<port>/tcp" -> (host address, host port).
    # Host address HOST_GATEWAY means the daemon's default bridge gateway (what
    # containers resolve host.docker.internal:host-gateway to); host port None lets
    # Docker pick a free one.
    ports: dict[str, tuple[str, int | None]] = field(default_factory=dict)
    mounts: list[Mount] = field(default_factory=list)
    user: str | None = None
    group_add: list[str] = field(default_factory=list)
    runtime: str | None = None  # OCI runtime (Docker target), e.g. sysbox-runc
    # Hardening applied on every Docker start (and mirrored on Kubernetes pods).
    cap_drop: list[str] = field(default_factory=lambda: ["ALL"])
    security_opt: list[str] = field(default_factory=lambda: ["no-new-privileges:true"])
    read_only: bool = True
    pids_limit: int | None = 2048
    tmpfs: dict[str, str] = field(default_factory=lambda: dict(RUNTIME_TMPFS))
    # Tag-only images: pull only when absent and the pool opted in.
    allow_mutable_images: bool = False
    kubernetes: KubernetesPlacement | None = None

    @property
    def name(self) -> str:
        return container_name(self.instance_id)


Status = Literal["created", "running", "exited"]
_STATUS: dict[str, Status] = {
    "created": "created",
    "running": "running",
    "paused": "running",
    "restarting": "running",
}


@dataclass(frozen=True)
class ProviderInstance:
    instance_id: str
    ref: str
    status: Status
    exit_code: int | None = None
    image_digest: str | None = None  # the image the container actually runs


@dataclass(frozen=True)
class LabeledContainer:
    ref: str
    value: str  # the value of the label that was asked for
    running: bool
    paused: bool = False
    container_id: str | None = None  # the engine's full id (its cgroup name)


@dataclass(frozen=True)
class MountSource:
    container: str
    source: str  # host path of a bind mount or volume
    running: bool
    container_id: str = ""
    destination: str = ""
    bind: bool = False  # a bind mount, not a volume
    writable: bool = False
    launcher: bool = False  # the host launcher created the container


@dataclass(frozen=True)
class TargetInfo:
    """What a probe of the target measured."""

    version: str | None = None
    runtimes: list[str] = field(default_factory=list)
    cpus: float | None = None
    memory_mb: int | None = None
    # True only if the daemon provably uses this process's filesystem (a local
    # unix socket, Docker Desktop included; not a remote tcp/ssh daemon): then host
    # paths can be checked.
    shares_filesystem: bool = False


@dataclass(frozen=True)
class LabeledImage:
    tag: str
    labels: dict[str, str]


class Target(Protocol):
    async def probe(self) -> TargetInfo:
        """Read-only reachability check; raises TargetError when unreachable."""
        ...

    async def image_present(self, image: str) -> bool | None:
        """Whether the image is already on the target; None: cannot tell."""
        ...

    async def labeled_images(self, key: str) -> builtins.list[LabeledImage]:
        """Installed images carrying label `key` (one entry per tag)."""
        ...

    async def read_image_file(self, image: str, path: str) -> str | None:
        """`path` inside `image`, printed by a throwaway container that never pulls
        and has no network; "" when the file is not in it. None: cannot tell (the
        image is not on the target, or the target cannot run one)."""
        ...

    async def start(self, spec: ContainerSpec) -> str: ...
    async def stop(self, ref: str, *, grace: timedelta) -> None: ...
    async def list(self, labels: Mapping[str, str]) -> list[ProviderInstance]: ...
    async def list_by_label(self, key: str) -> builtins.list[LabeledContainer]:
        """Every container (any state) carrying the label `key`, with its value."""
        ...

    async def pause(self, ref: str) -> None:
        """Freeze the container (`docker pause`); raises TargetError."""
        ...

    async def unpause(self, ref: str) -> None: ...

    async def logs(self, ref: str, *, tail: int) -> str: ...


class DockerTarget:
    """The Docker Engine API, local or remote (`unix://`, `ssh://`, `tcp://`).

    docker-py is synchronous, so every call runs in a worker thread.
    """

    def __init__(self, host: str | None = None) -> None:
        self.host = host
        self._client = None

    def _docker(self):
        import docker

        if self._client is None:
            if self.host is None:
                self._client = docker.from_env()
            else:
                self._client = docker.DockerClient(
                    base_url=self.host, use_ssh_client=self.host.startswith("ssh://")
                )
        return self._client

    async def start(self, spec: ContainerSpec) -> str:
        return await self._call(self._start, spec, deadline=START_TIMEOUT_S)

    async def stop(self, ref: str, *, grace: timedelta) -> None:
        await self._call(
            self._stop,
            ref,
            int(grace.total_seconds()),
            deadline=grace.total_seconds() + PROVIDER_OP_TIMEOUT_S,
        )

    async def list(self, labels: Mapping[str, str]) -> list[ProviderInstance]:
        return await self._call(
            self._list, dict(labels), deadline=PROVIDER_OP_TIMEOUT_S
        )

    async def list_by_label(self, key: str) -> builtins.list[LabeledContainer]:
        return await self._call(
            self._list_by_label, key, deadline=PROVIDER_OP_TIMEOUT_S
        )

    async def logs(self, ref: str, *, tail: int) -> str:
        return await self._call(self._logs, ref, tail, deadline=PROVIDER_OP_TIMEOUT_S)

    async def pause(self, ref: str) -> None:
        await self._call(self._pause, ref, True, deadline=PROVIDER_OP_TIMEOUT_S)

    async def unpause(self, ref: str) -> None:
        await self._call(self._pause, ref, False, deadline=PROVIDER_OP_TIMEOUT_S)

    def _pause(self, ref: str, freeze: bool) -> None:
        from docker.errors import NotFound

        try:
            container = self._docker().containers.get(ref)
            if freeze:
                container.pause()
            else:
                container.unpause()
        except NotFound:
            return

    async def probe(self) -> TargetInfo:
        return await self._call(self._probe, deadline=PROVIDER_OP_TIMEOUT_S)

    async def mount_sources(self) -> builtins.list[MountSource]:
        """Host paths mounted by every container (any state); raises TargetError."""
        return await self._call(self._mount_sources, deadline=PROVIDER_OP_TIMEOUT_S)

    async def image_present(self, image: str) -> bool | None:
        return await self._call(
            self._image_present, image, deadline=PROVIDER_OP_TIMEOUT_S
        )

    async def labeled_images(self, key: str) -> builtins.list[LabeledImage]:
        return await self._call(
            self._labeled_images, key, deadline=PROVIDER_OP_TIMEOUT_S
        )

    async def read_image_file(self, image: str, path: str) -> str | None:
        return await self._call(
            self._read_image_file, image, path, deadline=PROVIDER_OP_TIMEOUT_S
        )

    def _read_image_file(self, image: str, path: str) -> str | None:
        from docker.errors import ContainerError, ImageNotFound

        client = self._docker()
        try:
            client.images.get(image)  # `containers.run` would pull a missing one
        except ImageNotFound:
            return None
        try:
            out = client.containers.run(
                image,
                [path],
                entrypoint="cat",
                network_mode="none",
                remove=True,
                stdout=True,
                stderr=False,
            )
        except ContainerError:  # `cat` failed: the file is not in the image
            return ""
        return out.decode("utf-8", "replace") if isinstance(out, bytes) else ""

    def _labeled_images(self, key: str) -> builtins.list[LabeledImage]:
        found = self._docker().images.list(filters={"label": [key]})
        return [
            LabeledImage(tag, dict(img.labels or {}))
            for img in found
            for tag in img.tags
        ]

    def _probe(self) -> TargetInfo:
        client = self._docker()
        client.ping()
        info = client.info()
        # Docker Desktop on macOS runs the daemon in a VM with its own paths (the
        # socket sits under $HOME there), so only the WSL 2 flavour shares this filesystem.
        desktop = "desktop" in str(info.get("OperatingSystem", "")).lower()
        return TargetInfo(
            shares_filesystem=self._local_unix_daemon()
            and (not desktop or platform.system() == "Linux"),
            version=info.get("ServerVersion"),
            runtimes=sorted(info.get("Runtimes") or {}),
            cpus=info.get("NCPU"),
            memory_mb=(info.get("MemTotal") or 0) // (1024 * 1024) or None,
        )

    def _image_present(self, image: str) -> bool:
        from docker.errors import ImageNotFound

        try:
            self._docker().images.get(image)
        except ImageNotFound:
            return False
        return True

    async def _call(self, fn, *args, deadline: float):
        from docker.errors import DockerException

        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args), deadline)
        except (
            TimeoutError
        ) as exc:  # the worker thread cannot be cancelled and finishes alone
            raise TargetError(f"docker call timed out after {deadline:g} s") from exc
        except (DockerException, OSError) as exc:
            raise TargetError(str(exc)[:500]) from exc

    def _start(self, spec: ContainerSpec) -> str:
        from docker.errors import APIError, NotFound

        client = self._docker()
        try:
            existing = client.containers.get(spec.name)
        except NotFound:
            existing = None
        # Resolve every extra network first: an unknown name fails the start before
        # anything is created or started.
        extra = self._resolve_networks(client, spec.extra_networks)
        if existing is not None:  # a retried or ambiguous start: never a second one
            if existing.status == "created":
                self._connect_networks(existing, extra)
                existing.start()
            return spec.name
        self._ensure_image(client, spec)
        for m in spec.mounts:
            if m.create_owner:
                self._prepare_dir(client, spec.image, m)
        try:
            container = client.containers.run(
                spec.image,
                name=spec.name,
                detach=True,
                environment=spec.env,
                labels=spec.labels,
                network=spec.network,
                extra_hosts=_extra_hosts(spec.extra_hosts),
                ports=self._ports(client, spec.ports),
                nano_cpus=int(spec.cpus * 1e9) if spec.cpus else None,
                mem_limit=f"{spec.memory_mb}m" if spec.memory_mb else None,
                volumes={
                    m.host: {"bind": m.container, "mode": m.mode} for m in spec.mounts
                }
                or None,
                user=spec.user,
                group_add=spec.group_add or None,
                runtime=spec.runtime,
                cap_drop=list(spec.cap_drop) or None,
                security_opt=list(spec.security_opt) or None,
                read_only=spec.read_only,
                pids_limit=spec.pids_limit,
                tmpfs=dict(spec.tmpfs) or None,
            )
        except APIError as exc:
            if exc.status_code != 409:  # 409: created concurrently under our name
                raise
            return spec.name
        try:
            self._connect_networks(container, extra)
        except BaseException:
            # Never leave a half-configured container running.
            with contextlib.suppress(Exception):
                container.remove(force=True)
            raise
        return spec.name

    @staticmethod
    def _resolve_networks(client: Any, names: builtins.list[str]) -> builtins.list[Any]:
        from docker.errors import NotFound

        networks = []
        for name in names:
            try:
                networks.append(client.networks.get(name))
            except NotFound as exc:
                raise TargetError(
                    f"docker network {name!r} (docker.extra_networks) does not exist"
                ) from exc
        return networks

    @staticmethod
    def _connect_networks(container: Any, networks: builtins.list[Any]) -> None:
        """Attach the container to each network; already attached is fine."""
        from docker.errors import APIError

        for network in networks:
            try:
                network.connect(container)
            except APIError as exc:
                if "already exists" not in str(exc).lower():
                    raise

    @staticmethod
    def _ensure_image(client: Any, spec: ContainerSpec) -> None:
        """Use a local image when present; never silently re-pull a mutable tag.

        Digested references (`@sha256:…`) may be pulled when missing. A tag-only
        image that is absent is refused unless `allow_mutable_images` is set.
        """
        from docker.errors import ImageNotFound

        try:
            client.images.get(spec.image)
            return
        except ImageNotFound:
            pass
        digested = "@sha256:" in spec.image
        if not digested and not spec.allow_mutable_images:
            raise TargetError(
                f"image {spec.image!r} is not present locally and has no digest;"
                " refuse to pull a mutable tag (set allow_mutable_images on the pool"
                " to opt in)"
            )
        client.images.pull(spec.image)

    def _ports(
        self, client: Any, ports: dict[str, tuple[str, int | None]]
    ) -> dict[str, tuple[str, int | None]] | None:
        """Docker `ports` for the spec, with HOST_GATEWAY resolved to the default
        bridge's gateway: published there, a port is reachable from containers on
        that bridge (as host.docker.internal) but not from the LAN."""
        if not ports:
            return None
        gateway: str | None = None
        out: dict[str, tuple[str, int | None]] = {}
        for cport, (addr, hport) in ports.items():
            if addr == HOST_GATEWAY:
                if gateway is None:
                    gateway = _bridge_gateway(client)
                if not gateway:
                    # No default bridge: the agent containers NanoClaw starts there
                    # could not run either. Fail the start loudly (pool last_error).
                    raise TargetError(
                        f"cannot publish {cport}: the daemon's default bridge network"
                        " has no IPv4 gateway"
                    )
                addr = gateway
            out[cport] = (addr, hport)
        return out

    def _prepare_dir(self, client: Any, image: str, mount: Mount) -> None:
        """Create a bind-mount source owned by the instance user.

        Prefer host-side mkdir/chown when this process shares the daemon's
        filesystem (local unix socket) and may write there. Otherwise (a remote
        daemon, or an unprivileged process such as the launcher's container) run
        a one-shot container that mounts only the parent directory and invokes
        mkdir/chown as argv (no shell).
        """
        if not mount.create_owner:
            return
        if self._local_unix_daemon():
            try:
                self._prepare_dir_on_host(mount)
                return
            except PermissionError:
                pass
        self._prepare_dir_remote(client, image, mount)

    def _local_unix_daemon(self) -> bool:
        effective = self.host or os.environ.get("DOCKER_HOST")
        return effective is None or effective.startswith("unix://")

    @staticmethod
    def _prepare_dir_on_host(mount: Mount) -> None:
        owner = mount.create_owner
        if owner is None:
            return
        path = Path(mount.host)
        path.mkdir(parents=True, exist_ok=True)
        uid_s, gid_s = owner.split(":", 1)
        os.chown(path, int(uid_s), int(gid_s))

    @staticmethod
    def _prepare_dir_remote(client: Any, image: str, mount: Mount) -> None:
        parent = str(Path(mount.host).parent)
        volumes = {parent: {"bind": parent, "mode": "rw"}}
        # Root is still required for chown across uids; drop every capability
        # except the two mkdir/chown need, no network, no new privileges.
        common = {
            "user": "0:0",
            "volumes": volumes,
            "remove": True,
            "network_mode": "none",
            "cap_drop": ["ALL"],
            "cap_add": ["CHOWN", "DAC_OVERRIDE", "FOWNER"],
            "security_opt": ["no-new-privileges:true"],
            "read_only": True,
            "tmpfs": {"/tmp": "rw,nosuid,nodev,size=1m"},  # noqa: S108
        }
        client.containers.run(
            image, entrypoint=["/bin/mkdir", "-p", mount.host], **common
        )
        client.containers.run(
            image,
            entrypoint=["/bin/chown", mount.create_owner, mount.host],
            **common,
        )

    def _stop(self, ref: str, grace: int) -> None:
        from docker.errors import NotFound

        try:
            container = self._docker().containers.get(ref)
        except NotFound:
            return
        try:
            container.stop(timeout=grace)
            container.remove(force=True)
        except NotFound:
            return

    def _list(self, labels: dict[str, str]) -> builtins.list[ProviderInstance]:
        filters = {"label": [f"{k}={v}" for k, v in labels.items()]}
        result = []
        for c in self._docker().containers.list(all=True, filters=filters):
            instance_id = c.labels.get(INSTANCE_LABEL)
            if not instance_id:
                continue
            status: Status = _STATUS.get(c.status, "exited")
            exit_code = (
                c.attrs.get("State", {}).get("ExitCode") if status == "exited" else None
            )
            result.append(
                ProviderInstance(
                    instance_id, c.name, status, exit_code, c.attrs.get("Image")
                )
            )
        return result

    def _list_by_label(self, key: str) -> builtins.list[LabeledContainer]:
        found = self._docker().containers.list(all=True, filters={"label": [key]})
        return [
            LabeledContainer(
                c.name,
                c.labels[key],
                c.status in ("running", "paused", "restarting"),
                c.status == "paused",
                c.id,
            )
            for c in found
            if key in c.labels
        ]

    def _mount_sources(self) -> builtins.list[MountSource]:
        return [
            MountSource(
                c.name,
                m["Source"],
                c.status in ("running", "paused", "restarting"),
                container_id=c.id or "",
                destination=m.get("Destination") or "",
                bind=m.get("Type") == "bind",
                writable=m.get("RW") is True,
                launcher=c.labels.get(LAUNCHER_LABEL) == "1",
            )
            for c in self._docker().containers.list(all=True)
            for m in c.attrs.get("Mounts") or []
            if m.get("Source")
        ]

    def _logs(self, ref: str, tail: int) -> str:
        from docker.errors import NotFound

        try:
            raw = self._docker().containers.get(ref).logs(tail=tail, timestamps=True)
        except NotFound:
            return ""
        return raw.decode(errors="replace")


def _bridge_gateway(client: Any) -> str:
    """IPv4 gateway of the daemon's default `bridge` network (docker0), or ""."""
    from docker.errors import NotFound

    try:
        net = client.networks.get("bridge")
    except NotFound:
        return ""
    for cfg in (net.attrs.get("IPAM") or {}).get("Config") or []:
        gw = (cfg or {}).get("Gateway") or ""
        if gw and ":" not in gw:
            return gw
    return ""


def _extra_hosts(entries: list[str]) -> dict[str, str] | None:
    hosts = dict(e.split(":", 1) for e in entries if ":" in e)
    return hosts or None


class KubernetesTarget:
    """One Pod per instance, in one namespace of one cluster.

    The client is built from an explicit kubeconfig context (or in-cluster
    config) and never mutates global kubeconfig state. Pods never restart on
    their own (`restartPolicy: Never`): replacing an instance is the
    reconciler's decision. A pod that is being deleted still lists as running
    until it is actually gone, so deletion is never mistaken for confirmation.
    """

    def __init__(self, context: str, namespace: str, api: Any = None) -> None:
        self.context = context
        self.namespace = namespace
        self._api_obj = api

    def _api(self) -> Any:
        if self._api_obj is None:
            from kubernetes import client, config

            if self.context == "in-cluster":
                config.load_incluster_config()
                api_client = client.ApiClient()
            else:
                api_client = config.new_client_from_config(context=self.context)
            self._api_obj = client.CoreV1Api(api_client)
        return self._api_obj

    async def _call(self, fn: Any, *args: Any, deadline: float, **kwargs: Any) -> Any:
        from kubernetes.client.exceptions import ApiException
        from kubernetes.config.config_exception import ConfigException

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, *args, **kwargs), deadline
            )
        except (
            TimeoutError
        ) as exc:  # the worker thread cannot be cancelled and finishes alone
            raise TargetError(
                f"kubernetes call timed out after {deadline:g} s"
            ) from exc
        except ApiException as exc:
            raise _KubeError(
                exc.status or 0, f"{exc.status} {exc.reason}: {_body(exc)}"
            ) from exc
        except (ConfigException, OSError) as exc:
            raise TargetError(f"kubernetes: {str(exc)[:300]}") from exc

    async def start(self, spec: ContainerSpec) -> str:
        pod = pod_manifest(spec, self.namespace)
        try:
            await self._call(
                self._api().create_namespaced_pod,
                self.namespace,
                pod,
                deadline=START_TIMEOUT_S,
            )
        except _KubeError as exc:
            if exc.status != 409:  # 409: created by an earlier, ambiguous attempt
                raise TargetError(str(exc)) from exc
        return pod["metadata"]["name"]

    async def stop(self, ref: str, *, grace: timedelta) -> None:
        try:
            await self._call(
                self._api().delete_namespaced_pod,
                ref,
                self.namespace,
                deadline=grace.total_seconds() + PROVIDER_OP_TIMEOUT_S,
                grace_period_seconds=int(grace.total_seconds()),
            )
        except _KubeError as exc:
            if exc.status != 404:
                raise TargetError(str(exc)) from exc

    async def list(self, labels: Mapping[str, str]) -> builtins.list[ProviderInstance]:
        selector = ",".join(f"{k}={v}" for k, v in labels.items())
        pods = await self._list_pods(selector)
        return [
            ProviderInstance(
                p.metadata.labels[INSTANCE_LABEL],
                p.metadata.name,
                *pod_status(p),
                image_digest=pod_image_id(p),
            )
            for p in pods
            if INSTANCE_LABEL in (p.metadata.labels or {})
        ]

    async def list_by_label(self, key: str) -> builtins.list[LabeledContainer]:
        pods = await self._list_pods(key)
        return [
            LabeledContainer(
                p.metadata.name, p.metadata.labels[key], pod_status(p)[0] != "exited"
            )
            for p in pods
            if key in (p.metadata.labels or {})
        ]

    async def pause(self, ref: str) -> None:
        raise TargetError("pausing is not supported on Kubernetes")

    async def unpause(self, ref: str) -> None:
        raise TargetError("pausing is not supported on Kubernetes")

    async def probe(self) -> TargetInfo:
        try:
            await self._call(
                self._api().list_namespaced_pod,
                self.namespace,
                limit=1,
                deadline=PROVIDER_OP_TIMEOUT_S,
            )
        except _KubeError as exc:
            raise TargetError(str(exc)) from exc
        return TargetInfo()

    async def image_present(self, image: str) -> bool | None:
        return None  # nodes pull on demand; the cluster's cache is not visible

    async def labeled_images(self, key: str) -> builtins.list[LabeledImage]:
        return []

    async def read_image_file(self, image: str, path: str) -> str | None:
        return None  # no throwaway pod just to read a file

    async def _list_pods(self, selector: str) -> Any:
        try:
            result = await self._call(
                self._api().list_namespaced_pod,
                self.namespace,
                label_selector=selector,
                deadline=PROVIDER_OP_TIMEOUT_S,
            )
        except _KubeError as exc:
            raise TargetError(str(exc)) from exc
        return result.items

    async def logs(self, ref: str, *, tail: int) -> str:
        try:
            # The client's own str deserialization mangles the bytes body
            # ("b'...'"), so read the raw response.
            resp = await self._call(
                self._api().read_namespaced_pod_log,
                ref,
                self.namespace,
                tail_lines=tail,
                timestamps=True,
                _preload_content=False,
                deadline=PROVIDER_OP_TIMEOUT_S,
            )
            return bytes(resp.data).decode(errors="replace")
        except _KubeError as exc:
            if exc.status == 404:
                return ""
            if exc.status == 400:  # not started yet: say why instead of failing
                return await self._why_not_started(ref)
            raise TargetError(str(exc)) from exc

    async def _why_not_started(self, ref: str) -> str:
        try:
            pod = await self._call(
                self._api().read_namespaced_pod,
                ref,
                self.namespace,
                deadline=PROVIDER_OP_TIMEOUT_S,
            )
        except _KubeError:
            return ""
        return describe_waiting(pod)


class _KubeError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _body(exc: Any) -> str:
    try:
        return str(json.loads(exc.body).get("message", exc.body))[:300]
    except (ValueError, TypeError, AttributeError):
        return str(exc.body)[:300]


def pod_manifest(spec: ContainerSpec, namespace: str) -> dict[str, Any]:
    k = spec.kubernetes or KubernetesPlacement(namespace)
    resources: dict[str, dict[str, str]] = {}
    if spec.cpus:
        resources.setdefault("limits", {})["cpu"] = f"{int(spec.cpus * 1000)}m"
    if spec.memory_mb:
        resources.setdefault("limits", {})["memory"] = f"{spec.memory_mb}Mi"
    if "limits" in resources:  # requests = limits: a predictable QoS class
        resources["requests"] = dict(resources["limits"])
    security: dict[str, Any] = {
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": spec.read_only,
        "capabilities": {"drop": list(spec.cap_drop) or ["ALL"]},
    }
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        # Workers talk to Argus, not to the cluster API.
        "automountServiceAccountToken": False,
        "securityContext": {
            "runAsNonRoot": True,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": "worker",
                "image": spec.image,
                "env": [{"name": n, "value": v} for n, v in spec.env.items()],
                "securityContext": security,
                **({"resources": resources} if resources else {}),
            }
        ],
    }
    if k.service_account:
        pod_spec["serviceAccountName"] = k.service_account
    if k.image_pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": n} for n in k.image_pull_secrets]
    if k.node_selector:
        pod_spec["nodeSelector"] = dict(k.node_selector)
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": spec.name,
            "namespace": namespace,
            "labels": dict(spec.labels),
        },
        "spec": pod_spec,
    }


def pod_status(pod: Any) -> tuple[Status, int | None]:
    """Map a Pod to the provider status the reconciler understands.

    Pending is `created`; Running (including a pod being deleted, which is not
    gone yet) is `running`; only Succeeded/Failed is `exited`.
    """
    phase = (pod.status.phase if pod.status else None) or "Unknown"
    if phase == "Pending":
        return "created", None
    if phase in ("Succeeded", "Failed"):
        code: int | None = 0 if phase == "Succeeded" else 1
        for cs in pod.status.container_statuses or []:
            term = cs.state.terminated if cs.state else None
            if term is not None:
                code = term.exit_code
                break
        return "exited", code
    return "running", None


def pod_image_id(pod: Any) -> str | None:
    """The image digest the kubelet resolved for the worker container, if any."""
    for cs in (pod.status.container_statuses if pod.status else None) or []:
        if image_id := getattr(cs, "image_id", None):
            return image_id
    return None


def describe_waiting(pod: Any) -> str:
    """Why a pod has no logs yet: the container's waiting reason, or its phase."""
    for cs in (pod.status.container_statuses or []) if pod.status else []:
        waiting = cs.state.waiting if cs.state else None
        if waiting is not None:
            return f"waiting: {waiting.reason}: {waiting.message or ''}".strip()
    for cond in (pod.status.conditions or []) if pod.status else []:
        if cond.status == "False" and cond.message:
            return f"{cond.type}: {cond.reason}: {cond.message}"
    return f"phase: {pod.status.phase if pod.status else 'unknown'}"


# -- in-process ------------------------------------------------------------------

INPROCESS_LOG_LINES = 500


class InProcessHandle:
    """What a loop the in-process target runs gets: its env, a bounded log ring,
    and the stop request (builtin-orchestrator spec 3.2)."""

    def __init__(self, spec: ContainerSpec) -> None:
        self.spec = spec
        self.env = dict(spec.env)
        self.stopping = asyncio.Event()
        self._log: deque[str] = deque(maxlen=INPROCESS_LOG_LINES)

    def log(self, line: str) -> None:
        self._log.append(line)

    def tail(self, n: int) -> list[str]:
        return list(self._log)[-n:] if n > 0 else []


InProcessRunner = Callable[[InProcessHandle], Awaitable[None]]


@dataclass
class _Loop:
    handle: InProcessHandle
    task: asyncio.Task[None]


class InProcessTarget:
    """Asyncio tasks in this process, one per instance; for the built-in
    orchestrator only (builtin-orchestrator spec 3.2). There are no images, no
    descendants and nothing to pause. After a restart the table is empty, so the
    reconciler sees the loop gone and replaces the instance."""

    def __init__(self, runner: InProcessRunner) -> None:
        self._runner = runner
        self._loops: dict[str, _Loop] = {}
        self._closed = False  # app shutdown: no new loop may start

    @staticmethod
    def ref(instance_id: str) -> str:
        return f"inprocess:{instance_id}"

    async def start(self, spec: ContainerSpec) -> str:
        if self._closed:
            raise TargetError("Argus is stopping")
        if spec.instance_id not in self._loops:  # a retried start finds the loop
            handle = InProcessHandle(spec)
            task = asyncio.create_task(
                self._run(handle), name=self.ref(spec.instance_id)
            )
            self._loops[spec.instance_id] = _Loop(handle, task)
        return self.ref(spec.instance_id)

    async def _run(self, handle: InProcessHandle) -> None:
        try:
            await self._runner(handle)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Type and message only: never a credential, prompt or tool result.
            handle.log(f"error: crashed ({type(exc).__name__}: {exc})")
            log.warning(
                "in-process loop %s crashed: %s: %s",
                handle.spec.instance_id,
                type(exc).__name__,
                exc,
            )
            raise

    async def stop(self, ref: str, *, grace: timedelta) -> None:
        instance_id = ref.removeprefix("inprocess:")
        loop = self._loops.get(instance_id)
        if loop is None:
            return
        loop.handle.stopping.set()
        if not loop.task.done():
            done, _ = await asyncio.wait({loop.task}, timeout=grace.total_seconds())
            if not done:
                loop.task.cancel()
                await asyncio.wait({loop.task})
        self._loops.pop(instance_id, None)

    async def stop_all(self, grace: timedelta) -> None:
        """App shutdown: every loop through the same stop path, at once. The
        reconciler still runs meanwhile, so no loop may start after this."""
        self._closed = True
        await asyncio.gather(
            *(self.stop(self.ref(i), grace=grace) for i in list(self._loops))
        )

    async def list(self, labels: Mapping[str, str]) -> builtins.list[ProviderInstance]:
        found = []
        for instance_id, loop in self._loops.items():
            if any(loop.handle.spec.labels.get(k) != v for k, v in labels.items()):
                continue
            if not loop.task.done():
                found.append(
                    ProviderInstance(instance_id, self.ref(instance_id), "running")
                )
                continue
            failed = loop.task.cancelled() or loop.task.exception() is not None
            found.append(
                ProviderInstance(
                    instance_id,
                    self.ref(instance_id),
                    "exited",
                    exit_code=1 if failed else 0,
                )
            )
        return found

    async def list_by_label(self, key: str) -> builtins.list[LabeledContainer]:
        return []

    async def logs(self, ref: str, *, tail: int) -> str:
        loop = self._loops.get(ref.removeprefix("inprocess:"))
        return "\n".join(loop.handle.tail(tail)) if loop else ""

    async def pause(self, ref: str) -> None:
        raise TargetError("in-process instances cannot be paused")

    async def unpause(self, ref: str) -> None:
        raise TargetError("in-process instances cannot be paused")

    async def probe(self) -> TargetInfo:
        return TargetInfo(version="inprocess")

    async def image_present(self, image: str) -> bool | None:
        return True

    async def labeled_images(self, key: str) -> builtins.list[LabeledImage]:
        return []

    async def read_image_file(self, image: str, path: str) -> str | None:
        return None


class TargetRegistry:
    """One client per (kind, host, namespace), created on first use.

    `host` is the Docker host, or the Kubernetes context; `namespace` is only
    used by the Kubernetes target.
    """

    def __init__(self, inprocess: InProcessTarget | None = None) -> None:
        self._targets: dict[tuple[str, str | None, str | None], Target] = {}
        if inprocess is not None:
            self._targets[("inprocess", None, None)] = inprocess

    def get(self, kind: str, host: str | None, namespace: str | None = None) -> Target:
        key = (kind, host, namespace)
        if key not in self._targets:
            if kind == "inprocess":
                raise TargetError("the in-process target is not running")
            if kind == "docker":
                self._targets[key] = DockerTarget(host)
            elif kind == "kubernetes":
                if not host:
                    raise TargetError("the kubernetes target needs an explicit context")
                self._targets[key] = KubernetesTarget(host, namespace or "default")
            else:
                raise TargetError(f"target {kind!r} is not supported")
        return self._targets[key]

    def override(
        self, kind: str, host: str | None, target: Target, namespace: str | None = None
    ) -> None:
        """For tests: route a target kind/host to a given implementation."""
        self._targets[(kind, host, namespace)] = target
