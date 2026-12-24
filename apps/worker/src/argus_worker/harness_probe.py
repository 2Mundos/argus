"""Which harnesses beyond Claude on Anthropic and Codex this worker may declare (native-worker 3.14).

A `worker:harness:*` capability makes the server hand this worker every chain entry of
that adapter, so it is declared only after the CLI answered in a throwaway container of
the agent image: the profile of a task container, no network, no credential. Anything
else (no executable, no image, a refused launch, a timeout) leaves it out, and the
server skips the entry as `worker_capability_missing`. The proof covers the runtime
only: accounts, models and quota are the server's business, per lease.
"""

import json
import logging
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from argus_worker import claude_endpoint_probe as endpoint
from argus_worker.config import WorkerSettings
from argus_worker.runner import (
    ContainerRunner,
    ContainerSpec,
    DockerError,
    session_tmpfs,
)
from argus_worker.sessions import wiring
from argus_worker.sessions.bridge import (
    BRIDGE_DIR,
    BRIDGE_SOURCE,
    LAUNCH,
    RUNNER,
    bridge_env,
)
from argus_worker.sessions.claude import base_argv
from argus_worker.sessions.muse import exec_argv
from argus_worker.sessions.paired import MUSE_DEFAULT_MODEL
from argus_worker.sessions.wiring import HOME, ProxySettings

log = logging.getLogger("argus_worker")

_MUSE_SHELL_PROBE = Path(__file__).with_name("muse_shell_probe.py")


@dataclass(frozen=True)
class HarnessProbe:
    """`command` exits 0 and prints something only when the harness can work."""

    adapter: str
    provider: str
    command: tuple[str, ...]
    timeout_s: float

    @property
    def capability(self) -> str:
        return f"worker:harness:{self.adapter}:{self.provider}"


def _claude_endpoint(
    provider: str, env: dict[str, str], bridge: dict[str, object] | None
) -> HarnessProbe:
    spec = {"argv": base_argv(env), "env": env, "bridge": bridge}
    script = Path(endpoint.__file__).read_text()
    command = ("python3", "-I", "-c", script, json.dumps(spec))
    return HarnessProbe("claude", provider, command, 60)


def _claude_endpoint_probes(engines_dir: Path) -> tuple[HarnessProbe, ...]:
    """Claude Code on a local endpoint, and on a custom one behind the bridge."""
    env = wiring.base_env(ProxySettings())
    local = env | {
        "ANTHROPIC_BASE_URL": endpoint.MODEL_URL,
        "ANTHROPIC_AUTH_TOKEN": wiring.LOCAL_PLACEHOLDER,
    }
    probes = [_claude_endpoint("local", local, None)]
    try:
        source = (engines_dir / BRIDGE_SOURCE).read_text()
    except OSError as exc:
        log.warning("harness not declared: worker:harness:claude:custom: %s", exc)
        return tuple(probes)
    key = "argus-offline-probe"
    settings = {
        "base_url": f"{endpoint.MODEL_URL}/v1",
        "label": "probe",
        "model": "probe",
        "provider": None,
    }
    bridge: dict[str, object] = {
        "files": {"bridge.mjs": source, "runner.mjs": RUNNER},
        "launch": LAUNCH.replace(BRIDGE_DIR, endpoint.WORKDIR),
        "env": {
            "ARGUS_ACCOUNT_API_KEY": key,
            "ARGUS_ACCOUNT_SETTINGS": json.dumps(settings),
            "ARGUS_BRIDGE_KEY": key,
        },
    }
    custom = env | bridge_env(endpoint.BRIDGE_URL, key)
    return (*probes, _claude_endpoint("custom", custom, bridge))


def harness_probes(engines_dir: Path) -> tuple[HarnessProbe, ...]:
    # Agy runs shell commands without a sandbox of its own, so an executable that starts
    # is enough. Muse runs them in its own Bubblewrap, which a container profile can
    # deny: a harness that cannot run `git` or `argus-task` serves no task.
    muse = exec_argv(f"{HOME}/muse-probe", MUSE_DEFAULT_MODEL)
    script = _MUSE_SHELL_PROBE.read_text()
    return (
        HarnessProbe("agy", "google", ("agy", "--version"), 30),
        HarnessProbe("muse", "muse", ("python3", "-I", "-c", script, *muse), 60),
        *_claude_endpoint_probes(engines_dir),
    )


async def _refusal(
    probe: HarnessProbe, settings: WorkerSettings, runner: ContainerRunner
) -> str | None:
    """Why `probe` failed, or None when the harness works."""
    spec = ContainerSpec(
        name=f"argus-{settings.instance_id}-probe-{uuid.uuid4().hex[:12]}",
        image=settings.options.agent_image,
        instance_id=settings.instance_id,
        task_id="harness-probe",
        env={"HOME": HOME},
        command=probe.command,
        cpus=settings.cpus,
        memory=settings.memory,
        pids_limit=settings.pids_limit,
        tmpfs=session_tmpfs(settings.tmpfs_size),
        seccomp_profile=settings.seccomp_profile,
        apparmor_profile=settings.apparmor_profile,
    )
    try:
        code, out, err = await runner.probe(spec, timeout_s=probe.timeout_s)
    except TimeoutError:
        return f"no answer in {probe.timeout_s:g}s"
    except (DockerError, OSError, ValueError) as exc:
        return str(exc)[:300]
    if code == 0 and out.strip():
        return None
    return f"exit {code}: {' '.join((err.strip() or out.strip()).split())[-300:]}"


async def probed_harnesses(
    settings: WorkerSettings, runner: ContainerRunner, providers: Collection[str]
) -> tuple[str, ...]:
    """The capabilities proven once, at startup; `providers` are those the session
    factory has an adapter and proxy wiring for."""
    proven: list[str] = []
    for probe in harness_probes(settings.engines_dir):
        if probe.provider not in providers:
            continue
        why = await _refusal(probe, settings, runner)
        if why is None:
            log.info("harness declared: %s", probe.capability)
            proven.append(probe.capability)
        else:
            log.warning("harness not declared: %s: %s", probe.capability, why)
    return tuple(proven)
