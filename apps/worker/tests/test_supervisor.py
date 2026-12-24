"""Tests for the host-side worker supervisor (host-worker-supervisor.spec.md)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from argus_core.fleet import (
    HostSupervisorSyncRequest,
    HostSupervisorSyncResponse,
    HostWorkerStart,
    HostWorkerStop,
    PoolStatus,
)
from argus_worker import supervisor
from argus_worker.supervisor import (
    HostSupervisor,
    SupervisorSettings,
    child_env,
)


class FakeHandle:
    def __init__(self, pid: int, log_path: Path) -> None:
        self._pid = pid
        self.log_path = log_path
        self._rc: int | None = None
        self.signals: list[int] = []
        self._done = asyncio.Event()
        self.ignores_term = False

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def returncode(self) -> int | None:
        return self._rc

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        if sig == signal.SIGTERM and not self.ignores_term:
            self.finish(0)

    def kill(self) -> None:
        self.signals.append(signal.SIGKILL)
        self.finish(-9)

    def finish(self, code: int) -> None:
        if self._rc is None:
            self._rc = code
            self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        assert self._rc is not None
        return self._rc


class FakeLauncher:
    def __init__(self) -> None:
        self.next_pid = 1000
        self.spawned: list[tuple[list[str], dict[str, str], FakeHandle]] = []

    async def spawn(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        log_path: Path,
    ) -> FakeHandle:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.touch()
        handle = FakeHandle(self.next_pid, log_path)
        self.next_pid += 1
        self.spawned.append((list(argv), dict(env), handle))
        return handle


class FakeTransport:
    def __init__(self, responses: list[HostSupervisorSyncResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[tuple[str, HostSupervisorSyncRequest]] = []

    async def sync(
        self, pool_name: str, payload: HostSupervisorSyncRequest
    ) -> HostSupervisorSyncResponse:
        self.requests.append((pool_name, payload))
        if self._responses:
            return self._responses.pop(0)
        return HostSupervisorSyncResponse(
            pool=pool_name,
            status=PoolStatus.OK,
            desired_replicas=0,
            max_replicas=4,
        )

    async def aclose(self) -> None:
        pass


def _settings(tmp_path: Path) -> SupervisorSettings:
    return SupervisorSettings.from_env(
        {
            "ARGUS_URL": "http://127.0.0.1:8000",
            "ARGUS_SUPERVISOR_TOKEN": "argus_adm_aaaaaaaaaaaaaaaa",
            "ARGUS_ADMIN_TOKEN": "argus_adm_bbbbbbbbbbbbbbbb",
            "ARGUS_NODE_ID": "test-host",
            "ARGUS_WORKERS_DIR": str(tmp_path / "workers"),
            "ARGUS_WORKER_CODEX_BWRAP": "1",
        }
    )


def _start(inst_id: str, slot: str, name: str) -> HostWorkerStart:
    return HostWorkerStart(
        instance_id=inst_id,
        slot=slot,
        agent_name=name,
        bootstrap_token=f"argus_boot_{inst_id}",
        agent_image="ghcr.io/2mundos/argus-worker-agent:v0.41.0",
        workspaces_root="/srv/argus/workspaces",
        checkpoint_dir="/srv/argus/checkpoints",
        workspace_recovery_dir="/srv/argus/recovery",
    )


def test_child_env_strips_supervisor_and_admin_tokens(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    env = child_env(settings, _start("inst-1", "native", "atlas"))
    assert "ARGUS_SUPERVISOR_TOKEN" not in env
    assert "ARGUS_ADMIN_TOKEN" not in env
    assert "ARGUS_AGENT_TOKEN" not in env
    assert env["ARGUS_BOOTSTRAP_TOKEN"] == "argus_boot_inst-1"
    assert env["ARGUS_WORKER_NAME"] == "atlas"
    assert env["ARGUS_WORKER_INSTANCE"] == "native"
    assert env["ARGUS_WORKER_CODEX_BWRAP"] == "1"
    assert env["ARGUS_CHECKPOINT_DIR"] == "/srv/argus/checkpoints"


async def test_supervisor_starts_drains_terminates_and_scrubs_logs(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    launcher = FakeLauncher()
    transport = FakeTransport(
        [
            HostSupervisorSyncResponse(
                pool="native",
                status=PoolStatus.OK,
                desired_replicas=2,
                max_replicas=4,
                start=[
                    _start("inst-1", "native", "atlas"),
                    _start("inst-2", "native-2", "lyra"),
                ],
            ),
            HostSupervisorSyncResponse(
                pool="native",
                status=PoolStatus.OK,
                desired_replicas=1,
                max_replicas=4,
                stop=[
                    HostWorkerStop(instance_id="inst-2", slot="native-2", mode="drain")
                ],
            ),
            HostSupervisorSyncResponse(
                pool="native",
                status=PoolStatus.OK,
                desired_replicas=1,
                max_replicas=4,
                stop=[
                    HostWorkerStop(instance_id="inst-2", slot="native-2", mode="drain")
                ],
            ),
        ]
    )
    sup = HostSupervisor(settings, transport, launcher)

    # First sync spawns both children and writes state.json + slot pids.
    await sup.sync_once()
    assert len(launcher.spawned) == 2
    h1, h2 = launcher.spawned[0][2], launcher.spawned[1][2]
    state = json.loads((settings.workers_dir / "state.json").read_text())
    assert [w["slot"] for w in state["workers"]] == ["native", "native-2"]
    assert (settings.workers_dir / "native.pid").read_text().strip() == str(h1.pid)

    # Write a log containing a secret & proxy URL; next sync redacts it.
    h1.log_path.write_text(
        "proxy=http://u:secretpass@172.17.0.1:10256 tok=argus_adm_aaaaaaaaaaaaaaaa ok\n"
    )
    await sup.sync_once()
    req2 = transport.requests[1][1]
    c1 = next(c for c in req2.children if c.instance_id == "inst-1")
    assert c1.log_tail is not None
    assert "secretpass" not in c1.log_tail
    assert "argus_adm_aaaaaaaaaaaaaaaa" not in c1.log_tail
    assert h2.signals == [signal.SIGUSR1]

    # Repeated drain command does not spam SIGUSR1; unchanged log omits log_tail.
    await sup.sync_once()
    assert h2.signals == [signal.SIGUSR1]
    req3 = transport.requests[2][1]
    c1_again = next(c for c in req3.children if c.instance_id == "inst-1")
    assert c1_again.log_tail is None

    # Drained child exits cleanly; next sync reports it exited with reason "drained".
    h2.finish(0)
    await asyncio.sleep(0)
    await sup.sync_once()
    req4 = transport.requests[3][1]
    c2_exit = next(c for c in req4.children if c.instance_id == "inst-2")
    assert c2_exit.state == "exited"
    assert c2_exit.exit_reason == "drained"

    # Shutdown sends SIGTERM to remaining child and sends a final exit sync.
    await sup.shutdown()
    assert signal.SIGTERM in h1.signals
    final_req = transport.requests[-1][1]
    assert all(c.state == "exited" for c in final_req.children)
    state_after = json.loads((settings.workers_dir / "state.json").read_text())
    assert state_after["workers"] == []


def _reply(
    *start: HostWorkerStart, stop: Sequence[HostWorkerStop] = ()
) -> HostSupervisorSyncResponse:
    return HostSupervisorSyncResponse(
        pool="native",
        status=PoolStatus.OK,
        desired_replicas=1,
        max_replicas=4,
        start=list(start),
        stop=list(stop),
    )


async def test_a_terminated_child_that_ignores_sigterm_is_killed(
    tmp_path: Path,
) -> None:
    settings = replace(_settings(tmp_path), stop_grace_s=0.01)
    launcher = FakeLauncher()
    stop = HostWorkerStop(instance_id="inst-1", slot="native", mode="terminate")
    transport = FakeTransport(
        [
            _reply(_start("inst-1", "native", "atlas")),
            _reply(stop=[stop]),
            _reply(stop=[stop]),
        ]
    )
    sup = HostSupervisor(settings, transport, launcher)
    await sup.sync_once()
    handle = launcher.spawned[0][2]
    handle.ignores_term = True

    await sup.sync_once()
    await sup.sync_once()  # the command repeats until the child is gone
    assert await handle.wait() == -9
    assert handle.signals == [signal.SIGTERM, signal.SIGKILL]
    await sup.shutdown()


async def test_a_slot_that_keeps_crashing_waits_longer_before_each_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = 1000.0
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: clock)
    launcher = FakeLauncher()
    transport = FakeTransport([_reply(_start("inst-0", "native", "atlas"))])
    sup = HostSupervisor(_settings(tmp_path), transport, launcher)
    await sup.sync_once()

    def states() -> dict[str, tuple[str, str | None]]:
        children = transport.requests[-1][1].children
        return {c.instance_id: (c.state, c.exit_reason) for c in children}

    for n, delay in enumerate([5, 10, 20], start=1):
        launcher.spawned[-1][2].finish(1)
        await asyncio.sleep(0)
        transport._responses = [
            _reply(
                _start(f"inst-{n}", "native", "atlas"),
                _start(f"other-{n}", f"native-{n + 1}", "lyra"),
            )
        ]
        spawned = len(launcher.spawned)
        await sup.sync_once()  # reports the crash, is told to start again
        # Another slot is not held back.
        assert launcher.spawned[-1][1]["ARGUS_WORKER_INSTANCE"] == f"native-{n + 1}"
        assert len(launcher.spawned) == spawned + 1
        clock += delay - 1
        await sup.sync_once()
        assert states()[f"inst-{n}"] == ("starting", None)
        assert len(launcher.spawned) == spawned + 1
        clock += 1
        await sup.sync_once()
        assert states()[f"inst-{n}"] == ("running", None)
        assert (
            launcher.spawned[-1][1]["ARGUS_BOOTSTRAP_TOKEN"] == f"argus_boot_inst-{n}"
        )

    # A child that stayed up clears the count: its later crash restarts at once.
    clock += supervisor.CRASH_WINDOW_S
    launcher.spawned[-1][2].finish(1)
    await asyncio.sleep(0)
    transport._responses = [_reply(_start("inst-9", "native", "atlas"))]
    await sup.sync_once()
    assert launcher.spawned[-1][1]["ARGUS_BOOTSTRAP_TOKEN"] == "argus_boot_inst-9"
    await sup.shutdown()


async def test_a_held_start_can_be_stopped_and_a_failed_spawn_backs_off(
    tmp_path: Path,
) -> None:
    class BrokenLauncher(FakeLauncher):
        async def spawn(self, *_: Any) -> FakeHandle:
            raise FileNotFoundError("argus-worker")

    transport = FakeTransport(
        [
            _reply(_start("inst-1", "native", "atlas")),
            _reply(_start("inst-2", "native", "atlas")),
            _reply(
                stop=[HostWorkerStop(instance_id="inst-2", slot="native", mode="drain")]
            ),
        ]
    )
    sup = HostSupervisor(_settings(tmp_path), transport, BrokenLauncher())
    for _ in range(5):
        await sup.sync_once()
    seen = [
        [(c.instance_id, c.state, c.exit_reason) for c in req.children]
        for _, req in transport.requests
    ]
    assert seen == [
        [],
        [("inst-1", "exited", "could not start: argus-worker")],
        [("inst-2", "starting", None)],
        [("inst-2", "exited", "stopped before it started")],
        [],
    ]


def _worker_process(tmp_path: Path, *argv: str, **env: str) -> subprocess.Popen[bytes]:
    """A process that looks like an `argus-worker` child and ignores SIGTERM."""
    exe = tmp_path / "argus-worker"
    exe.write_text(
        "import signal, sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('up', flush=True)\n"
        "sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, str(exe), *argv],
        env={**os.environ, **env},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline() == b"up\n"
    return proc


@pytest.mark.skipif(sys.platform != "linux", reason="identity comes from /proc")
async def test_startup_reaps_only_workers_a_dead_supervisor_left_behind(
    tmp_path: Path,
) -> None:
    settings = replace(_settings(tmp_path), stop_grace_s=0.01)
    ours = {
        "ARGUS_URL": settings.api_url,
        "ARGUS_NODE_ID": settings.node_id,
        "ARGUS_WORKER_INSTANCE": "native",
        "ARGUS_WORKER_NAME": "atlas",
    }
    orphan = _worker_process(tmp_path, **ours)
    # The recorded pid now belongs to somebody else's worker.
    reused = _worker_process(tmp_path, **ours | {"ARGUS_URL": "http://elsewhere"})
    other_supervisor = _worker_process(tmp_path, "supervisor")
    settings.workers_dir.mkdir(parents=True)
    state = settings.workers_dir / "state.json"

    def record(supervisor_pid: int) -> None:
        state.write_text(
            json.dumps(
                {
                    "supervisor_pid": supervisor_pid,
                    "workers": [
                        {"slot": "native", "agent_name": "atlas", "pid": orphan.pid},
                        {"slot": "native", "agent_name": "atlas", "pid": reused.pid},
                        {"slot": "native-2", "agent_name": "lyra", "pid": "junk"},
                    ],
                }
            )
        )

    class Launcher(FakeLauncher):
        async def spawn(self, *args: Any) -> FakeHandle:
            assert orphan.poll() == -signal.SIGKILL  # gone before its slot restarts
            sup.request_stop()
            return await super().spawn(*args)

    launcher = Launcher()
    transport = FakeTransport([_reply(_start("inst-1", "native", "atlas"))])
    sup = HostSupervisor(settings, transport, launcher)
    try:
        record(other_supervisor.pid)
        await sup._reap_orphans()
        assert orphan.poll() is None  # a running supervisor keeps its workers

        record(orphan.pid + 10**7)  # above any pid: that supervisor is gone
        await sup.run()
        assert len(launcher.spawned) == 1
        assert reused.poll() is None
    finally:
        for proc in (orphan, reused, other_supervisor):
            proc.kill()
            proc.communicate()
