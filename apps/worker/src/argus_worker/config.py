"""Worker settings, read from the environment once at startup."""

import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from argus_core.fleet import WORKER_CAPABILITIES, WorkerOptions

from argus_worker import __version__

DEFAULT_SECCOMP = "packages/worker-tools/security/argus-codex-worker.seccomp.json"
DEFAULT_APPARMOR = "argus-codex-worker"


class ConfigError(ValueError):
    pass


def _required(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ConfigError(f"{key} is required")
    return value


@dataclass(frozen=True)
class WorkerSettings:
    api_url: str
    bootstrap_token: str
    name: str
    node_id: str
    instance_id: str
    options: WorkerOptions
    capabilities: tuple[str, ...] = WORKER_CAPABILITIES
    version: str = __version__
    cpus: str = "2"
    memory: str = "4g"
    pids_limit: int = 512
    tmpfs_size: str = "512m"
    stop_grace_s: int = 20
    claim_wait_s: float = 20.0
    seccomp_profile: Path | None = None
    apparmor_profile: str | None = DEFAULT_APPARMOR
    codex_bwrap: bool = False
    features: tuple[str, ...] = ("steer",)
    extra_env: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WorkerSettings":
        env = os.environ if env is None else env
        node_id = env.get("ARGUS_NODE_ID", "").strip() or socket.gethostname()
        name = env.get("ARGUS_WORKER_NAME", "").strip() or f"worker-{node_id}"
        seccomp = env.get("ARGUS_WORKER_SECCOMP", "").strip()
        try:
            options = WorkerOptions(
                workspaces_root=_required(env, "ARGUS_WORKSPACES_ROOT"),
                agent_image=_required(env, "ARGUS_AGENT_IMAGE"),
                keep_alive=env.get("ARGUS_KEEP_ALIVE", "1") != "0",
            )
        except ValueError as err:
            raise ConfigError(str(err)) from err
        return cls(
            api_url=_required(env, "ARGUS_URL"),
            bootstrap_token=_required(env, "ARGUS_BOOTSTRAP_TOKEN"),
            name=name,
            node_id=node_id,
            instance_id=env.get("ARGUS_WORKER_INSTANCE", "").strip() or name,
            options=options,
            cpus=env.get("ARGUS_WORKER_CPUS", "2"),
            memory=env.get("ARGUS_WORKER_MEMORY", "4g"),
            pids_limit=int(env.get("ARGUS_WORKER_PIDS", "512")),
            seccomp_profile=Path(seccomp) if seccomp else None,
            apparmor_profile=env.get("ARGUS_WORKER_APPARMOR", DEFAULT_APPARMOR) or None,
            codex_bwrap=env.get("ARGUS_WORKER_CODEX_BWRAP", "0") == "1",
        )
