"""Which harnesses beyond Claude on Anthropic and Codex, and which paired executors, this
worker may declare (native-worker 3.14 and 3.15).

A capability makes the server hand this worker every chain entry of that adapter, so it is
declared only after the CLI answered in a throwaway container of the agent image: the
profile of a task container, no network, no credential. Anything else (no executable, no
image, a refused launch, a timeout) leaves it out, and the server skips the entry as
`worker_capability_missing`. The proof covers the runtime only: accounts, models and quota
are the server's business, per lease. `probe_cache.py` keeps the answers between starts.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_core.custom_accounts import LeaseSettings

from argus_worker import shell_probe as endpoint
from argus_worker.config import WorkerSettings
from argus_worker.probe_cache import ProbeCache, fingerprint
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
from argus_worker.sessions.paired import (
    MUSE_DEFAULT_MODEL,
    executor_env_file,
)
from argus_worker.sessions.wiring import HOME, ProxySettings

log = logging.getLogger("argus_worker")

_AT_ONCE = 3  # probe containers, so a worker's start neither crawls nor floods the host
_NO_ANSWER = (75, 125)  # the probe's own "try again", and Docker's "not started"
_MUSE_SHELL_PROBE = Path(__file__).with_name("muse_shell_probe.py")


@dataclass(frozen=True)
class HarnessProbe:
    """`command` exits 0 and prints something only when the harness can work."""

    adapter: str
    provider: str
    command: tuple[str, ...]
    timeout_s: float
    role: str = "harness"
    needs: str | None = None  # a capability whose own probe must pass first

    @property
    def capability(self) -> str:
        return f"worker:{self.role}:{self.adapter}:{self.provider}"


def _shell_probe(
    argv: list[str],
    env: dict[str, str],
    *,
    files: dict[str, str] | None = None,
    bridge: dict[str, object] | None = None,
) -> tuple[str, ...]:
    spec = {"argv": argv, "env": env, "files": files or {}, "bridge": bridge}
    script = Path(endpoint.__file__).read_text()
    return ("python3", "-I", "-c", script, json.dumps(spec))


def _claude_endpoint(
    provider: str, env: dict[str, str], bridge: dict[str, object] | None
) -> HarnessProbe:
    command = _shell_probe(base_argv(env), env, bridge=bridge)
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


def _executor(adapter: str, provider: str) -> HarnessProbe:
    """`argus-delegate <adapter>` on a lease wired as a task's, whose endpoint is the
    loopback model: the delegate, the CLI and the CLI's own sandbox."""
    url = f"{endpoint.MODEL_URL}/v1"
    lease = AccountLease(
        lease_id="probe",
        account_id="probe",
        name="probe",
        provider=provider,
        kind=AccountKind.API_KEY,
        role="executor",
        credential={},
        settings=LeaseSettings(
            base_url=url, label="probe", model="probe", provider=None
        ),
        proxy=ProxyDelivery(
            token="argus-offline-probe",  # noqa: S106 - no secret, no network
            base_url=endpoint.MODEL_URL if adapter == "claude" else url,
        ),
    )
    wire = {
        "claude": wiring.claude,
        "codex": wiring.codex,
        "opencode": wiring.opencode,
        "dsh": wiring.dsh,
    }
    w = wire[adapter](lease, ProxySettings(dsh_enabled=adapter == "dsh"))
    argv = ["argus-delegate", adapter, "--timeout", "45"]
    if provider != "local":
        argv += ["--model", "probe"]
    lease_file = f"{endpoint.WORKDIR}/executor-env.json"
    env = wiring.base_env(ProxySettings()) | {
        "ARGUS_DELEGATE_ROOTS": endpoint.WORKDIR,
        "ARGUS_EXECUTOR_ENV_FILE": lease_file,
    }
    files = {x.path: x.content for x in w.files}
    files[lease_file] = executor_env_file(adapter, w.env)
    command = _shell_probe(argv, env, files=files)
    return HarnessProbe(adapter, provider, command, 60, "executor")


_DELEGATE = ("argus-delegate", "--probe-matrix")  # prints a static table


def _with_delegate(*command: str) -> tuple[str, ...]:
    """`command`, when `argus-delegate` starts too."""
    check = f'{" ".join(_DELEGATE)} >/dev/null && exec "$@"'
    return ("sh", "-c", check, "sh", *command)


MUSE_HARNESS = "worker:harness:muse:muse"


def _muse_command() -> tuple[str, ...]:
    argv = exec_argv(f"{HOME}/muse-probe", MUSE_DEFAULT_MODEL)
    return ("python3", "-I", "-c", _MUSE_SHELL_PROBE.read_text(), *argv)


def executor_probes(*, dsh_enabled: bool = False) -> tuple[HarnessProbe, ...]:
    # Cursor and Agy run shell commands without a sandbox of their own and accept no
    # other endpoint, so for them it is enough that the CLI and the delegate start.
    agent = _with_delegate("agent", "--version")
    agy = _with_delegate("agy", "--version")
    # An opt-in: the default image has no `dsh`, and its wiring refuses it when off.
    dsh = [_executor("dsh", p) for p in ("custom", "local")] if dsh_enabled else []
    return (
        *dsh,
        _executor("claude", "anthropic"),
        _executor("codex", "openai"),
        _executor("opencode", "custom"),
        _executor("opencode", "local"),
        HarnessProbe("agent", "cursor", agent, 30, "executor"),
        HarnessProbe("agy", "google", agy, 30, "executor"),
        # Harness and executor start Muse alike, so the harness probe answers for both.
        HarnessProbe("muse", "muse", _DELEGATE, 30, "executor", MUSE_HARNESS),
    )


def harness_probes(engines_dir: Path) -> tuple[HarnessProbe, ...]:
    # Agy runs shell commands without a sandbox of its own, so an executable that starts
    # is enough. Muse runs them in its own Bubblewrap, which a container profile can
    # deny: a harness that cannot run `git` or `argus-task` serves no task.
    return (
        HarnessProbe("agy", "google", ("agy", "--version"), 30),
        HarnessProbe("muse", "muse", _muse_command(), 60),
        *_claude_endpoint_probes(engines_dir),
    )


def _spec(probe: HarnessProbe, settings: WorkerSettings) -> ContainerSpec:
    return ContainerSpec(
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


async def _refusal(
    probe: HarnessProbe, spec: ContainerSpec, runner: ContainerRunner
) -> tuple[str | None, bool]:
    """Why `probe` failed, or None when the harness works, and whether that is the
    image's answer; a timeout or a container that never ran says nothing about it."""
    try:
        code, out, err = await runner.probe(spec, timeout_s=probe.timeout_s)
    except TimeoutError:
        return f"no answer in {probe.timeout_s:g}s", False
    except (DockerError, OSError, ValueError) as exc:
        return str(exc)[:300], False
    if code == 0 and out.strip():
        return None, True
    why = f"exit {code}: {' '.join((err.strip() or out.strip()).split())[-300:]}"
    return why, code not in _NO_ANSWER


async def _image_id(image: str, runner: ContainerRunner) -> str | None:
    try:
        code, out, _ = await runner.docker.run(
            "image", "inspect", "--format", "{{.Id}}", image
        )
    except (DockerError, OSError):
        return None
    return out.strip() if code == 0 and out.startswith("sha256:") else None


async def _judge(
    probes: list[HarnessProbe],
    settings: WorkerSettings,
    runner: ContainerRunner,
    cache: ProbeCache | None,
    image_id: str,
) -> list[str | None]:
    slots = asyncio.Semaphore(_AT_ONCE)
    running: dict[str, asyncio.Task[str | None]] = {}

    async def judged(probe: HarnessProbe) -> str | None:
        if probe.needs is not None:
            first = running.get(probe.needs)
            if first is None or await first is not None:
                return f"{probe.needs} is not proven"
        spec = _spec(probe, settings)
        key = fingerprint(spec, image_id)
        if cache is not None and key in cache:
            return cache[key]
        async with slots:
            why, final = await _refusal(probe, spec, runner)
        if cache is not None and final:
            cache[key] = why
        return why

    async with asyncio.TaskGroup() as group:
        for probe in probes:
            running[probe.capability] = group.create_task(judged(probe))
    return [running[p.capability].result() for p in probes]


async def probed_harnesses(
    settings: WorkerSettings, runner: ContainerRunner, providers: Collection[str]
) -> tuple[str, ...]:
    """The capabilities proven at startup, or by an earlier start with the same image and
    profile; `providers` are those the session factory has an adapter and wiring for."""
    probes = [
        p
        for p in (
            *harness_probes(settings.engines_dir),
            *executor_probes(dsh_enabled=settings.dsh_enabled),
        )
        if p.provider in providers
    ]
    image_id = await _image_id(settings.options.agent_image, runner)
    if image_id is None:  # the probes say why in their own words
        reasons = await _judge(probes, settings, runner, None, "")
    else:
        # Beside the per-instance directories, so every slot of this host shares it.
        cache = ProbeCache(settings.proxy_ca_dir.parent / "harness-probes.json")
        async with cache.locked():
            reasons = await _judge(probes, settings, runner, cache, image_id)
    proven: list[str] = []
    for probe, why in zip(probes, reasons, strict=True):
        if why is None:
            log.info("%s declared: %s", probe.role, probe.capability)
            proven.append(probe.capability)
        else:
            log.warning("%s not declared: %s: %s", probe.role, probe.capability, why)
    return tuple(proven)
