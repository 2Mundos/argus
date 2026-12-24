"""Host-side supervisor for `argus-worker` child processes
(docs/specs/host-worker-supervisor.spec.md)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import httpx2 as httpx
from argus_core.fleet import (
    HostChildReport,
    HostSupervisorSyncRequest,
    HostSupervisorSyncResponse,
    HostWorkerStart,
    HostWorkerStop,
)
from argus_core.logging import (
    DEFAULT_LOG_FORMAT,
    DEFAULT_LOG_LEVEL,
    parse_log_format,
    parse_log_level,
)
from argus_core.redact import redact

from argus_worker import __version__
from argus_worker.config import ConfigError
from argus_worker.relays.stderr_tail import redact_session_tail

log = logging.getLogger(__name__)

DEFAULT_POOL_NAME = "native"
DEFAULT_INTERVAL_S = 2.0
DEFAULT_STOP_GRACE_S = 25.0
# A child that fails within the window counts as a crash of its slot. The first start
# after a crash waits the base, doubling up to the cap (under the bootstrap token's 1 h).
CRASH_WINDOW_S = 60.0
CRASH_BACKOFF_BASE_S = 5.0
CRASH_BACKOFF_MAX_S = 300.0
LOG_TAIL_LINES = 100
LOG_TAIL_BYTES = 16_384

# Secrets held by the supervisor that must NEVER enter a child worker's env.
_STRIPPED_ENV_KEYS = frozenset(
    {
        "ARGUS_SUPERVISOR_TOKEN",
        "ARGUS_ADMIN_TOKEN",
        "ARGUS_BOOTSTRAP_TOKEN",
        "ARGUS_AGENT_TOKEN",
    }
)


def _required(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ConfigError(f"{key} is required")
    return value


@dataclass(frozen=True)
class SupervisorSettings:
    api_url: str
    supervisor_token: str
    pool_name: str = DEFAULT_POOL_NAME
    node_id: str = ""
    workers_dir: Path = field(
        default_factory=lambda: Path("~/.config/argus/workers").expanduser()
    )
    interval_s: float = DEFAULT_INTERVAL_S
    stop_grace_s: float = DEFAULT_STOP_GRACE_S
    worker_bin: str | None = None
    base_env: Mapping[str, str] = field(default_factory=dict)
    log_level: str = DEFAULT_LOG_LEVEL
    log_format: str = DEFAULT_LOG_FORMAT

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SupervisorSettings:
        raw = os.environ if env is None else env
        node_id = raw.get("ARGUS_NODE_ID", "").strip() or socket.gethostname()
        pool_name = raw.get("ARGUS_POOL_NAME", "").strip() or DEFAULT_POOL_NAME
        workers_dir_raw = raw.get("ARGUS_WORKERS_DIR", "").strip()
        workers_dir = (
            Path(workers_dir_raw).expanduser()
            if workers_dir_raw
            else Path("~/.config/argus/workers").expanduser()
        )
        interval_raw = raw.get("ARGUS_SUPERVISOR_INTERVAL_S", "").strip()
        stop_grace_raw = raw.get("ARGUS_SUPERVISOR_STOP_GRACE_S", "").strip()
        try:
            interval_s = float(interval_raw) if interval_raw else DEFAULT_INTERVAL_S
            stop_grace_s = (
                float(stop_grace_raw) if stop_grace_raw else DEFAULT_STOP_GRACE_S
            )
            log_level = parse_log_level(raw.get("ARGUS_LOG_LEVEL"))
            log_format = parse_log_format(raw.get("ARGUS_LOG_FORMAT"))
        except ValueError as err:
            raise ConfigError(str(err)) from err
        if interval_s <= 0:
            raise ConfigError("ARGUS_SUPERVISOR_INTERVAL_S must be positive")
        if stop_grace_s <= 0:
            raise ConfigError("ARGUS_SUPERVISOR_STOP_GRACE_S must be positive")
        filtered_env = {k: v for k, v in raw.items() if k not in _STRIPPED_ENV_KEYS}
        return cls(
            api_url=_required(raw, "ARGUS_URL").rstrip("/"),
            supervisor_token=_required(raw, "ARGUS_SUPERVISOR_TOKEN"),
            pool_name=pool_name,
            node_id=node_id,
            workers_dir=workers_dir,
            interval_s=interval_s,
            stop_grace_s=stop_grace_s,
            worker_bin=raw.get("ARGUS_WORKER_BIN", "").strip() or None,
            base_env=filtered_env,
            log_level=log_level,
            log_format=log_format,
        )


def child_command(settings: SupervisorSettings) -> list[str]:
    if settings.worker_bin:
        return [settings.worker_bin]
    return [sys.executable, "-m", "argus_worker.cli"]


def child_env(settings: SupervisorSettings, cmd: HostWorkerStart) -> dict[str, str]:
    """Environment for a spawned child `argus-worker`; strips supervisor secrets."""
    env = {
        k: v for k, v in dict(settings.base_env).items() if k not in _STRIPPED_ENV_KEYS
    }
    env.update(
        {
            "ARGUS_URL": settings.api_url,
            "ARGUS_BOOTSTRAP_TOKEN": cmd.bootstrap_token,
            "ARGUS_WORKSPACES_ROOT": cmd.workspaces_root,
            "ARGUS_AGENT_IMAGE": cmd.agent_image,
            "ARGUS_WORKER_NAME": cmd.agent_name,
            "ARGUS_WORKER_INSTANCE": cmd.slot,
            "ARGUS_NODE_ID": settings.node_id,
            "ARGUS_KEEP_ALIVE": "1" if cmd.keep_alive else "0",
        }
    )
    if cmd.checkpoint_dir:
        env["ARGUS_CHECKPOINT_DIR"] = cmd.checkpoint_dir
    else:
        env.pop("ARGUS_CHECKPOINT_DIR", None)
    if cmd.workspace_recovery_dir:
        env["ARGUS_WORKSPACE_RECOVERY_DIR"] = cmd.workspace_recovery_dir
    else:
        env.pop("ARGUS_WORKSPACE_RECOVERY_DIR", None)
    return env


class ProcessHandle(Protocol):
    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    def send_signal(self, sig: int, /) -> None: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


class ProcessLauncher(Protocol):
    async def spawn(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        log_path: Path,
    ) -> ProcessHandle: ...


class SubprocessLauncher:
    """Spawns real `argus-worker` child processes with mode-0600 log files."""

    async def spawn(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        log_path: Path,
    ) -> ProcessHandle:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=fd,
                stderr=fd,
                env=dict(env),
            )
        finally:
            os.close(fd)
        return proc


class SyncTransport(Protocol):
    async def sync(
        self, pool_name: str, payload: HostSupervisorSyncRequest
    ) -> HostSupervisorSyncResponse: ...

    async def aclose(self) -> None: ...


class HttpSyncTransport:
    def __init__(self, api_url: str, token: str) -> None:
        self._client = httpx.AsyncClient(
            base_url=api_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(15.0, connect=5.0),
        )

    async def sync(
        self, pool_name: str, payload: HostSupervisorSyncRequest
    ) -> HostSupervisorSyncResponse:
        res = await self._client.post(
            f"/api/pools/{pool_name}/supervisor/sync",
            json=payload.model_dump(mode="json"),
        )
        res.raise_for_status()
        return HostSupervisorSyncResponse.model_validate(res.json())

    async def aclose(self) -> None:
        await self._client.aclose()


@dataclass
class _ManagedChild:
    instance_id: str
    slot: str
    agent_name: str
    handle: ProcessHandle
    log_path: Path
    started_at: float
    drain_sent: bool = False
    terminate_sent: bool = False
    last_log_size: int = -1
    exited_reason: str | None = None
    watcher: asyncio.Task[None] | None = None
    killer: asyncio.Task[None] | None = None


@dataclass
class _HeldStart:
    """A start command with no process: waiting out its slot's backoff, or given up."""

    cmd: HostWorkerStart
    exited_reason: str | None = None


def _is_worker_process(
    pid: int, expected: Mapping[str, str], argument: bytes | None = None
) -> bool:
    """Is `pid` an `argus-worker` started with these variables? False when unknown."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes()
        environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return False
    return (
        (b"argus-worker" in argv or b"argus_worker" in argv)
        and (argument is None or argument in argv.split(b"\0"))
        and all(f"{key}={value}".encode() in environ for key, value in expected.items())
    )


async def _exited(pidfd: int, timeout_s: float) -> bool:
    """Wait until the process behind `pidfd` ends."""
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    loop.add_reader(pidfd, done.set)
    try:
        async with asyncio.timeout(timeout_s):
            await done.wait()
    except TimeoutError:
        return False
    finally:
        loop.remove_reader(pidfd)
    return True


def _read_redacted_tail(
    path: Path, last_size: int, secrets: tuple[str, ...]
) -> tuple[str | None, int]:
    """Read bounded tail of `path` only when its size changed."""
    try:
        st = path.stat()
    except OSError:
        return None, last_size
    if st.st_size == last_size:
        return None, last_size
    try:
        with path.open("rb") as fh:
            if st.st_size > LOG_TAIL_BYTES * 2:
                fh.seek(st.st_size - LOG_TAIL_BYTES * 2)
            raw = fh.read()
    except OSError:
        return None, last_size
    text = raw.decode("utf-8", errors="replace")
    scrubbed = redact(redact_session_tail(text), secrets)
    lines = scrubbed.splitlines()[-LOG_TAIL_LINES:]
    clipped = "\n".join(lines)
    if len(clipped.encode("utf-8", errors="ignore")) > LOG_TAIL_BYTES:
        clipped = clipped[-LOG_TAIL_BYTES:]
    return clipped, st.st_size


class HostSupervisor:
    """Watches a `worker` pool via `POST /api/pools/{name}/supervisor/sync` and
    supervises `0..N` child `argus-worker` processes on the host."""

    def __init__(
        self,
        settings: SupervisorSettings,
        transport: SyncTransport,
        launcher: ProcessLauncher | None = None,
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.launcher: ProcessLauncher = launcher or SubprocessLauncher()
        self._children: dict[str, _ManagedChild] = {}
        self._held: dict[str, _HeldStart] = {}
        self._crashes: dict[str, int] = {}  # per slot, in a row
        self._not_before: dict[str, float] = {}  # per slot, monotonic
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def request_sync(self) -> None:
        self._wake.set()

    def _slot_log_path(self, slot: str) -> Path:
        return self.settings.workers_dir / f"{slot}.log"

    def _slot_pid_path(self, slot: str) -> Path:
        return self.settings.workers_dir / f"{slot}.pid"

    def _write_state(self) -> None:
        wdir = self.settings.workers_dir
        wdir.mkdir(parents=True, exist_ok=True)
        active_slots: set[str] = set()
        workers: list[dict[str, object]] = []
        for child in sorted(self._children.values(), key=lambda c: c.slot):
            if child.exited_reason is not None or child.handle.returncode is not None:
                continue
            active_slots.add(child.slot)
            pid_file = self._slot_pid_path(child.slot)
            with contextlib.suppress(OSError):
                pid_file.write_text(f"{child.handle.pid}\n", encoding="utf-8")
            workers.append(
                {
                    "instance_id": child.instance_id,
                    "slot": child.slot,
                    "agent_name": child.agent_name,
                    "pid": child.handle.pid,
                    "log": str(child.log_path),
                    "draining": child.drain_sent,
                }
            )
        # Clean up stale slot PID files.
        for existing in wdir.glob("*.pid"):
            if existing.stem not in active_slots:
                with contextlib.suppress(OSError):
                    existing.unlink()
        state_path = wdir / "state.json"
        part = wdir / f"state.json.part.{os.getpid()}"
        payload = {
            "supervisor_pid": os.getpid(),
            "pool": self.settings.pool_name,
            "node_id": self.settings.node_id,
            "updated_at": datetime.now(UTC).isoformat(),
            "workers": workers,
        }
        try:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fd = -1
                    json.dump(payload, fh, indent=2)
                    fh.write("\n")
            finally:
                if fd >= 0:
                    os.close(fd)
            os.replace(part, state_path)
        except OSError:
            log.debug("could not write supervisor state.json", exc_info=True)

    async def _reap_orphans(self) -> None:
        """Stop the workers a killed supervisor left running, before the first sync
        hands their slots, and so their workspaces, to new ones."""
        try:
            state = json.loads((self.settings.workers_dir / "state.json").read_text())
            owner = int(state["supervisor_pid"])
            recorded = [
                (int(w["pid"]), {"slot": str(w["slot"]), "name": str(w["agent_name"])})
                for w in state["workers"]
                if isinstance(w["pid"], int) and w["pid"] > 1
            ]
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError) as exc:
            log.warning("could not read the previous supervisor state: %s", exc)
            return
        if _is_worker_process(owner, {}, b"supervisor"):
            log.warning("supervisor pid=%s is running; its workers stay", owner)
            return
        if recorded and sys.platform != "linux":
            log.warning("workers of an earlier supervisor cannot be checked here")
            return
        await asyncio.gather(*(self._reap(pid, w) for pid, w in recorded))

    async def _reap(self, pid: int, worker: Mapping[str, str]) -> None:
        # The pidfd pins the process, so a pid reused after the check is never signalled.
        try:
            pidfd = os.pidfd_open(pid)
        except OSError:
            return  # already gone
        try:
            expected = {
                "ARGUS_URL": self.settings.api_url,
                "ARGUS_NODE_ID": self.settings.node_id,
                "ARGUS_WORKER_INSTANCE": worker["slot"],
                "ARGUS_WORKER_NAME": worker["name"],
            }
            if not _is_worker_process(pid, expected):
                log.info("pid=%s is no longer worker slot=%s", pid, worker["slot"])
                return
            log.warning("stopping orphaned worker slot=%s pid=%s", worker["slot"], pid)
            signal.pidfd_send_signal(pidfd, signal.SIGTERM)
            if not await _exited(pidfd, self.settings.stop_grace_s):
                log.warning("killing orphaned worker pid=%s", pid)
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                await _exited(pidfd, 5.0)
        except ProcessLookupError:
            pass  # it exited in between
        finally:
            os.close(pidfd)

    def _record_exit(self, slot: str, *, crashed: bool) -> None:
        """Count crashes in a row and set when the slot may start again."""
        if not crashed:
            self._crashes.pop(slot, None)
            self._not_before.pop(slot, None)
            return
        n = self._crashes[slot] = self._crashes.get(slot, 0) + 1
        delay = min(CRASH_BACKOFF_BASE_S * 2 ** min(n - 1, 10), CRASH_BACKOFF_MAX_S)
        self._not_before[slot] = time.monotonic() + delay
        log.warning(
            "worker slot=%s crashed %s time(s) in a row; next start in %.0f s",
            slot,
            n,
            delay,
        )

    async def _escalate(self, child: _ManagedChild) -> None:
        """SIGKILL a terminated child that outlives the grace period."""
        try:
            async with asyncio.timeout(self.settings.stop_grace_s):
                await child.handle.wait()
        except TimeoutError:
            log.warning(
                "killing worker slot=%s pid=%s: still up %.0f s after SIGTERM",
                child.slot,
                child.handle.pid,
                self.settings.stop_grace_s,
            )
            with contextlib.suppress(ProcessLookupError, OSError):
                child.handle.kill()

    async def _watch_child(self, child: _ManagedChild) -> None:
        rc = await child.handle.wait()
        if child.exited_reason is None:
            if child.terminate_sent:
                child.exited_reason = "terminated"
            elif child.drain_sent and rc == 0:
                child.exited_reason = "drained"
            else:
                child.exited_reason = f"exited (code {rc})"
                quick = time.monotonic() - child.started_at < CRASH_WINDOW_S
                self._record_exit(child.slot, crashed=rc != 0 and quick)
        log.info(
            "worker slot=%s instance=%s pid=%s %s",
            child.slot,
            child.instance_id[:8],
            child.handle.pid,
            child.exited_reason,
        )
        self._wake.set()

    def _build_report(self) -> tuple[HostSupervisorSyncRequest, list[str]]:
        reports: list[HostChildReport] = []
        reported_exited: list[str] = []
        secrets = (self.settings.supervisor_token,)
        for child in self._children.values():
            rc = child.handle.returncode
            if child.exited_reason is not None or rc is not None:
                reason = child.exited_reason or f"exited (code {rc})"
                reports.append(
                    HostChildReport(
                        instance_id=child.instance_id,
                        slot=child.slot,
                        state="exited",
                        pid=child.handle.pid,
                        exit_reason=reason,
                    )
                )
                reported_exited.append(child.instance_id)
            else:
                tail, new_size = _read_redacted_tail(
                    child.log_path, child.last_log_size, secrets
                )
                child.last_log_size = new_size
                reports.append(
                    HostChildReport(
                        instance_id=child.instance_id,
                        slot=child.slot,
                        state="running",
                        pid=child.handle.pid,
                        log_tail=tail,
                    )
                )
        for inst_id, held in self._held.items():
            reports.append(
                HostChildReport(
                    instance_id=inst_id,
                    slot=held.cmd.slot,
                    state="exited" if held.exited_reason else "starting",
                    exit_reason=held.exited_reason,
                )
            )
            if held.exited_reason:
                reported_exited.append(inst_id)
        return (
            HostSupervisorSyncRequest(
                node_id=self.settings.node_id,
                pid=os.getpid(),
                version=__version__,
                children=reports,
            ),
            reported_exited,
        )

    async def _start_worker(self, cmd: HostWorkerStart) -> None:
        if cmd.instance_id in self._children:
            return
        if time.monotonic() < self._not_before.get(cmd.slot, 0.0):
            self._held[cmd.instance_id] = _HeldStart(cmd)
            return
        log_path = self._slot_log_path(cmd.slot)
        argv = child_command(self.settings)
        env = child_env(self.settings, cmd)
        try:
            handle = await self.launcher.spawn(argv, env, log_path)
        except OSError as exc:
            log.error(
                "failed to spawn worker slot=%s instance=%s: %s",
                cmd.slot,
                cmd.instance_id[:8],
                exc,
            )
            reason = redact(f"could not start: {exc}")[:500]
            self._held[cmd.instance_id] = _HeldStart(cmd, reason)
            self._record_exit(cmd.slot, crashed=True)
            return
        child = _ManagedChild(
            instance_id=cmd.instance_id,
            slot=cmd.slot,
            agent_name=cmd.agent_name,
            handle=handle,
            log_path=log_path,
            started_at=time.monotonic(),
        )
        child.watcher = asyncio.create_task(self._watch_child(child))
        self._children[cmd.instance_id] = child
        log.info(
            "started worker slot=%s name=%s instance=%s pid=%s",
            cmd.slot,
            cmd.agent_name,
            cmd.instance_id[:8],
            handle.pid,
        )

    async def _start_due(self) -> None:
        now = time.monotonic()
        for inst_id, held in list(self._held.items()):
            due = now >= self._not_before.get(held.cmd.slot, 0.0)
            if held.exited_reason is None and due:
                del self._held[inst_id]
                await self._start_worker(held.cmd)

    def _stop_worker(self, cmd: HostWorkerStop) -> None:
        held = self._held.get(cmd.instance_id)
        if held is not None:
            held.exited_reason = held.exited_reason or "stopped before it started"
            return
        child = self._children.get(cmd.instance_id)
        if child is None or child.handle.returncode is not None:
            return
        if cmd.mode == "drain":
            if child.drain_sent or child.terminate_sent:
                return
            child.drain_sent = True
            log.info(
                "draining worker slot=%s instance=%s pid=%s",
                child.slot,
                child.instance_id[:8],
                child.handle.pid,
            )
            with contextlib.suppress(ProcessLookupError, OSError):
                child.handle.send_signal(signal.SIGUSR1)
        else:
            if child.terminate_sent:
                return
            child.terminate_sent = True
            log.info(
                "terminating worker slot=%s instance=%s pid=%s",
                child.slot,
                child.instance_id[:8],
                child.handle.pid,
            )
            with contextlib.suppress(ProcessLookupError, OSError):
                child.handle.send_signal(signal.SIGTERM)
            child.killer = asyncio.create_task(self._escalate(child))

    async def sync_once(self) -> HostSupervisorSyncResponse | None:
        await self._start_due()
        payload, reported_exited = self._build_report()
        try:
            response = await self.transport.sync(self.settings.pool_name, payload)
        except Exception as exc:
            log.warning("supervisor sync failed: %s", exc)
            return None
        for inst_id in reported_exited:
            self._children.pop(inst_id, None)
            self._held.pop(inst_id, None)
        for stop_cmd in response.stop:
            self._stop_worker(stop_cmd)
        for start_cmd in response.start:
            await self._start_worker(start_cmd)
        self._write_state()
        return response

    async def shutdown(self) -> None:
        live = [
            c
            for c in self._children.values()
            if c.handle.returncode is None and c.exited_reason is None
        ]
        for child in live:
            child.terminate_sent = True
            with contextlib.suppress(ProcessLookupError, OSError):
                child.handle.send_signal(signal.SIGTERM)
        if live:
            waiters = [asyncio.create_task(c.handle.wait()) for c in live]
            _, pending = await asyncio.wait(waiters, timeout=self.settings.stop_grace_s)
            for child in live:
                if child.handle.returncode is None:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        child.handle.kill()
            if pending:
                await asyncio.wait(pending, timeout=5.0)
            for child in live:
                if child.exited_reason is None:
                    child.exited_reason = "supervisor shutdown"
        for child in list(self._children.values()):
            for task in (child.watcher, child.killer):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        for held in self._held.values():
            held.exited_reason = held.exited_reason or "supervisor shutdown"
        # Send one final sync so Argus marks every instance terminated immediately.
        with contextlib.suppress(Exception):
            payload, _ = self._build_report()
            await self.transport.sync(self.settings.pool_name, payload)
        self._children.clear()
        self._held.clear()
        self._write_state()

    async def run(self) -> None:
        await self._reap_orphans()
        self._write_state()
        try:
            while not self._stop.is_set():
                self._wake.clear()
                await self.sync_once()
                if self._stop.is_set():
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._wake.wait(), timeout=self.settings.interval_s
                    )
        finally:
            await self.shutdown()


def install_supervisor_signals(
    supervisor: HostSupervisor, loop: asyncio.AbstractEventLoop
) -> None:
    loop.add_signal_handler(signal.SIGTERM, supervisor.request_stop)
    loop.add_signal_handler(signal.SIGINT, supervisor.request_stop)
    loop.add_signal_handler(signal.SIGUSR2, supervisor.request_sync)


async def serve_supervisor(settings: SupervisorSettings) -> None:
    transport = HttpSyncTransport(settings.api_url, settings.supervisor_token)
    supervisor = HostSupervisor(settings, transport)
    install_supervisor_signals(supervisor, asyncio.get_running_loop())
    try:
        await supervisor.run()
    finally:
        await transport.aclose()
