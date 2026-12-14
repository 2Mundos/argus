"""Read-only disk usage of worker workspaces (storage-usage.spec.md).

A scan walks every NanoClaw `instances_root` and native `workspaces_root` this
process shares a filesystem with, and attributes allocated bytes to a worker
(instance directory), a task workspace and a cache family. It never deletes,
never follows a symlink, never crosses a mount, never reads file contents, and
stops at an entry and a time budget. Results live in memory; responses carry
pool names, instance and task ids, byte counts and fixed reason codes only.
"""

import asyncio
import contextlib
import logging
import os
import re
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from argus_core.fleet import (
    Pool,
    StorageFamilies,
    StorageRootUsage,
    StorageTaskUsage,
    StorageUsage,
    StorageWorkerUsage,
)

from argus_api.config import Settings
from argus_api.db import Database
from argus_api.errors import ConflictError
from argus_api.fleet import runtimes, service
from argus_api.fleet.targets import TargetError, TargetRegistry
from argus_api.fleet.workspace_archive import REGENERABLE
from argus_api.fleet.workspace_cleanup import (
    TARGET_TIMEOUT_S,
    Unsafe,
    _norm,
    _open_dir,
    read_mounts,
)

log = logging.getLogger(__name__)

MAX_DEPTH = 256
REPORT_WORKERS = 50
REPORT_TASKS = 20
CLOCK_EVERY = 1024  # entries between two reads of the budget clock
TASK_DIR = "task-workspaces"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# Instance directories: NanoClaw instance UUIDs and native instance ids.
WORKER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
Runtime = Literal["nanoclaw", "worker"]
RootStatus = Literal["complete", "partial", "error", "skipped"]
ScanStatus = Literal["complete", "partial", "error"]
FAMILIES = ("venv", "node_modules", "git", "cache", "other")
RECLAIMABLE = ("venv", "node_modules", "cache")
FAMILY_OF = {
    **dict.fromkeys(REGENERABLE, "cache"),
    ".venv": "venv",
    "venv": "venv",
    "node_modules": "node_modules",
    ".git": "git",
}


class StorageScanRunningError(ConflictError):
    code = "storage_scan_running"


class _Stop(Exception):
    """The scan budget ran out; the reason is already recorded."""


@dataclass
class Acc:
    fam: dict[str, int] = field(default_factory=lambda: dict.fromkeys(FAMILIES, 0))

    @property
    def total(self) -> int:
        return sum(self.fam.values())

    @property
    def reclaim(self) -> int:
        return sum(self.fam[f] for f in RECLAIMABLE)

    def families(self) -> StorageFamilies:
        return StorageFamilies(**self.fam)


@dataclass
class Budget:
    """Shared by every root of one scan: entries left and a monotonic deadline."""

    max_entries: int
    deadline: float
    clock: Callable[[], float]
    entries: int = 0
    exhausted: str | None = None

    def tick(self) -> None:
        if self.exhausted:
            raise _Stop
        self.entries += 1
        if self.entries > self.max_entries:
            self.exhausted = "entry_limit"
        elif self.entries % CLOCK_EVERY == 0 and self.clock() > self.deadline:
            self.exhausted = "time_limit"
        if self.exhausted:
            raise _Stop


@dataclass
class RootScan:
    root: str
    mounts: frozenset[str]
    seen: set[tuple[int, int]]
    budget: Budget
    dev: int = 0
    acc: Acc = field(default_factory=Acc)
    workers: dict[str, Acc] = field(default_factory=dict)
    tasks: dict[str, dict[str, Acc]] = field(default_factory=dict)
    unrecognized: int = 0
    shared: int = 0
    entries: int = 0
    errors: int = 0
    reasons: set[str] = field(default_factory=set)

    def walk(
        self,
        parent_fd: int,
        name: str,
        st: os.stat_result,
        rel: str,
        depth: int,
        fam: str,
        sinks: list[Acc],
        task_parent: bool,
    ) -> None:
        """Count one entry, then descend if it is a directory on this filesystem.

        `rel` is only compared with the mount table; it is never reported."""
        if st.st_dev != self.dev or (stat.S_ISDIR(st.st_mode) and rel in self.mounts):
            self.reasons.add("mount_boundary")
            return
        key = (st.st_dev, st.st_ino)
        if key not in self.seen:
            self.seen.add(key)
            size = st.st_blocks * 512
            for acc in sinks:
                acc.fam[fam] += size
            if st.st_nlink > 1 and not stat.S_ISDIR(st.st_mode):
                self.shared += size
        if not stat.S_ISDIR(st.st_mode):
            return  # files, and symlinks, which are never followed
        if depth >= MAX_DEPTH:
            self.reasons.add("depth_limit")
            return
        try:
            fd = _open_dir(name, parent_fd, st)
        except (Unsafe, FileNotFoundError):
            self.errors += 1
            self.reasons.add("changed_during_scan")
            return
        except PermissionError:
            self.errors += 1
            self.reasons.add("permission_denied")
            return
        except OSError:
            self.errors += 1
            self.reasons.add("read_error")
            return
        try:
            with os.scandir(fd) as it:
                listed = list(it)  # one open fd per level while descending
            # Name order makes inode ownership and budget cut-offs reproducible.
            for e in sorted(listed, key=lambda e: e.name):
                self.budget.tick()
                self.entries += 1
                self._child(fd, e, rel, depth, fam, sinks, task_parent)
        except PermissionError:
            self.errors += 1
            self.reasons.add("permission_denied")
        except OSError:
            self.errors += 1
            self.reasons.add("read_error")
        finally:
            os.close(fd)

    def _child(
        self,
        fd: int,
        e: os.DirEntry,
        rel: str,
        depth: int,
        fam: str,
        sinks: list[Acc],
        task_parent: bool,
    ) -> None:
        try:
            st = e.stat(follow_symlinks=False)
        except FileNotFoundError:
            return  # removed since the listing
        except OSError:
            self.errors += 1
            self.reasons.add("read_error")
            return
        is_dir = stat.S_ISDIR(st.st_mode)
        if fam == "other" and is_dir:
            fam = FAMILY_OF.get(e.name, "other")
        # `<worker>/[groups/<group>/]task-workspaces/<task id>`: a task's bytes
        # also count for that task (sinks are root, worker and maybe task).
        if task_parent and is_dir and UUID_RE.match(e.name) and len(sinks) == 2:
            worker = rel.split("/", 1)[0]
            task = self.tasks.setdefault(worker, {}).setdefault(e.name, Acc())
            sinks = [*sinks, task]
        child = f"{rel}/{e.name}"
        self.walk(fd, e.name, st, child, depth + 1, fam, sinks, e.name == TASK_DIR)

    def run(self) -> None:
        """Walk the root's entries; each instance directory is one worker."""
        rfd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.dev = os.fstat(rfd).st_dev
            with os.scandir(rfd) as it:
                entries = list(it)
            for e in sorted(entries, key=lambda e: e.name):
                self.budget.tick()
                self.entries += 1
                try:
                    st = e.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    self.errors += 1
                    self.reasons.add("read_error")
                    continue
                if WORKER_RE.match(e.name) and stat.S_ISDIR(st.st_mode):
                    worker = self.workers.setdefault(e.name, Acc())
                    self.walk(
                        rfd, e.name, st, e.name, 1, "other", [self.acc, worker], False
                    )
                else:  # tombstones, stray files: sized, never named
                    other = Acc()
                    self.walk(
                        rfd, e.name, st, e.name, 1, "other", [self.acc, other], False
                    )
                    self.unrecognized += other.total
        except _Stop:
            self.reasons.add(self.budget.exhausted or "entry_limit")
        finally:
            os.close(rfd)


def _root_problem(root: str) -> str | None:
    if not os.path.isabs(root) or os.path.normpath(root) != root or root == "/":
        return "root_invalid"
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return "root_missing"
    except OSError:
        return "permission_denied"
    if not stat.S_ISDIR(st.st_mode) or os.path.realpath(root) != root:
        return "root_invalid"  # a symlinked root is refused, not followed
    return None


def _relative_mounts(root: str, mounts: list[str]) -> frozenset[str]:
    prefix = root.rstrip("/") + "/"
    return frozenset(m.removeprefix(prefix) for m in mounts if m.startswith(prefix))


def _empty(
    runtime: Runtime, pools: list[str], status: RootStatus, reasons: list[str]
) -> StorageRootUsage:
    return StorageRootUsage(
        runtime=runtime,
        pools=pools,
        status=status,
        reasons=reasons,
        bytes=0,
        families=StorageFamilies(),
        reclaim_estimate_bytes=0,
        shared_bytes=0,
        unrecognized_bytes=0,
        capacity_bytes=None,
        available_bytes=None,
        entries_scanned=0,
        errors=0,
        workers=[],
        workers_total=0,
    )


def scan_root(
    root: str,
    runtime: Runtime,
    pools: list[str],
    budget: Budget,
    seen: set[tuple[int, int]],
    mounts: list[str] | None,
) -> tuple[StorageRootUsage, int | None]:
    """Measure one root; returns its usage and its filesystem's device (or None).

    `mounts` is the mount table, or None when it could not be read (the scan
    then relies on device numbers alone and says so with `mounts_unreadable`)."""
    problem = _root_problem(root)
    if problem:
        return _empty(runtime, pools, "error", [problem]), None
    scan = RootScan(root, _relative_mounts(root, mounts or []), seen, budget)
    if mounts is None:
        scan.reasons.add("mounts_unreadable")
    try:
        scan.run()
    except PermissionError:
        return _empty(runtime, pools, "error", ["permission_denied"]), None
    except OSError:
        return _empty(runtime, pools, "error", ["read_error"]), None
    capacity = available = None
    with contextlib.suppress(OSError):
        vfs = os.statvfs(root)
        capacity, available = vfs.f_blocks * vfs.f_frsize, vfs.f_bavail * vfs.f_frsize
    ranked = sorted(scan.workers.items(), key=lambda kv: (-kv[1].total, kv[0]))
    workers = []
    for name, acc in ranked[:REPORT_WORKERS]:
        tasks = sorted(
            scan.tasks.get(name, {}).items(), key=lambda kv: (-kv[1].total, kv[0])
        )
        workers.append(
            StorageWorkerUsage(
                worker=name,
                bytes=acc.total,
                families=acc.families(),
                reclaim_estimate_bytes=acc.reclaim,
                tasks=[
                    StorageTaskUsage(
                        task_id=tid,
                        bytes=t.total,
                        families=t.families(),
                        reclaim_estimate_bytes=t.reclaim,
                    )
                    for tid, t in tasks[:REPORT_TASKS]
                ],
                tasks_total=len(tasks),
            )
        )
    usage = StorageRootUsage(
        runtime=runtime,
        pools=pools,
        status="partial" if scan.reasons else "complete",
        reasons=sorted(scan.reasons),
        bytes=scan.acc.total,
        families=scan.acc.families(),
        reclaim_estimate_bytes=scan.acc.reclaim,
        shared_bytes=scan.shared,
        unrecognized_bytes=scan.unrecognized,
        capacity_bytes=capacity,
        available_bytes=available,
        entries_scanned=scan.entries,
        errors=scan.errors,
        workers=workers,
        workers_total=len(ranked),
    )
    return usage, scan.dev


def scan_roots(
    roots: list[tuple[str, Runtime, list[str]]],
    max_entries: int,
    max_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    mounts: Callable[[], list[str]] = read_mounts,
) -> tuple[list[StorageRootUsage], int | None]:
    """Measure (root, runtime, pools) in order under one budget; an inode seen in
    an earlier root is not counted again. Also returns the available bytes summed
    over distinct filesystems."""
    try:
        table: list[str] | None = mounts()
    except OSError:
        table = None
    budget = Budget(max_entries, clock() + max_seconds, clock)
    seen: set[tuple[int, int]] = set()
    out: list[StorageRootUsage] = []
    free: dict[int, int] = {}
    for root, runtime, pools in roots:
        usage, dev = scan_root(root, runtime, pools, budget, seen, table)
        out.append(usage)
        if dev is not None and usage.available_bytes is not None:
            free[dev] = usage.available_bytes
    return out, (sum(free.values()) if free else None)


def _status(roots: list[StorageRootUsage]) -> ScanStatus:
    measured = [r for r in roots if r.status != "skipped"]
    if measured and all(r.status == "error" for r in measured):
        return "error"
    if any(r.status != "complete" for r in roots):
        return "partial"
    return "complete"


@dataclass
class _Result:
    scanned_at: datetime  # Database.now(), the clock writes use
    duration_s: float
    roots: list[StorageRootUsage]
    available: int | None
    status: ScanStatus


class StorageScanner:
    """One scan at a time, on demand; the last result stays in memory."""

    def __init__(
        self,
        db: Database,
        targets: TargetRegistry,
        settings: Settings,
        clock: Callable[[], float] = time.monotonic,
        mounts: Callable[[], list[str]] = read_mounts,
    ) -> None:
        self.db = db
        self.targets = targets
        self.settings = settings
        self.clock = clock
        self.mounts = mounts
        self.current: asyncio.Task | None = None
        self.last: _Result | None = None
        self._remote: dict[Runtime, list[str]] = {}

    @property
    def busy(self) -> bool:
        return self.current is not None and not self.current.done()

    def start(self) -> asyncio.Task:
        if self.busy:
            raise StorageScanRunningError("a storage scan is already running")
        self.current = asyncio.create_task(self.scan(), name="storage-scan")
        self.current.add_done_callback(_log_failure)
        return self.current

    async def _roots(self, pools: list[Pool]) -> list[tuple[str, Runtime, list[str]]]:
        """(root, runtime, pools) per distinct root, and a skipped entry for pools
        whose target does not share this process's filesystem."""
        by_root: dict[str, tuple[Runtime, list[str]]] = {}
        remote: dict[Runtime, list[str]] = {}
        runtime: Runtime
        for pool in pools:
            if pool.nanoclaw is not None and pool.runtime == "nanoclaw":
                runtime, root = "nanoclaw", pool.nanoclaw.instances_root
            elif pool.worker is not None and pool.runtime == "worker":
                runtime, root = "worker", pool.worker.workspaces_root
            else:
                continue
            if not await self._local(pool):
                remote.setdefault(runtime, []).append(pool.name)
                continue
            by_root.setdefault(_norm(root), (runtime, []))[1].append(pool.name)
        self._remote = remote
        return [
            (root, rt, sorted(names)) for root, (rt, names) in sorted(by_root.items())
        ]

    async def _local(self, pool: Pool) -> bool:
        if pool.target != "docker":
            return False
        target = self.targets.get(pool.target, *runtimes.target_location(pool))
        try:
            info = await asyncio.wait_for(target.probe(), TARGET_TIMEOUT_S)
        except (TargetError, TimeoutError):
            return False
        return bool(info.shares_filesystem)

    async def scan(self) -> _Result:
        started = self.clock()
        async with self.db.read() as conn:
            pools = await service.list_pools(conn)
        roots = await self._roots(pools)
        s = self.settings
        measured, available = await asyncio.to_thread(
            scan_roots,
            roots,
            s.storage_usage_max_entries,
            s.storage_usage_max_seconds,
            self.clock,
            self.mounts,
        )
        skipped = [
            _empty(rt, sorted(names), "skipped", ["remote_target"])
            for rt, names in sorted(self._remote.items())
        ]
        all_roots = [*measured, *skipped]
        self.last = _Result(
            scanned_at=self.db.now(),
            duration_s=self.clock() - started,
            roots=all_roots,
            available=available,
            status=_status(all_roots),
        )
        return self.last


def _log_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("storage scan failed", exc_info=task.exception())


async def usage(scanner: StorageScanner) -> StorageUsage:
    """The last scan as the API reports it, with its age against the stale limit."""
    s = scanner.settings
    async with (
        scanner.db.read() as conn,
        conn.execute(
            "SELECT COALESCE(SUM(bytes_freed), 0) AS freed FROM workspace_cleanup_runs"
        ) as cur,
    ):
        row = await cur.fetchone()
    freed = int(row["freed"]) if row else 0
    last = scanner.last
    age = None
    if last is not None:
        age = max(0.0, (scanner.db.now() - last.scanned_at).total_seconds())
    roots = last.roots if last else []
    return StorageUsage(
        running=scanner.busy,
        status=last.status if last else "never",
        scanned_at=last.scanned_at if last else None,
        duration_s=last.duration_s if last else None,
        age_s=age,
        stale=age is None or age > s.storage_usage_stale_after_s,
        stale_after_s=s.storage_usage_stale_after_s,
        max_entries=s.storage_usage_max_entries,
        max_seconds=s.storage_usage_max_seconds,
        bytes=sum(r.bytes for r in roots),
        reclaim_estimate_bytes=sum(r.reclaim_estimate_bytes for r in roots),
        available_bytes=last.available if last else None,
        cleanup_freed_bytes=freed,
        roots=roots,
    )
