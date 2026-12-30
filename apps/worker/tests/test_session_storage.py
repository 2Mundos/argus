"""Where a session's temporary files and caches live, what bounds them, and how a full
volume ends the attempt (dependency-cache spec 3.9, failure-classes spec 3.4)."""

import asyncio
import os
import stat
from pathlib import Path
from uuid import uuid4

import pytest
from argus_core.tasks import TaskResult
from argus_worker.config import ConfigError
from argus_worker.loop import Worker
from argus_worker.runner import SubprocessDocker
from argus_worker.sessions.base import Call, Directive, ScriptedSession, Wait
from argus_worker.sessions.wiring import SCRATCH, base_env
from argus_worker.supervisor import HostWorkerStart, SupervisorSettings, child_env
from argus_worker.workspace.depcache import DepCache, StoreUntrusted, store_from_env
from test_loop import StateDocker
from worker_support import (
    FakeArgus,
    StubDocker,
    err,
    make_settings,
    make_worker,
    task_json,
)

CLAIM = "POST /tasks/claim"
COMPLETE = "POST /tasks/{id}/complete"
FAIL = "POST /tasks/{id}/fail"
BLOCK = "POST /tasks/{id}/block"
DONE = Directive("complete", result=TaskResult(summary="ok"))
HEAD = "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
ROOMY = f"{HEAD}tmpfs 524288 4 524284 1% /tmp\n/dev/x 9999999 1 9999998 1% {SCRATCH}\n"
TMP_FULL = (
    f"{HEAD}tmpfs 524288 524288 0 100% /tmp\n/dev/x 9999999 1 9999998 1% {SCRATCH}\n"
)
DISK_FULL = (
    f"{HEAD}tmpfs 524288 4 524284 1% /tmp\n/dev/x 9999999 9999998 1 100% {SCRATCH}\n"
)


class DfDocker(StubDocker):
    """A container whose `df` answers `df`."""

    def __init__(self, df: str = ROOMY) -> None:
        super().__init__()
        self.df = df

    async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
        if args[0] == "exec" and "df" in args:
            self.calls.append(args)
            return 0, self.df, ""
        return await super().run(*args)


def _worker(
    tmp_path: Path,
    session: ScriptedSession,
    docker: StubDocker | None = None,
    fake: FakeArgus | None = None,
    **env: str,
) -> tuple[Worker, StubDocker, FakeArgus]:
    fake = fake or FakeArgus()
    fake.on(CLAIM, task_json())
    worker, docker, _ = make_worker(fake, [session], docker or DfDocker(), **env)
    worker.dirs.dep_cache = DepCache(tmp_path / "store", blobs=False)
    return worker, docker, fake


def _scratch(worker: Worker) -> Path:
    assert worker.dirs.dep_cache is not None
    instance = worker.settings.instance_id
    return (
        worker.dirs.dep_cache.root / "scratch" / instance / f"argus-{instance}-t1-1-tmp"
    )


async def test_tmpdir_and_caches_live_in_a_private_disk_scratch(tmp_path: Path) -> None:
    session = ScriptedSession([])
    worker, docker, fake = _worker(tmp_path, session, ARGUS_WORKER_TMPFS_SIZE="64m")
    scratch = _scratch(worker)

    def inside() -> None:
        # any session uid may write it; on the host only its owner can reach it
        assert stat.S_IMODE((scratch / "tmp").stat().st_mode) == 0o777
        assert stat.S_IMODE(scratch.parent.stat().st_mode) == 0o700
        (scratch / "tmp" / "left-behind").write_text("x")

    session.steps = [Call(inside), DONE]
    await worker.run()

    assert COMPLETE in fake.seen()
    args = docker.run_args()
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    assert mounts[-1] == f"{scratch}:{SCRATCH}"
    assert sum(str(tmp_path) in m for m in mounts) == 1  # nothing else of the store
    assert "/tmp:rw,nosuid,size=64m" in args
    assert session.ctx is not None
    env = base_env(session.ctx.proxy)  # what every engine's exec gets
    caches = ("XDG_CACHE_HOME", "UV_CACHE_DIR", "npm_config_cache")
    for key in ("TMPDIR", *caches, "npm_config_store_dir"):
        assert env[key].startswith(f"{SCRATCH}/")
        assert f"{key}={env[key]}" in args  # and any other exec in the container
    assert env["HOME"] == "/tmp/argus-home"  # lease tokens stay in memory
    assert not scratch.exists()


async def test_an_unusable_store_keeps_the_session_on_the_tmpfs(tmp_path: Path) -> None:
    session = ScriptedSession([DONE])
    worker, docker, fake = _worker(tmp_path, session)
    worker.dirs.dep_cache = DepCache(tmp_path / "missing" / "store", blobs=False)
    await worker.run()
    assert COMPLETE in fake.seen()
    assert SCRATCH not in " ".join(docker.run_args())
    assert session.ctx is not None
    assert base_env(session.ctx.proxy)["TMPDIR"] == "/tmp/argus-home/tmp"


async def test_scratch_is_cleaned_only_once_the_container_is_confirmed_stopped(
    tmp_path: Path,
) -> None:
    docker = StateDocker()
    docker.kill_works = False
    session = ScriptedSession([])
    worker, _, _ = _worker(tmp_path, session, docker)
    scratch, cache = _scratch(worker), worker.dirs.dep_cache
    assert cache is not None

    def live() -> None:
        docker.alive = True
        (scratch / "tmp" / "open-file").write_text("in use")

    session.steps = [Call(live), DONE]
    await worker.run()

    (key,) = cache.quarantine_keys("inst-1")
    (entry,) = cache.quarantine_entries("inst-1", key)
    await worker.dirs._sweep_quarantine()
    assert (entry / "tmp" / "open-file").read_text() == "in use"
    docker.alive = False
    await worker.dirs._sweep_quarantine()
    assert not entry.exists()


async def test_a_scratch_over_its_limit_blocks_the_attempt(tmp_path: Path) -> None:
    session = ScriptedSession([])
    worker, _, fake = _worker(tmp_path, session, ARGUS_WORKER_SCRATCH_SIZE="1m")
    worker.scratch_check_s = 0
    scratch = _scratch(worker)

    def write() -> None:
        # Stage outside scratch and rename atomically so the background
        # scratch_bytes poller cannot observe a partially allocated file.
        staged = tmp_path / "big"
        staged.write_bytes(b"x" * 2 * 1024 * 1024)
        os.replace(staged, scratch / "tmp" / "big")

    session.steps = [Call(write), Wait(asyncio.Event())]  # never ends by itself
    await worker.run()

    (body,) = fake.bodies(BLOCK)
    assert body["reason"] == "worker_env"
    assert f"{SCRATCH} (TMPDIR and package caches) holds 2 MiB" in body["error"]
    assert "1 MiB of ARGUS_WORKER_SCRATCH_SIZE" in body["error"]
    assert FAIL not in fake.seen() and session.stopped == 1


def test_scratch_use_counts_a_hard_link_once_and_follows_no_link(
    tmp_path: Path,
) -> None:
    cache = DepCache(tmp_path / "store", blobs=False)
    scratch = cache.make_session_scratch(cache.root / "scratch" / "inst-1" / "a-tmp")
    big = tmp_path / "outside"
    big.mkdir()
    (big / "f").write_bytes(b"x" * 1024 * 1024)
    one = scratch / "cache" / "one"
    one.write_bytes(b"x" * 64 * 1024)
    os.link(one, scratch / "cache" / "two")
    (scratch / "tmp" / "dir").symlink_to(big, target_is_directory=True)
    (scratch / "tmp" / "file").symlink_to(big / "f")
    assert 64 * 1024 <= cache.scratch_bytes(scratch) < 1024 * 1024


@pytest.mark.parametrize(
    ("df", "step", "route", "reason", "texts"),
    [
        (
            TMP_FULL,
            Directive("fail", "could not push", reason="worker_fail"),
            BLOCK,
            "worker_env",
            ["/tmp 0 MiB free of 512 MiB", "ARGUS_WORKER_TMPFS_SIZE=512m", "not push"],
        ),
        (
            DISK_FULL,
            Directive("fail", "container exec failed", reason="session_lost"),
            BLOCK,
            "worker_env",
            [f"{SCRATCH} 0 MiB free", "free disk space on the worker host"],
        ),
        (TMP_FULL, None, BLOCK, "worker_env", ["ended without a result"]),
        # words alone never change the class: they only add the measured use
        (
            ROOMY,
            Directive("fail", "OSError: [Errno 28] x", reason="worker_fail"),
            FAIL,
            "worker_fail",
            ["OSError", "session storage now: /tmp 511 MiB free of 512 MiB"],
        ),
        (
            TMP_FULL,
            Directive("fail", "401 unauthorized", reason="provider_failure"),
            FAIL,
            "provider_failure",
            ["401 unauthorized"],
        ),
    ],
)
async def test_a_measured_full_volume_is_the_environment_not_the_task(
    tmp_path: Path,
    df: str,
    step: Directive | None,
    route: str,
    reason: str,
    texts: list[str],
) -> None:
    worker, _, fake = _worker(tmp_path, ScriptedSession([step]), DfDocker(df))
    await worker.run()
    (body,) = fake.bodies(route)
    assert body["reason"] == reason
    assert all(t in body["error"] for t in texts), body["error"]
    assert (FAIL if route == BLOCK else BLOCK) not in fake.seen()


async def test_a_deliverable_missed_on_a_full_volume_says_so_and_spends_no_attempt(
    tmp_path: Path,
) -> None:
    """Task 0309e95d: /tmp filled, the PR could not be opened, and three attempts ended
    in a bare `deliverable_missing`."""
    fake = FakeArgus()
    missing = err(422, "deliverable_missing", "deliverable pr_open is not met")
    fake.on(COMPLETE, *([missing] * 4))
    session = ScriptedSession([DONE] * 4)
    worker, _, _ = _worker(tmp_path, session, DfDocker(TMP_FULL), fake)
    await worker.run()

    assert len(session.injected) == 3  # it may still free space and deliver
    assert "session storage is full: /tmp 0 MiB free" in session.injected[0]
    (body,) = fake.bodies(BLOCK)
    assert body["reason"] == "worker_env"
    assert "/tmp 0 MiB free of 512 MiB" in body["error"]
    assert "deliverable pr_open is not met" in body["error"]
    assert FAIL not in fake.seen()


def test_storage_settings_reach_a_supervised_worker() -> None:
    settings = SupervisorSettings.from_env(
        {
            "ARGUS_URL": "http://argus.test",
            "ARGUS_SUPERVISOR_TOKEN": "s",
            "ARGUS_WORKER_TMPFS_SIZE": "1G",
            "ARGUS_WORKER_SCRATCH_SIZE": "20g",
            "ARGUS_WORKER_SCRATCH_DIR": "off",
        }
    )
    cmd = HostWorkerStart.model_construct(
        bootstrap_token="b", workspaces_root="/ws", agent_image="i", agent_name="n",
        slot="s1", keep_alive=True, checkpoint_dir=None, workspace_recovery_dir=None,
    )  # fmt: skip
    got = make_settings(**child_env(settings, cmd))
    assert (got.tmpfs_size, got.scratch_max_bytes) == ("1g", 20 * 1024**3)
    assert got.scratch is False and make_settings().scratch is True


@pytest.mark.parametrize("size", ["0", "0m", "512", "1t", "-1g", "1g,exec", "1.5g"])
@pytest.mark.parametrize("key", ["TMPFS", "SCRATCH"])
def test_a_malformed_size_is_refused_at_start(key: str, size: str) -> None:
    with pytest.raises(ConfigError, match=f"ARGUS_WORKER_{key}_SIZE must be a size"):
        make_settings(**{f"ARGUS_WORKER_{key}_SIZE": size})


def test_the_store_that_holds_the_scratch(tmp_path: Path) -> None:
    root = tmp_path / "workspaces"
    key = "ARGUS_WORKER_SCRATCH_DIR"
    default = store_from_env({}, str(root))
    assert default is not None and not default.blobs
    assert default.root == Path.home() / ".argus-worker-scratch"
    assert store_from_env({key: "off"}, str(root)) is None
    own = store_from_env({key: str(tmp_path / "s")}, str(root))
    assert own is not None and own.root == tmp_path / "s" and not own.blobs
    cache = {"ARGUS_DEP_CACHE_DIR": str(tmp_path / "c")}
    for env in (cache, cache | {key: "off"}):
        shared = store_from_env(env, str(root))
        assert shared is not None and shared.blobs and shared.root == tmp_path / "c"
    with pytest.raises(ValueError, match="set only one"):
        store_from_env(cache | {key: str(tmp_path / "s")}, str(root))
    with pytest.raises(ValueError, match=f"{key} must not overlap"):
        store_from_env({key: str(root / "s")}, str(root))
    with pytest.raises(StoreUntrusted):  # only attempt directories are measured
        own.make_session_scratch(own.root / "elsewhere")


@pytest.mark.skipif(
    not os.environ.get("ARGUS_STORAGE_TEST_IMAGE"),
    reason="set ARGUS_STORAGE_TEST_IMAGE to a local worker-agent image (needs Docker)",
)
@pytest.mark.parametrize("fill_tmp", [False, True])
async def test_real_container_writes_past_the_tmpfs_into_the_scratch(
    tmp_path: Path, fill_tmp: bool
) -> None:
    workspaces = tmp_path / "workspaces"
    instance = f"storage-{uuid4().hex[:12]}"  # a start removes its id's containers
    (workspaces / instance).mkdir(parents=True)
    session = ScriptedSession([])
    seen: dict[str, str] = {}

    async def work() -> None:
        assert session.ctx is not None
        env = base_env(session.ctx.proxy)
        script = (
            "dd if=/dev/zero of=$TMPDIR/big bs=1M count=48 && mkdir -p $XDG_CACHE_HOME/u"
            " && chmod 700 $XDG_CACHE_HOME/u && stat -c %s $TMPDIR/big"
        )
        if fill_tmp:
            script += "; dd if=/dev/zero of=/tmp/fill bs=1M count=48"
        got = await session.ctx.exec.run(["sh", "-c", script], env=env)
        seen["out"], seen["err"] = got.stdout, got.stderr

    session.steps = [
        Call(work),
        Directive("fail", "gate failed", reason="worker_fail") if fill_tmp else DONE,
    ]
    worker, _, fake = _worker(
        tmp_path,
        session,
        SubprocessDocker(),  # type: ignore[arg-type] -- the real client
        ARGUS_WORKSPACES_ROOT=str(workspaces),
        ARGUS_AGENT_IMAGE=os.environ["ARGUS_STORAGE_TEST_IMAGE"],
        ARGUS_WORKER_INSTANCE=instance,
        ARGUS_WORKER_TMPFS_SIZE="16m",
        ARGUS_WORKER_APPARMOR="",
    )
    await worker.run()

    assert seen["out"].strip() == str(48 * 1024 * 1024)  # three times the tmpfs
    if fill_tmp:
        assert "No space left on device" in seen["err"]
        (body,) = fake.bodies(BLOCK)
        assert "/tmp 0 MiB free of 16 MiB" in body["error"]
    else:
        assert COMPLETE in fake.seen()
    assert not _scratch(worker).exists()
