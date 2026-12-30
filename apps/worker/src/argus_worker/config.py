"""Worker settings, read from the environment once at startup."""

import math
import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from argus_core.fleet import WORKER_CAPABILITIES, WorkerOptions
from argus_core.logging import (
    DEFAULT_LOG_FORMAT,
    DEFAULT_LOG_LEVEL,
    parse_log_format,
    parse_log_level,
)

from argus_worker import __version__
from argus_worker.workspace.cachereclaim import CACHE_RECLAIM_MODES, CacheReclaimMode

# What every worker declares: a chain entry with `"runtime": "worker"` is claimable only
# by a worker that says so. `harness_probe.py` adds the other harnesses this worker's
# agent image proves it can run; never add one here without that proof.
EXECUTION_CAPABILITIES = (
    "execution-chains-v1",
    "worker:harness:claude:anthropic",
    "worker:harness:codex:openai",
)

DEFAULT_SECCOMP = "packages/worker-tools/security/argus-codex-worker.seccomp.json"
DEFAULT_APPARMOR = "argus-codex-worker"
DEFAULT_ENGINES_DIR = "packages/worker-tools/engines"
DEFAULT_PROXY_CA_DIR = "~/.local/state/argus-worker"
DEFAULT_TMPFS_SIZE = "512m"
DEFAULT_SCRATCH_SIZE = "10g"


class ConfigError(ValueError):
    pass


def _required(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ConfigError(f"{key} is required")
    return value


def _size(env: Mapping[str, str], key: str, default: str) -> tuple[str, int]:
    """A size such as `512m` or `10g`: its docker spelling and its bytes."""
    text = env.get(key, "").strip().lower() or default
    match = re.fullmatch(r"([1-9][0-9]{0,8})([kmg])", text)
    if match is None:
        raise ConfigError(f"{key} must be a size such as 512m or 10g")
    return text, int(match[1]) * 1024 ** (" kmg".index(match[2]))


def _memory(env: Mapping[str, str]) -> str:
    """Docker `--memory` value, in any spelling Docker reads: `4g`, `1.5g`, `4GiB` or
    plain bytes. Docker refuses less than 6m."""
    raw = env.get("ARGUS_WORKER_MEMORY", "").strip() or "4g"
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(?:([kmgt])i?)?b?", raw.lower())
    size = float(match[1]) * 1024 ** (" kmgt".index(match[2] or " ")) if match else 0
    if size < 6 * 1024**2:
        raise ConfigError(
            f"ARGUS_WORKER_MEMORY must be a size of at least 6m, such as 4g, got {raw!r}"
        )
    return raw


def _cpus(env: Mapping[str, str]) -> str:
    """Docker `--cpus` value: a positive number, kept in its original spelling."""
    raw = env.get("ARGUS_WORKER_CPUS", "").strip() or "2"
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(
            f"ARGUS_WORKER_CPUS must be a positive number, got {raw!r}"
        ) from None
    if not math.isfinite(value) or value <= 0:
        raise ConfigError(f"ARGUS_WORKER_CPUS must be a positive number, got {raw!r}")
    return raw


def _pids_limit(env: Mapping[str, str]) -> int:
    """Docker `--pids-limit` value: a positive integer bound for one task container."""
    raw = env.get("ARGUS_WORKER_PIDS", "").strip() or "512"
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(
            f"ARGUS_WORKER_PIDS must be a positive integer, got {raw!r}"
        ) from None
    if value <= 0:
        raise ConfigError(f"ARGUS_WORKER_PIDS must be a positive integer, got {raw!r}")
    return value


def _cache_reclaim(raw: str) -> CacheReclaimMode:
    value = raw.strip() or "on"
    for mode in CACHE_RECLAIM_MODES:
        if value == mode:
            return mode
    raise ConfigError(
        f"ARGUS_WORKER_CACHE_RECLAIM must be one of {', '.join(CACHE_RECLAIM_MODES)}"
    )


@dataclass(frozen=True)
class WorkerSettings:
    api_url: str
    bootstrap_token: str
    name: str
    node_id: str
    instance_id: str
    options: WorkerOptions
    capabilities: tuple[str, ...] = (*WORKER_CAPABILITIES, *EXECUTION_CAPABILITIES)
    version: str = __version__
    cpus: str = "2"
    memory: str = "4g"
    pids_limit: int = 512
    tmpfs_size: str = DEFAULT_TMPFS_SIZE  # the container's memory-backed /tmp
    # Disk-backed TMPDIR and package caches of one attempt (dependency-cache 3.9).
    scratch: bool = True
    scratch_max_bytes: int = 10 * 1024**3
    stop_grace_s: int = 20
    claim_wait_s: float = 20.0
    seccomp_profile: Path | None = None
    apparmor_profile: str | None = DEFAULT_APPARMOR
    codex_bwrap: bool = False
    # Worker-owned host directory holding the credential proxy's public CA.
    proxy_ca_dir: Path = Path(DEFAULT_PROXY_CA_DIR)
    # How long a claim waits after a proxy configuration failure before trying again.
    config_backoff_s: float = 60.0
    dsh_enabled: bool = False
    engines_dir: Path = Path(DEFAULT_ENGINES_DIR)
    features: tuple[str, ...] = ("steer",)
    extra_env: Mapping[str, str] = field(default_factory=dict)
    log_level: str = DEFAULT_LOG_LEVEL
    log_format: str = DEFAULT_LOG_FORMAT
    # Terminal tasks' dependency and tool caches (task-workspace spec 3.8.1).
    cache_reclaim: CacheReclaimMode = "on"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WorkerSettings":
        env = os.environ if env is None else env
        node_id = env.get("ARGUS_NODE_ID", "").strip() or socket.gethostname()
        name = env.get("ARGUS_WORKER_NAME", "").strip() or f"worker-{node_id}"
        seccomp = env.get("ARGUS_WORKER_SECCOMP", "").strip()
        checkpoint_dir = env.get("ARGUS_CHECKPOINT_DIR", "").strip() or None
        recovery_dir = env.get("ARGUS_WORKSPACE_RECOVERY_DIR", "").strip() or None
        try:
            options = WorkerOptions(
                workspaces_root=_required(env, "ARGUS_WORKSPACES_ROOT"),
                agent_image=_required(env, "ARGUS_AGENT_IMAGE"),
                checkpoint_dir=checkpoint_dir,
                workspace_recovery_dir=recovery_dir,
                keep_alive=env.get("ARGUS_KEEP_ALIVE", "1") != "0",
            )
            log_level = parse_log_level(env.get("ARGUS_LOG_LEVEL"))
            log_format = parse_log_format(env.get("ARGUS_LOG_FORMAT"))
        except ValueError as err:
            raise ConfigError(str(err)) from err
        instance_id = env.get("ARGUS_WORKER_INSTANCE", "").strip() or name
        cache_reclaim = _cache_reclaim(env.get("ARGUS_WORKER_CACHE_RECLAIM", ""))
        tmpfs_size, _ = _size(env, "ARGUS_WORKER_TMPFS_SIZE", DEFAULT_TMPFS_SIZE)
        _, scratch_max = _size(env, "ARGUS_WORKER_SCRATCH_SIZE", DEFAULT_SCRATCH_SIZE)
        cpus = _cpus(env)
        memory = _memory(env)
        pids_limit = _pids_limit(env)
        return cls(
            api_url=_required(env, "ARGUS_URL"),
            bootstrap_token=_required(env, "ARGUS_BOOTSTRAP_TOKEN"),
            name=name,
            node_id=node_id,
            instance_id=instance_id,
            options=options,
            cpus=cpus,
            memory=memory,
            pids_limit=pids_limit,
            tmpfs_size=tmpfs_size,
            scratch=env.get("ARGUS_WORKER_SCRATCH_DIR", "").strip() != "off",
            scratch_max_bytes=scratch_max,
            seccomp_profile=Path(seccomp) if seccomp else None,
            apparmor_profile=env.get("ARGUS_WORKER_APPARMOR", DEFAULT_APPARMOR) or None,
            codex_bwrap=env.get("ARGUS_WORKER_CODEX_BWRAP", "0") == "1",
            proxy_ca_dir=Path(
                env.get("ARGUS_PROXY_CA_DIR", "").strip() or DEFAULT_PROXY_CA_DIR
            ).expanduser()
            / instance_id,
            dsh_enabled=env.get("ARGUS_DSH_ENABLED", "") == "true",
            engines_dir=Path(
                env.get("ARGUS_ENGINES_DIR", "").strip() or DEFAULT_ENGINES_DIR
            ),
            log_level=log_level,
            log_format=log_format,
            cache_reclaim=cache_reclaim,
        )
