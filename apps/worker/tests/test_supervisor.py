"""Tests for the host-side worker supervisor (host-worker-supervisor.spec.md)."""

from __future__ import annotations

import asyncio
import json
import signal
from collections.abc import Mapping, Sequence
from pathlib import Path

from argus_core.fleet import (
    HostSupervisorSyncRequest,
    HostSupervisorSyncResponse,
    HostWorkerStart,
    HostWorkerStop,
    PoolStatus,
)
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

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def returncode(self) -> int | None:
        return self._rc

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        if sig == signal.SIGTERM:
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
