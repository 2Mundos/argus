"""Read-only storage usage telemetry (storage-usage.spec.md).

Every test scans real directories under tmp_path. Pools carry placeholder roots;
`service.list_pools` is patched to swap in the tmp_path roots, as in
test_workspace_cleanup.
"""

import errno
import json
import os
from collections.abc import Generator
from pathlib import Path

import pytest
from api_support import FakeClock, FakeTarget
from argus_api import ops
from argus_api.config import Settings
from argus_api.db import Database
from argus_api.fleet import service
from argus_api.fleet import storage_usage as su
from argus_api.fleet.targets import TargetRegistry
from argus_api.main import app
from argus_core.fleet import PoolUpsert, WorkerOptions
from fastapi.testclient import TestClient

PRIMARY_PLACEHOLDER = "/srv/su-primary"
SECONDARY_PLACEHOLDER = "/srv/su-secondary"
SECRET = "sk-test-SECRETVALUE-1234567890"
INST = "11111111-1111-4111-8111-111111111111"
T1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
T2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
NATIVE = "argus-native-0a1b2c3d"


def blocks(path: Path) -> int:
    return os.lstat(path).st_blocks * 512


def write(path: Path, size: int = 8192, text: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if text is not None:
        path.write_text(text)
    else:
        path.write_bytes(b"x" * size)
    return path


class Env:
    def __init__(self, tmp_path: Path, db: Database, clock: FakeClock) -> None:
        self.tmp = tmp_path
        self.db = db
        self.clock = clock
        self.primary_root = tmp_path / "instances"
        self.primary_root.mkdir()
        self.secondary_root = tmp_path / "workspaces"
        self.secondary_root.mkdir()
        self.mounts: list[str] = []
        self.target = FakeTarget()
        self.target.shares_filesystem = True
        self.registry = TargetRegistry()
        self.registry.override("docker", None, self.target)
        self.ticks = 0.0

    def tick(self) -> float:
        return self.ticks

    def scanner(self, **kw) -> su.StorageScanner:
        mounts = kw.pop("mounts", lambda: list(self.mounts))
        settings = Settings(**{"data_dir": self.tmp / "data", **kw})
        return su.StorageScanner(
            self.db, self.registry, settings, clock=self.tick, mounts=mounts
        )

    def primary_task(self, task: str) -> Path:
        path = self.primary_root / INST / "task-workspaces" / task
        path.mkdir(parents=True, exist_ok=True)
        return path

    def secondary_task(self, task: str) -> Path:
        path = self.secondary_root / NATIVE / "task-workspaces" / task
        path.mkdir(parents=True, exist_ok=True)
        return path


async def add_pools(db: Database) -> None:
    async with db.write() as tx:
        await service.upsert_pool(
            tx,
            "primary",
            PoolUpsert(
                runtime="worker",
                image="h",
                max_replicas=1,
                worker=WorkerOptions(
                    workspaces_root=PRIMARY_PLACEHOLDER, agent_image="a:1"
                ),
            ),
            "admin:test",
        )
        await service.upsert_pool(
            tx,
            "secondary",
            PoolUpsert(
                runtime="worker",
                image="h",
                max_replicas=1,
                worker=WorkerOptions(
                    workspaces_root=SECONDARY_PLACEHOLDER, agent_image="a:1"
                ),
            ),
            "admin:test",
        )


@pytest.fixture
async def env(
    tmp_path: Path, db: Database, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> Env:
    e = Env(tmp_path, db, clock)
    real = service.list_pools

    async def swapped(conn, *args, **kwargs):
        out = []
        for p in await real(conn, *args, **kwargs):
            if p.worker and p.worker.workspaces_root == PRIMARY_PLACEHOLDER:
                w = p.worker.model_copy(update={"workspaces_root": str(e.primary_root)})
                p = p.model_copy(update={"worker": w})
            if p.worker and p.worker.workspaces_root == SECONDARY_PLACEHOLDER:
                w = p.worker.model_copy(
                    update={"workspaces_root": str(e.secondary_root)}
                )
                p = p.model_copy(update={"worker": w})
            out.append(p)
        return out

    monkeypatch.setattr(service, "list_pools", swapped)
    await add_pools(db)
    return e


def root(usage, pool: str):
    return next(r for r in usage.roots if pool in r.pools)


# -- attribution ---------------------------------------------------------------


async def test_bytes_by_worker_task_and_family(env: Env) -> None:
    t1 = env.primary_task(T1)
    files = {
        "venv": write(t1 / "repo" / ".venv" / "lib" / "x.py"),
        "node_modules": write(t1 / "repo" / "node_modules" / "pkg" / "i.js"),
        "git": write(t1 / "repo" / ".git" / "objects" / "pack"),
        "cache": write(t1 / "repo" / "__pycache__" / "m.pyc"),
        "other": write(t1 / "repo" / "src.py"),
    }
    # A .git inside node_modules is node_modules: the outermost family wins.
    write(t1 / "repo" / "node_modules" / "dep" / ".git" / "HEAD")
    write(env.primary_root / INST / "data" / "state.db", 4096)  # worker, not a task
    write(env.secondary_task(T2) / "repo" / "node_modules" / "a.js", 16384)

    scanner = env.scanner()
    await scanner.scan()
    usage = await su.usage(scanner)

    assert usage.status == "complete"
    primary = root(usage, "primary")
    assert (
        primary.runtime,
        primary.pools,
        primary.status,
        primary.reasons,
        primary.errors,
    ) == (
        "worker",
        ["primary"],
        "complete",
        [],
        0,
    )
    [worker] = primary.workers
    assert worker.worker == INST and worker.tasks_total == 1
    [task] = worker.tasks
    assert task.task_id == T1
    fams = task.families.model_dump()
    for fam, path in files.items():
        assert fams[fam] >= blocks(path), fam
    # Each directory's own blocks belong to its family, so the families add up.
    assert task.bytes == sum(fams.values())
    assert (
        task.reclaim_estimate_bytes
        == fams["venv"] + fams["node_modules"] + fams["cache"]
    )
    assert worker.bytes > task.bytes  # worker state outside any task
    assert primary.bytes == worker.bytes  # the root holds only this worker

    secondary = root(usage, "secondary")
    assert secondary.pools == ["secondary"]
    assert [w.worker for w in secondary.workers] == [NATIVE]
    assert secondary.workers[0].tasks[0].task_id == T2
    assert secondary.families.node_modules >= 16384

    assert usage.bytes == primary.bytes + secondary.bytes
    assert usage.reclaim_estimate_bytes == (
        primary.reclaim_estimate_bytes + secondary.reclaim_estimate_bytes
    )
    assert primary.capacity_bytes and primary.available_bytes is not None
    # One filesystem, counted once (each root's statvfs is its own reading).
    assert usage.available_bytes in (primary.available_bytes, secondary.available_bytes)
    # Estimates are not frees: nothing ran a cleanup.
    assert usage.reclaim_estimate_bytes > 0
    assert usage.cleanup_freed_bytes == 0


async def test_shared_inodes_count_once(env: Env) -> None:
    a = write(env.primary_task(T1) / "big.bin", 65536)
    os.link(a, env.primary_task(T2) / "big.bin")
    os.link(a, env.secondary_task(T1) / "big.bin")  # and across roots
    scanner = env.scanner()
    await scanner.scan()
    usage = await su.usage(scanner)
    primary = root(usage, "primary")
    tasks = {t.task_id: t.bytes for t in primary.workers[0].tasks}
    assert tasks[T1] >= blocks(a)
    assert tasks[T2] < blocks(a)  # the first task seen owns the inode
    assert primary.shared_bytes == blocks(a)
    assert root(usage, "secondary").workers[0].tasks[0].bytes < blocks(a)
    assert usage.bytes < 2 * blocks(a)


# -- boundaries ----------------------------------------------------------------


async def test_inaccessible_directory_is_partial_and_counted_around(
    env: Env,
) -> None:
    t1 = env.primary_task(T1)
    write(t1 / "ok.bin", 8192)
    locked = t1 / "locked"
    write(locked / "hidden.bin", 8192)
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip(reason="running as root: mode bits do not deny access")
        scanner = env.scanner()
        await scanner.scan()
        usage = await su.usage(scanner)
    finally:
        locked.chmod(0o755)
    primary = root(usage, "primary")
    assert primary.status == "partial" and usage.status == "partial"
    assert primary.reasons == ["permission_denied"]
    assert primary.errors == 1
    assert primary.workers[0].tasks[0].bytes >= blocks(t1 / "ok.bin")


async def test_symlinks_are_not_followed(env: Env, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    write(outside / "huge.bin", 1 << 20)
    t1 = env.primary_task(T1)
    (t1 / "link").symlink_to(outside)
    (env.primary_root / "linked-worker").symlink_to(outside)
    scanner = env.scanner()
    await scanner.scan()
    primary = root(await su.usage(scanner), "primary")
    assert primary.status == "complete"
    assert primary.bytes < 1 << 20
    assert [w.worker for w in primary.workers] == [INST]  # a symlink is no worker


async def test_symlinked_root_is_refused(env: Env, tmp_path: Path) -> None:
    write(env.primary_task(T1) / "a.bin")
    real = env.primary_root.rename(tmp_path / "real-instances")
    env.primary_root.symlink_to(real)
    scanner = env.scanner()
    await scanner.scan()
    primary = root(await su.usage(scanner), "primary")
    assert (primary.status, primary.reasons, primary.bytes) == (
        "error",
        ["root_invalid"],
        0,
    )


async def test_missing_root_is_an_error_not_a_crash(env: Env) -> None:
    env.secondary_root.rmdir()
    scanner = env.scanner()
    await scanner.scan()
    usage = await su.usage(scanner)
    assert root(usage, "secondary").reasons == ["root_missing"]
    assert usage.status == "partial"  # the other root still measured


async def test_mount_boundary_is_not_crossed(env: Env) -> None:
    t1 = env.primary_task(T1)
    write(t1 / "mnt" / "data.bin", 65536)
    env.mounts = [str(t1 / "mnt"), "/proc"]
    scanner = env.scanner()
    await scanner.scan()
    primary = root(await su.usage(scanner), "primary")
    assert (primary.status, primary.reasons) == ("partial", ["mount_boundary"])
    assert primary.bytes < 65536


async def test_unreadable_mount_table_is_reported(env: Env) -> None:
    def broken() -> list[str]:
        raise OSError(errno.EACCES, "denied")

    scanner = env.scanner(mounts=broken)
    await scanner.scan()
    primary = root(await su.usage(scanner), "primary")
    assert primary.reasons == ["mounts_unreadable"]


async def test_remote_target_is_skipped(env: Env) -> None:
    env.target.shares_filesystem = False
    scanner = env.scanner()
    await scanner.scan()
    usage = await su.usage(scanner)
    assert {
        (r.runtime, tuple(r.pools), r.status, tuple(r.reasons)) for r in usage.roots
    } == {
        ("worker", ("primary", "secondary"), "skipped", ("remote_target",)),
    }


# -- bounds and staleness --------------------------------------------------------


async def test_entry_budget_makes_the_scan_partial(env: Env) -> None:
    for i in range(5):
        write(env.primary_task(T1) / f"f{i}")
    write(env.secondary_task(T2) / "f")
    scanner = env.scanner(storage_usage_max_entries=4)
    await scanner.scan()
    usage = await su.usage(scanner)
    assert usage.status == "partial"
    # The budget is shared: the root scanned after it ran out is partial too.
    for r in usage.roots:
        assert r.reasons == ["entry_limit"] and r.status == "partial"
    assert sum(r.entries_scanned for r in usage.roots) <= 4


async def test_time_budget_makes_the_scan_partial(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(su, "CLOCK_EVERY", 1)
    for i in range(5):
        write(env.primary_task(T1) / f"f{i}")
    scanner = env.scanner(storage_usage_max_seconds=10)
    real_tick = env.tick

    def advancing() -> float:
        env.ticks += 3
        return real_tick()

    scanner.clock = advancing
    await scanner.scan()
    assert "time_limit" in root(await su.usage(scanner), "primary").reasons


async def test_report_lists_are_bounded(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(su, "REPORT_TASKS", 1)
    write(env.primary_task(T1) / "small", 4096)
    write(env.primary_task(T2) / "large", 65536)
    scanner = env.scanner()
    await scanner.scan()
    [worker] = root(await su.usage(scanner), "primary").workers
    assert worker.tasks_total == 2
    assert [t.task_id for t in worker.tasks] == [T2]  # largest first


async def test_stale_after_the_limit(env: Env) -> None:
    scanner = env.scanner(storage_usage_stale_after_s=60)
    never = await su.usage(scanner)
    assert (never.status, never.stale, never.scanned_at, never.age_s) == (
        "never",
        True,
        None,
        None,
    )
    await scanner.scan()
    fresh = await su.usage(scanner)
    assert (fresh.stale, fresh.age_s) == (False, 0.0)
    env.clock.advance(61)
    old = await su.usage(scanner)
    assert old.stale and old.age_s == 61.0
    assert old.scanned_at == fresh.scanned_at  # data kept, flagged stale


async def test_scan_is_read_only(env: Env) -> None:
    t1 = env.primary_task(T1)
    write(t1 / "node_modules" / "a.js")
    (env.primary_root / ".argus-gc-x").mkdir()

    def tree() -> list[tuple[str, int, float]]:
        return sorted(
            (str(p), p.lstat().st_size, p.lstat().st_mtime)
            for p in env.tmp.rglob("*")
            if "data" not in p.parts
        )

    before = tree()
    scanner = env.scanner()
    await scanner.scan()
    assert tree() == before


# -- no leakage -------------------------------------------------------------------


async def test_reports_carry_no_paths_contents_or_odd_names(env: Env) -> None:
    write(env.primary_task(T1) / ".env", text=f"TOKEN={SECRET}\n")
    write(env.primary_root / "Jane Doe home" / "notes.txt", text="private")
    write(env.primary_root / ".argus-gc-" / "x.bin", 8192)
    scanner = env.scanner()
    await scanner.scan()
    usage = await su.usage(scanner)
    primary = root(usage, "primary")
    assert [w.worker for w in primary.workers] == [INST]
    assert primary.unrecognized_bytes > 0
    body = usage.model_dump_json()
    for leaked in (str(env.tmp), SECRET, "Jane", ".env", "notes.txt", ".argus-gc"):
        assert leaked not in body

    snap = await ops.snapshot(env.db, env.tmp / "argus.db", env.tmp)
    text = ops.render_metrics(snap, {}, uptime_s=1.0, secrets_ok=True, storage=usage)
    lines = [ln for ln in text.splitlines() if ln.startswith("argus_storage")]
    assert lines
    for line in lines:
        assert INST not in line and T1 not in line and str(env.tmp) not in line
    labels = {
        part.split("=")[0]
        for line in lines
        if "{" in line
        for part in line[line.index("{") + 1 : line.index("}")].split(",")
    }
    assert labels <= {"runtime", "family", "status"}
    assert 'argus_storage_scan_status{status="complete"} 1' in text


# -- REST -------------------------------------------------------------------------

ADMIN_TOKEN = "test-admin-token-" + "s" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app) as c:
        yield c


def test_rest_get_and_scan(client: TestClient) -> None:
    assert client.get("/api/fleet/storage-usage").status_code in (401, 403)
    res = client.get("/api/fleet/storage-usage", headers=ADMIN)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "never" and res.json()["stale"] is True
    res = client.post("/api/fleet/storage-usage/scan", headers=ADMIN, json={})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "complete" and body["stale"] is False
    assert body["roots"] == []  # no pools configured
    metrics = client.get("/api/metrics", headers=ADMIN).text
    assert 'argus_storage_scan_status{status="complete"} 1' in metrics
    json.dumps(body)  # plain JSON, nothing exotic


async def test_second_scan_while_running_conflicts(env: Env) -> None:
    scanner = env.scanner()
    task = scanner.start()
    with pytest.raises(su.StorageScanRunningError):
        scanner.start()
    await task
    assert not scanner.busy
