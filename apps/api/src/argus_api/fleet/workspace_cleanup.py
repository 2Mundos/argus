"""Cleanup of terminated worker instance directories (workspace-cleanup.spec.md).

Off by default. A run scans each validated instances root, records one audit
row per entry, and deletes a directory only when its instance is stored as
`terminated`, every reference check passes under a DB lease and a tombstone
rename, and its unpublished git work is archived and verified. Anything that
cannot be proven safe is kept. Filesystem and git work runs in worker threads;
no filesystem, git or Docker call happens inside a write transaction.
"""

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import socket
import stat
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite
from argus_core.fleet import (
    Pool,
    WorkspaceCleanupEntry,
    WorkspaceCleanupPage,
    WorkspaceCleanupRun,
    WorkspaceCleanupSettings,
    WorkspaceCleanupStatus,
    WorkspaceCleanupSummary,
)

from argus_api.config import Settings
from argus_api.db import Database, Tx, ts
from argus_api.errors import ConflictError
from argus_api.events import record
from argus_api.fleet import runtimes, service
from argus_api.fleet import workspace_archive as wa
from argus_api.fleet.host_supervisor import HOST_REF_PREFIX, slot_from_ref
from argus_api.fleet.targets import MountSource, Target, TargetError, TargetRegistry
from argus_api.ops import LoopStats

log = logging.getLogger(__name__)

ACTOR = "workspace-cleanup"
TOMBSTONE = ".argus-gc-"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# A host supervisor's slot, the directory name of its instances (host_supervisor.slot_name).
SLOT_RE = re.compile(r"native(-([2-9]|[1-9][0-9]{1,5}))?")
MAX_TREE_DEPTH = 256
TARGET_TIMEOUT_S = 30.0
FIRST_LOOP_DELAY_S = 60.0
MAX_RETRY_BACKOFF_S = 24 * 3600.0
SYSTEM_DIRS = frozenset(
    {
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/media",
        "/mnt",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/srv",
        "/sys",
        "/tmp",  # noqa: S108 - a path refused as a root, not a temp file
        "/usr",
        "/var",
        "/var/lib",
        "/var/log",
        "/var/tmp",  # noqa: S108
    }
)
# Deleting started: a leftover tombstone with this reason is finished, not restored.
DELETING = ("delete_interrupted", "delete_error")
# Blockers a read-only probe can see clear or change (spec 3.2, retries).
PROBED = frozenset(
    {
        "permission_denied",
        "task_claimed",
        "agent_active",
        "shared_path",
        "container_check_unavailable",
        "container_mount",
        "mounts_unreadable",
        "mount_present",
        "process_reference",
        "low_disk",
        "db_error",
    }
)
# Blockers an operator must fix; past the attempt budget they stop retrying.
TERMINAL = frozenset({"git_error", "unsupported_repo", "container_mount"})
ACTIONS = {
    "git_error": "run git fsck in the repository and repair it, or archive and"
    " remove it by hand",
    "shallow": "run git fetch --unshallow in the repository, or archive and remove it by hand",
    "gitdir_missing": "repair or delete the worktree .git file that points to a"
    " missing git directory",
    "unsupported_repo": "fix the repository layout named in the error, or archive and"
    " remove it by hand",
    "container_mount": "remove the container that mounts it with docker rm",
}
S = WorkspaceCleanupStatus


class CleanupRunningError(ConflictError):
    code = "workspace_cleanup_running"


class Unsafe(Exception):
    """A safety check failed; `code` is the audit reason code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# Paths


def _norm(path: str) -> str:
    return os.path.normpath(path)  # pure string work, no I/O


def _within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _unescape(field_: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field_)


def read_mounts(path: str = "/proc/self/mounts") -> list[str]:
    """Mount points from the kernel's table; OSError when it cannot be read."""
    with open(path, "rb") as f:
        data = f.read()
    points = []
    for line in data.splitlines():
        fields = line.split()
        if len(fields) >= 2:
            points.append(_unescape(fields[1].decode("utf-8", "surrogateescape")))
    return points


def _load_mounts(mounts: Callable[[], list[str]] | None) -> list[str]:
    """Current mount table, or mounts_unreadable when the table cannot be read."""
    try:
        return read_mounts() if mounts is None else mounts()
    except OSError as exc:
        raise Unsafe("mounts_unreadable") from exc


def _mount_at_or_under(abs_path: str, mounts: list[str]) -> bool:
    """True when abs_path is a mount point or a mount sits at/under it."""
    return any(_within(m, abs_path) for m in mounts)


def check_root(
    root: str, forbidden: list[str], mounts: list[str], *, managed: bool = False
) -> str | None:
    """None when `root` may hold deletable instance directories, else why not.

    `managed`: the launcher's own bind mount of the root was proven (spec 3.9), so
    the root may be a mount point, but only one, with no other mount around it."""
    if root in ("", "/") or not os.path.isabs(root):
        return "not_absolute_or_slash"
    if os.path.normpath(root) != root:
        return "not_normalized"
    if os.path.realpath(root) != root:
        return "symlink"
    try:
        st = os.lstat(root)
    except OSError:
        return "missing"
    if not stat.S_ISDIR(st.st_mode):
        return "not_directory"
    home = os.environ.get("HOME")
    if root in SYSTEM_DIRS or (home and os.path.normpath(home) == root):
        return "system_directory"
    if _within(root, "/var/lib/docker"):
        return "docker_data"
    if managed:
        around = [
            m for m in mounts if m != "/" and (_within(m, root) or _within(root, m))
        ]
        if around != [root]:
            return "nested_mount"
    elif os.path.ismount(root) or root in mounts:
        return "mountpoint"
    for path in forbidden:
        if _within(path, root) or _within(root, path):
            return "overlaps_protected_path"
    return None


def check_archive_root(
    archive: str | None, roots: list[str], mounts: list[str] | None = None
) -> str | None:
    """None when archives can be kept in `archive`, else the reason code. With
    `mounts` (a launcher install) it must be one of them: a directory of the
    container itself is gone with the container."""
    if not archive:
        return "archive_root_unset"
    if (
        not os.path.isabs(archive)
        or os.path.normpath(archive) != archive
        or os.path.realpath(archive) != archive
        or not os.path.isdir(archive)
        or os.path.islink(archive)
        or not os.access(archive, os.R_OK | os.W_OK | os.X_OK)
        or (mounts is not None and archive not in mounts)
    ):
        return "archive_root_invalid"
    if any(_within(archive, r) or _within(r, archive) for r in roots):
        return "archive_root_invalid"
    return None


def _tree_bytes(path: str | Path) -> int:
    """Apparent bytes of the regular files under path; never follows symlinks."""
    total = 0
    stack = [os.fspath(path)]
    while stack:
        with os.scandir(stack.pop()) as it:
            for e in it:
                st = e.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    stack.append(e.path)
                elif stat.S_ISREG(st.st_mode):
                    total += st.st_size
    return total


def _archive_runs(archive: str) -> list[tuple[float, str, str, int]]:
    """(mtime, instance id, run id, bytes) of every archive under the root."""
    out = []
    for iid, is_dir in _list_dir(archive):
        if not is_dir or not UUID_RE.match(iid):
            continue
        for rid, run_dir in _list_dir(os.path.join(archive, iid)):
            if run_dir:
                path = os.path.join(archive, iid, rid)
                out.append((os.lstat(path).st_mtime, iid, rid, _tree_bytes(path)))
    return out


def _decision(path: str, reason: str, error: str | None, attempts: int) -> str:
    action = ACTIONS.get(error or "") or ACTIONS.get(reason) or ""
    detail = f" ({error})" if error else ""
    return (
        f"{path}: blocked by {reason}{detail} after {attempts} attempts; "
        f"{action}, then run a manual cleanup"
    )


def free_bytes(path: str) -> int | None:
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize


def _open_dir(
    name: str, dir_fd: int | None, expect: os.stat_result | None = None
) -> int:
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    if expect is not None:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (expect.st_dev, expect.st_ino):
            os.close(fd)
            raise Unsafe("path_changed")
    return fd


@dataclass
class Tree:
    bytes: int = 0
    unremovable_dir: bool = False


def _can_remove_dir(st: Any, uid: int, groups: Collection[int]) -> bool:
    """Whether uid can empty and remove this directory (spec 3.3); fails closed.

    A foreign directory cannot be chmod-ed, so it needs rwx for the owner and
    for the class that applies to uid: group if st_gid is in groups, else other.
    An empty one needs nothing of its own (callers skip this check for it):
    removing it is a write on its parent, which is checked as a directory too.
    """
    if uid == 0 or st.st_uid == uid:
        return True
    mode = stat.S_IMODE(st.st_mode)
    if (mode >> 6) & 0o7 != 0o7:
        return False
    shift = 3 if st.st_gid in groups else 0
    return (mode >> shift) & 0o7 == 0o7


def measure(root: str, name: str, uid: int) -> Tree:
    """Allocated bytes under root/name, each inode once; never follows symlinks.

    Raises Unsafe for a mount point, a changed path or an unreadable directory.
    """
    rfd = _open_dir(root, None)
    try:
        st = os.lstat(name, dir_fd=rfd)
        if not stat.S_ISDIR(st.st_mode):
            raise Unsafe("path_changed")
        tree = Tree()
        _measure(rfd, name, st, st.st_dev, uid, set(), tree, 0, os.getgroups())
        return tree
    except PermissionError as exc:
        raise Unsafe("permission_denied") from exc
    finally:
        os.close(rfd)


def _measure(
    parent_fd: int,
    name: str,
    st: os.stat_result,
    dev: int,
    uid: int,
    seen: set[tuple[int, int]],
    tree: Tree,
    depth: int,
    groups: Collection[int] = (),
) -> None:
    if depth > MAX_TREE_DEPTH:
        raise Unsafe("scan_limit", "tree_depth")
    if st.st_dev != dev:
        raise Unsafe("mount_present")
    key = (st.st_dev, st.st_ino)
    if key not in seen:
        seen.add(key)
        tree.bytes += st.st_blocks * 512
    if not stat.S_ISDIR(st.st_mode):
        return
    fd = _open_dir(name, parent_fd, st)
    try:
        with os.scandir(fd) as it:
            entries = list(it)
        # An empty foreign directory, such as a mount point stub the container
        # runtime created as root, is removed by its parent alone.
        if entries and not _can_remove_dir(st, uid, groups):
            tree.unremovable_dir = True
        for e in entries:
            _measure(
                fd,
                e.name,
                e.stat(follow_symlinks=False),
                dev,
                uid,
                seen,
                tree,
                depth + 1,
                groups,
            )
    finally:
        os.close(fd)


def remove_tree(
    root: str,
    name: str,
    dev: int,
    mounts: Callable[[], list[str]] | None = None,
) -> None:
    """Delete root/name with fd-relative unlink/rmdir; symlinks are unlinked.

    Re-reads the mount table at each directory so same-device bind mounts and
    mounts added after revalidation still raise `mount_present` (fail-closed
    when the table cannot be read).
    """
    rfd = _open_dir(root, None)
    try:
        _remove(rfd, name, os.path.join(root, name), dev, mounts, 0)
    finally:
        os.close(rfd)


def _remove(
    parent_fd: int,
    name: str,
    abs_path: str,
    dev: int,
    mounts: Callable[[], list[str]] | None,
    depth: int,
) -> None:
    st = os.lstat(name, dir_fd=parent_fd)
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    if st.st_dev != dev:
        raise Unsafe("mount_present")
    if _mount_at_or_under(abs_path, _load_mounts(mounts)):
        raise Unsafe("mount_present")
    if depth > MAX_TREE_DEPTH:
        raise Unsafe("scan_limit", "tree_depth")
    fd = _open_dir(name, parent_fd, st)
    try:
        with os.scandir(fd) as it:
            names = [e.name for e in it]
        if names and (st.st_mode & 0o700) != 0o700:
            os.fchmod(fd, stat.S_IMODE(st.st_mode) | 0o700)
        for child in names:
            _remove(
                fd,
                child,
                os.path.join(abs_path, child),
                dev,
                mounts,
                depth + 1,
            )
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def prune_caches(
    root: str,
    name: str,
    caches: list[str],
    dev: int,
    mounts: Callable[[], list[str]] | None = None,
) -> None:
    """Delete only the given allowlisted cache directories under root/name."""
    rfd = _open_dir(root, None)
    try:
        for rel in caches:
            parts = rel.split("/")
            if parts[-1] not in wa.REGENERABLE or ".." in parts or "" in parts:
                raise Unsafe("path_changed")
            fd = _open_dir(name, rfd)
            try:
                for part in parts[:-1]:
                    nxt = _open_dir(part, fd)
                    os.close(fd)
                    fd = nxt
                if os.fstat(fd).st_dev != dev:
                    raise Unsafe("mount_present")
                cache_abs = os.path.join(root, name, *parts)
                if _mount_at_or_under(cache_abs, _load_mounts(mounts)):
                    raise Unsafe("mount_present")
                _remove(fd, parts[-1], cache_abs, dev, mounts, 0)
            finally:
                os.close(fd)
    finally:
        os.close(rfd)


def process_refs(proc: Path, paths: list[str]) -> bool:
    """Whether any visible process has its cwd or root inside one of `paths`.

    OSError when /proc cannot be listed; a single unreadable process is skipped
    (an unprivileged Argus cannot inspect other users' processes).
    """
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        for link in ("cwd", "root"):
            try:
                target = os.readlink(proc / pid / link)
            except OSError:
                continue
            if any(_within(target, p) for p in paths):
                return True
    return False


# ---------------------------------------------------------------------------
# Runs


@dataclass
class Candidate:
    root: str
    name: str  # the instance id
    pool: Pool
    target: Target
    dir: str  # the directory's name: the instance id, its slot or a tombstone
    slot: str | None = None  # a slot directory's name, also once it is a tombstone
    # Pools with another root: the same slot name there is another directory.
    elsewhere: frozenset[str] = frozenset()
    resume: bool = False  # a tombstone whose deletion already started
    deleting: bool = False  # set once this run starts deleting

    def paths(self, *more: str) -> list[str]:
        """Every path the directory has or had: Docker keeps naming a mount by the
        path from before a rename."""
        names = dict.fromkeys(n for n in (self.dir, self.slot, *more) if n)
        return [os.path.join(self.root, n) for n in names]


@dataclass
class RunState:
    id: str
    trigger: str
    actor: str
    dry_run: bool
    low_disk: bool = False
    counts: dict[S, int] = field(default_factory=lambda: dict.fromkeys(S, 0))
    scanned: int = 0
    bytes_estimated: int = 0
    bytes_freed: int = 0
    archive_bytes: int | None = None
    skipped: list[str] = field(default_factory=list)


@dataclass
class Outcome:
    status: S
    reason: str
    bytes_estimated: int | None = None
    bytes_freed: int | None = None
    archive_path: str | None = None
    error: str | None = None
    decision: str | None = None


class WorkspaceCleaner:
    """Runs cleanups one at a time per process; the DB lease covers the rest."""

    def __init__(
        self,
        db: Database,
        targets: TargetRegistry,
        settings: Settings,
        *,
        mounts: Callable[[], list[str]] = read_mounts,
        proc: Path = Path("/proc"),
        git: wa.Git | None = None,
        writer: wa.ArchiveWriter | None = None,
        uid: int | None = None,
        hostname: str | None = None,
    ) -> None:
        self.db = db
        self.targets = targets
        self.settings = settings
        self.mounts = mounts
        self.proc = proc
        self.git = git or wa.Git(timeout_s=settings.workspace_cleanup_git_timeout_s)
        self.writer = writer or wa.ArchiveWriter()
        self.uid = os.geteuid() if uid is None else uid
        # Docker names a container's host after its id, which the launcher keeps.
        self.hostname = socket.gethostname() if hostname is None else hostname
        self.busy = False
        self.current: asyncio.Task[WorkspaceCleanupRun] | None = None
        self._idle = asyncio.Event()
        self._idle.set()
        self._terminated = asyncio.Event()  # a termination not yet run for
        # Set by each run's plan: local Docker targets and the archive root check.
        self._local_targets: list[Target] = []
        self._archive_problem: str | None = None
        self._managed_root: str | None = None  # the launcher's root, once proven

    # -- entry points -------------------------------------------------------

    def start(self, trigger: str, actor: str, dry_run: bool) -> asyncio.Task:
        """Start a run in the background; raises CleanupRunningError if one runs."""
        self._claim()
        self.current = asyncio.create_task(
            self._run(trigger, actor, dry_run), name="workspace-cleanup"
        )
        self.current.add_done_callback(_log_failure)
        return self.current

    async def run(self, trigger: str, actor: str, dry_run: bool) -> WorkspaceCleanupRun:
        self._claim()
        return await self._run(trigger, actor, dry_run)

    def _record(self, stats: LoopStats | None, started: float, ok: bool) -> None:
        if stats:
            stats.record(time.monotonic() - started, ok=ok)

    async def loop(self, stats: LoopStats | None = None) -> None:
        await asyncio.sleep(
            min(FIRST_LOOP_DELAY_S, self.settings.workspace_cleanup_interval_s)
        )
        while True:
            started = time.monotonic()
            try:
                result = await self.run(
                    "loop", ACTOR, self.settings.workspace_cleanup_dry_run
                )
                self._record(stats, started, result.status == "finished")
            except CleanupRunningError:
                self._record(stats, started, True)
            except Exception:
                log.exception("workspace cleanup run failed")
                self._record(stats, started, False)
            await asyncio.sleep(self.settings.workspace_cleanup_interval_s)

    def notify_terminated(self, instance_id: str) -> None:
        """The reconciler committed `instance_id` as terminated. Never blocks:
        it only flags a run for `follow_terminations`, so any number of calls
        before that run starts coalesce into it."""
        if self.settings.workspace_cleanup_enabled:
            log.debug("workspace cleanup requested for %s", instance_id)
            self._terminated.set()

    async def follow_terminations(self, stats: LoopStats | None = None) -> None:
        """One `terminated` run per batch of notifications. A notification
        during any run, or a run already in progress, gets one follow-up.
        `stats` counts batches only; an idle wait is not a pass."""
        while True:
            await self._terminated.wait()
            await self._idle.wait()
            self._terminated.clear()
            started = time.monotonic()
            try:
                result = await self.run(
                    "terminated", ACTOR, self.settings.workspace_cleanup_dry_run
                )
                self._record(stats, started, result.status == "finished")
            except CleanupRunningError:
                self._terminated.set()  # claimed meanwhile: run after it
            except Exception:
                log.exception("workspace cleanup run failed")
                self._record(stats, started, False)

    def _claim(self) -> None:
        if self.busy:
            raise CleanupRunningError("a workspace cleanup run is already in progress")
        self.busy = True
        self._idle.clear()

    async def _run(
        self, trigger: str, actor: str, dry_run: bool
    ) -> WorkspaceCleanupRun:
        s = self.settings
        run = RunState(uuid4().hex, trigger, actor, dry_run)
        error: str | None = None
        status = "finished"
        free_before: int | None = None
        try:
            async with self.db.write() as tx:
                stale = ts(
                    tx.now - timedelta(seconds=s.workspace_cleanup_run_timeout_s)
                )
                await tx.conn.execute(
                    "UPDATE workspace_cleanup_runs SET status = 'interrupted',"
                    " finished_at = ? WHERE status = 'running' AND started_at < ?",
                    (ts(tx.now), stale),
                )
                await tx.conn.execute(
                    "INSERT INTO workspace_cleanup_runs (id, trigger, actor, dry_run,"
                    " status, started_at) VALUES (?, ?, ?, ?, 'running', ?)",
                    (run.id, trigger, actor, int(dry_run), ts(tx.now)),
                )
            self.git.deadline = time.monotonic() + s.workspace_cleanup_run_timeout_s
            roots: list[str] = []
            try:
                async with asyncio.timeout(s.workspace_cleanup_run_timeout_s):
                    roots, candidates = await self._plan(run)
                    free_before = self._free(roots)
                    await self._enforce_archive_cap(run)
                    for cand in candidates:
                        try:
                            await self._process(run, cand)
                        except Exception as exc:
                            # One directory's bug must not stop the others; the
                            # lease expires and a later run retries it.
                            # Sanitize: never log exception messages (may carry paths).
                            log.error(
                                "workspace cleanup of %s failed (%s)",
                                cand.name,
                                wa.sanitize(exc),
                            )
                            run.skipped.append(f"{cand.name}: internal_error")
            except TimeoutError:
                status, error = "timed_out", "TimeoutError"
            except Exception as exc:
                log.error(
                    "workspace cleanup run %s failed (%s)",
                    run.id,
                    wa.sanitize(exc),
                )
                status, error = "failed", wa.sanitize(exc)
            free_after = self._free(roots)
            if run.archive_bytes is not None:
                with contextlib.suppress(OSError):
                    run.archive_bytes = await asyncio.to_thread(
                        _tree_bytes, str(s.workspace_cleanup_archive_root)
                    )
        finally:
            self.busy = False
            self._idle.set()
        async with self.db.write() as tx:
            await tx.conn.execute(
                "UPDATE workspace_cleanup_runs SET status = ?, finished_at = ?,"
                " low_disk = ?, scanned = ?, eligible = ?, preserved = ?, blocked = ?,"
                " cleaned = ?, failed = ?, bytes_estimated = ?, bytes_freed = ?,"
                " free_before = ?, free_after = ?, archive_bytes = ?, skipped = ?, error = ?"
                " WHERE id = ?",
                (
                    status,
                    ts(tx.now),
                    int(run.low_disk),
                    run.scanned,
                    run.counts[S.ELIGIBLE],
                    run.counts[S.PRESERVED],
                    run.counts[S.BLOCKED],
                    run.counts[S.CLEANED],
                    run.counts[S.FAILED],
                    run.bytes_estimated,
                    run.bytes_freed,
                    free_before,
                    free_after,
                    run.archive_bytes,
                    json.dumps(run.skipped),
                    error,
                    run.id,
                ),
            )
            if not dry_run:
                await record(
                    tx,
                    actor,
                    "workspace_cleanup",
                    run.id,
                    "workspace_cleanup.finished",
                    {
                        "status": status,
                        "cleaned": run.counts[S.CLEANED],
                        "blocked": run.counts[S.BLOCKED],
                        "failed": run.counts[S.FAILED],
                        "bytes_estimated": run.bytes_estimated,
                        "bytes_freed": run.bytes_freed,
                        "low_disk": run.low_disk,
                    },
                )
        async with self.db.read() as conn:
            found = await get_run(conn, run.id)
        assert found is not None
        return found

    @staticmethod
    def _free(roots: list[str]) -> int | None:
        seen: dict[int, int] = {}
        for r in roots:
            with contextlib.suppress(OSError):
                dev = os.stat(r).st_dev
                free = free_bytes(r)
                if free is not None:
                    seen[dev] = free
        return sum(seen.values()) if seen else None

    # -- planning -------------------------------------------------------------

    async def _plan(self, run: RunState) -> tuple[list[str], list[Candidate]]:
        s = self.settings
        async with self.db.read() as conn:
            pools = await service.list_pools(conn)
            async with conn.execute(
                "SELECT id, pool, provider_ref, state, terminated_at FROM instances"
            ) as cur:
                instances = {r["id"]: dict(r) for r in await cur.fetchall()}
            async with conn.execute(
                "SELECT root, name, status, reason, attempts, attempted_at,"
                " lock_run_id, lock_expires_at, terminal, error"
                " FROM workspace_cleanup"
            ) as cur:
                audit = {(r["root"], r["name"]): dict(r) for r in await cur.fetchall()}
        by_name = {p.name: p for p in pools}
        try:
            mounts = await asyncio.to_thread(self.mounts)
        except OSError:
            run.skipped.append("all roots: mounts_unreadable")
            return [], []

        # Which pools sit on a filesystem this process provably shares.
        local: dict[str, Target] = {}
        for pool in pools:
            if pool.target != "docker":
                continue
            target = self.targets.get(pool.target, *runtimes.target_location(pool))
            try:
                info = await asyncio.wait_for(target.probe(), TARGET_TIMEOUT_S)
            except (TargetError, TimeoutError):
                continue
            if info.shares_filesystem:
                local[pool.name] = target
        self._local_targets = list({id(t): t for t in local.values()}.values())
        workers = [p for p in pools if p.runtime == "worker" and p.worker]
        for p in workers:
            if p.name not in local:
                run.skipped.append(f"pool {p.name}: remote_target")

        self._managed_root = await self._prove_managed_root()

        archive = s.workspace_cleanup_archive_root
        forbidden = [
            str(s.data_dir.resolve()),
            str(s.secrets_path.resolve()),
            *([archive] if archive else []),
            *_pool_paths(pools, include_roots=False),
        ]
        roots: list[str] = []
        local_roots = {
            _norm(p.worker.workspaces_root)
            for p in workers
            if p.worker and p.name in local
        }
        for root in sorted(local_roots):
            managed = root == self._managed_root
            why = check_root(root, forbidden, mounts, managed=managed)
            if why == "mountpoint" and root == s.workspace_cleanup_native_root:
                why = "mount_unproven"
            if why:
                run.skipped.append(f"root {root}: root_invalid ({why})")
            else:
                roots.append(root)
        self._archive_problem = self.archive_problem(pools, mounts)
        if not run.dry_run and self._archive_problem:
            run.skipped.append(f"archive root: {self._archive_problem}")
        now = self.db.now()
        low = s.workspace_cleanup_low_disk_bytes
        for path in [
            *roots,
            *([archive] if archive and not self._archive_problem else []),
        ]:
            free = free_bytes(path)
            if free is None or free < low:
                run.low_disk = True

        cutoff = ts(now - timedelta(hours=s.workspace_cleanup_min_age_hours))
        candidates: list[tuple[str, Candidate]] = []
        capped: list[tuple[dict, Candidate]] = []
        rows: list[tuple[str, str, str | None, str | None, Outcome]] = []
        for root in roots:
            if not run.dry_run:
                await self._settle_tombstones(root, ts(now), instances)
            try:
                entries = await asyncio.to_thread(_list_dir, root)
            except OSError:
                run.skipped.append(f"root {root}: root_invalid (unreadable)")
                continue
            elsewhere = frozenset(
                p.name
                for p in pools
                if p.worker is None or _norm(p.worker.workspaces_root) != root
            )
            last = _last_of_slot(instances, elsewhere)
            # What each entry is audited as: the instance id.
            ids = {
                n: last[n]["id"] if n in last else n.removeprefix(TOMBSTONE)
                for n, _ in entries
            }
            for dirname, is_dir in entries:
                resume = False
                name = ids[dirname]
                if dirname.startswith(TOMBSTONE):
                    row = audit.get((root, name))
                    if run.dry_run or row is None:
                        continue  # left for the next real run to settle
                    resume = row["reason"] in DELETING
                    if not resume and _slot_dir(instances.get(name)) is None:
                        continue
                run.scanned += 1
                inst = instances.get(name)
                pool = by_name.get(inst["pool"]) if inst else None

                reason: str | None = None
                if not UUID_RE.match(name):
                    reason = "not_uuid"
                elif not is_dir:
                    reason = "not_directory"
                elif inst is None or pool is None:
                    reason = "unknown_instance"
                elif (
                    pool.runtime != "worker"
                    or pool.worker is None
                    or _norm(pool.worker.workspaces_root) != root
                ):
                    reason = "pool_mismatch"
                elif pool.name not in local:
                    reason = "remote_target"
                elif inst["state"] != "terminated":
                    reason = "not_terminated"
                elif inst["terminated_at"] is None or inst["terminated_at"] > cutoff:
                    reason = "too_recent"
                if reason or inst is None or pool is None:
                    outcome = Outcome(S.PRESERVED, reason or "unknown_instance")
                    if outcome.reason == "unknown_instance":
                        outcome = await self._orphan(root, name, inst)
                    pool_name = inst["pool"] if inst else None
                    rows.append(
                        (root, name, name if inst else None, pool_name, outcome)
                    )
                    continue
                prev = audit.get((root, name))
                cand = Candidate(
                    root,
                    name,
                    pool,
                    local[pool.name],
                    dirname,
                    # Checked before its deletion started; the slot is free since.
                    _slot_dir(inst) if dirname != name and not resume else None,
                    elsewhere,
                    resume,
                )
                if (
                    run.trigger != "manual"
                    and prev is not None
                    and (prev["terminal"] or self._exhausted(prev))
                ):
                    await self._keep_terminal(run, cand, prev)
                    continue
                if (
                    run.trigger != "manual"
                    and prev is not None
                    and prev["status"] != S.CLEANED
                    and prev["attempts"] >= s.workspace_cleanup_max_attempts
                ):
                    capped.append((prev, cand))
                    continue
                candidates.append((inst["terminated_at"], cand))
            await self._drop_stale(root, set(ids.values()), audit)
        for root, name, instance_id, pool_name, outcome in rows:
            prev = audit.get((root, name))
            if (
                prev
                and prev["status"] == outcome.status
                and prev["reason"] == outcome.reason
            ):
                run.counts[outcome.status] += 1
                await self._touch(run, root, name)
                continue
            await self._finish(
                run, root, name, instance_id, pool_name, outcome, event=False
            )
        candidates.sort(key=lambda c: c[0])
        chosen = [c for _, c in candidates]
        for prev, cand in capped:  # after every directory not yet capped
            if await self._retry_due(run, cand, prev):
                chosen.append(cand)
            else:  # keeps its last blocker and the attempted_at the backoff runs from
                run.counts[S(prev["status"])] += 1
                await self._touch(run, cand.root, cand.name)
        return roots, chosen[: s.workspace_cleanup_max_instances]

    async def _prove_managed_root(self) -> str | None:
        """The configured native root, if Docker lists the launcher's bind mount of
        it in this very container (spec 3.9); None keeps a mounted root refused."""
        root = self.settings.workspace_cleanup_native_root
        if not self.settings.launcher or not root:
            return None
        for target in self._local_targets:
            lister = getattr(target, "mount_sources", None)
            if lister is None:
                continue
            try:
                sources = await asyncio.wait_for(lister(), TARGET_TIMEOUT_S)
            except (TargetError, TimeoutError):
                continue
            if any(self._own_mount(m, root) for m in sources):
                return root
        return None

    def _own_mount(self, m: MountSource, root: str) -> bool:
        """Whether `m` is the launcher's read-write bind mount of `root`, at the same
        path on the host and in this container."""
        return (
            m.launcher
            and m.running
            and m.bind
            and m.writable
            and m.source == root
            and m.destination == root
            and len(self.hostname) >= 12
            and m.container_id.startswith(self.hostname)
        )

    def archive_problem(self, pools: list[Pool], mounts: list[str]) -> str | None:
        """Why the configured archive root cannot be used, or None."""
        s = self.settings
        protected = _pool_paths(pools, include_roots=True)
        if s.launcher:
            protected.append(str(s.data_dir.resolve()))
        return check_archive_root(
            s.workspace_cleanup_archive_root,
            protected,
            mounts if s.launcher else None,
        )

    def _exhausted(self, prev: dict) -> bool:
        """A blocker only an operator can clear, past its attempt budget."""
        return (
            prev["status"] == S.BLOCKED
            and prev["reason"] in TERMINAL
            and prev["attempts"] >= self.settings.workspace_cleanup_max_attempts
        )

    async def _keep_terminal(self, run: RunState, cand: Candidate, prev: dict) -> None:
        """A terminal row keeps its blocker: no attempt, no probe, no backoff."""
        run.counts[S(prev["status"])] += 1
        if prev["terminal"] or run.dry_run:
            await self._touch(run, cand.root, cand.name)
            return
        path = os.path.join(cand.root, cand.dir)
        async with self.db.write() as tx:
            await tx.conn.execute(
                "UPDATE workspace_cleanup SET terminal = 1, decision = ?,"
                " last_run_id = ?, updated_at = ? WHERE root = ? AND name = ?",
                (
                    _decision(path, prev["reason"], prev["error"], prev["attempts"]),
                    run.id,
                    ts(tx.now),
                    cand.root,
                    cand.name,
                ),
            )

    async def _orphan(self, root: str, name: str, inst: dict | None) -> Outcome:
        """A UUID directory with no instance row: reclassified once nothing live
        references it, kept as `unknown_instance` while something does."""
        path = os.path.join(root, name)
        if inst is not None or await self._references(name, [path]):
            return Outcome(S.PRESERVED, "unknown_instance")
        return Outcome(
            S.PRESERVED,
            "orphan_unreferenced",
            decision=f"{path}: no instance row references it; check it for"
            " unpublished work, then remove it by hand",
        )

    async def _drop_stale(
        self, root: str, present: set[str], audit: dict[tuple[str, str], dict]
    ) -> None:
        """Forget unfinished rows whose directory is gone: nothing is left to
        clean, and a cleaned row stays as history."""
        stale = [
            n
            for (r, n), row in audit.items()
            if r == root
            and n not in present
            and row["status"] in (S.PRESERVED, S.ELIGIBLE, S.BLOCKED)
        ]
        if not stale:
            return
        async with self.db.write() as tx:
            for n in stale:
                await tx.conn.execute(
                    "DELETE FROM workspace_cleanup WHERE root = ? AND name = ?"
                    " AND lock_run_id IS NULL AND status IN"
                    " ('preserved', 'eligible', 'blocked')",
                    (root, n),
                )

    async def _enforce_archive_cap(self, run: RunState) -> None:
        """Measure the archive root and, when allowed, prune the oldest archives
        of finished instances until it fits `max_archive_bytes`."""
        s = self.settings
        archive = s.workspace_cleanup_archive_root
        if not archive or self._archive_problem:
            return
        cap = s.workspace_cleanup_max_archive_bytes
        try:
            run.archive_bytes = await asyncio.to_thread(_tree_bytes, archive)
            if (
                run.archive_bytes > cap
                and s.workspace_cleanup_prune_archives
                and not run.dry_run
            ):
                run.archive_bytes = await self._prune_archives(
                    run, archive, run.archive_bytes, cap
                )
        except OSError:
            run.skipped.append("archive root: unreadable")
            return
        if run.archive_bytes > cap:
            why = (
                "prune_disabled"
                if not s.workspace_cleanup_prune_archives
                else "dry_run"
                if run.dry_run
                else "nothing_prunable"
            )
            run.skipped.append(
                f"archive root: over_cap ({run.archive_bytes} of {cap} bytes, {why})"
            )

    async def _prune_archives(
        self, run: RunState, archive: str, total: int, cap: int
    ) -> int:
        async with self.db.read() as conn:
            async with conn.execute(
                "SELECT id FROM instances WHERE state != 'terminated'"
            ) as cur:
                keep = {r["id"] for r in await cur.fetchall()}
            async with conn.execute(
                "SELECT name FROM workspace_cleanup WHERE status != 'cleaned'"
            ) as cur:
                keep |= {r["name"] for r in await cur.fetchall()}
        dev = os.lstat(archive).st_dev
        for _, iid, rid, size in sorted(
            await asyncio.to_thread(_archive_runs, archive)
        ):
            if total <= cap:
                break
            if iid in keep:
                continue
            parent = os.path.join(archive, iid)
            try:
                await asyncio.to_thread(remove_tree, parent, rid, dev, self.mounts)
            except (Unsafe, OSError) as exc:
                run.skipped.append(f"archive {iid}/{rid}: prune_failed")
                log.error("archive prune failed (%s)", wa.sanitize(exc))
                continue
            with contextlib.suppress(OSError):
                os.rmdir(parent)
            log.info("pruned archive %s/%s (%d bytes) over the cap", iid, rid, size)
            total -= size
        return total

    async def _retry_due(self, run: RunState, cand: Candidate, prev: dict) -> bool:
        """Whether an automatic run retries a directory past `max_attempts`: once
        its backoff elapsed, or at once when a probe shows its blocker changed."""
        s = self.settings
        last = service.parse_ts(prev["attempted_at"])
        if last is None:
            return True
        over = min(prev["attempts"] - s.workspace_cleanup_max_attempts, 16)
        backoff = min(s.workspace_cleanup_interval_s * 2**over, MAX_RETRY_BACKOFF_S)
        if (self.db.now() - last).total_seconds() >= backoff:
            return True
        if cand.resume or prev["reason"] not in PROBED:
            return False
        return await self._probe(run, cand) != prev["reason"]

    async def _probe(self, run: RunState, cand: Candidate) -> str | None:
        """Read-only: the blocker `_real` would meet first, in its order."""
        try:
            tree = await asyncio.to_thread(measure, cand.root, cand.dir, self.uid)
        except Unsafe as exc:
            return exc.code
        except OSError:
            return "permission_denied"
        if tree.unremovable_dir:
            return "permission_denied"
        if problem := await self._references(cand.name, cand.paths(), cand):
            return problem
        return "low_disk" if run.low_disk else None

    async def _settle_tombstones(
        self, root: str, now: str, instances: dict[str, dict]
    ) -> None:
        """Rename back a leftover tombstone whose deletion never started and
        that no live lease holds (another process may be working on it). One of a
        slot stays: a later instance may own the slot's name, so the run takes the
        leftover where it is.

        The lease is read fresh for each tombstone, never from the run's scan
        snapshot: a concurrent run leases and renames after that snapshot."""
        try:
            entries = await asyncio.to_thread(_list_dir, root)
        except OSError:
            return
        for name, _ in entries:
            if not name.startswith(TOMBSTONE):
                continue
            original = name.removeprefix(TOMBSTONE)
            if not UUID_RE.match(original) or _slot_dir(instances.get(original)):
                continue
            async with (
                self.db.read() as conn,
                conn.execute(
                    "SELECT reason, lock_run_id, lock_expires_at FROM workspace_cleanup"
                    " WHERE root = ? AND name = ?",
                    (root, original),
                ) as cur,
            ):
                row = await cur.fetchone()
            if row and row["reason"] in DELETING:
                continue
            if row and row["lock_run_id"] and (row["lock_expires_at"] or "") > now:
                continue
            await asyncio.to_thread(_restore_tombstone, root, name, original)

    # -- one candidate ----------------------------------------------------------

    async def _process(self, run: RunState, cand: Candidate) -> None:
        if run.dry_run:
            outcome = await self._dry(run, cand)
            await self._finish(
                run, cand.root, cand.name, cand.name, cand.pool.name, outcome
            )
            return
        prev = await self._lease(run, cand)
        if prev is None:
            return  # another run holds it, or it is already cleaned
        tomb = TOMBSTONE + cand.name
        if cand.resume:
            outcome = await self._resume(run, cand, tomb)
        else:
            outcome = await self._real(run, cand, tomb, prev)
        if outcome is None:
            return
        await self._finish(
            run,
            cand.root,
            cand.name,
            cand.name,
            cand.pool.name,
            outcome,
            dirname=cand.dir,
        )

    async def _dry(self, run: RunState, cand: Candidate) -> Outcome:
        path = os.path.join(cand.root, cand.dir)
        problem = await self._references(cand.name, cand.paths(), cand)
        if problem:
            return Outcome(S.BLOCKED, problem)
        try:
            tree = await asyncio.to_thread(measure, cand.root, cand.dir, self.uid)
        except Unsafe as exc:
            return Outcome(S.BLOCKED, exc.code, error=exc.detail or None)
        except OSError as exc:
            return Outcome(S.BLOCKED, "permission_denied", error=wa.sanitize(exc))
        if tree.unremovable_dir:
            return Outcome(
                S.BLOCKED, "permission_denied", tree.bytes, error="dir_not_writable"
            )
        try:
            found = await asyncio.to_thread(wa.scan, Path(path), self.git)
        except wa.ArchiveError as exc:
            return Outcome(S.BLOCKED, exc.code, tree.bytes, error=exc.detail or None)
        if run.low_disk:
            return Outcome(S.BLOCKED, "low_disk", tree.bytes)
        if found.has_wip and self._archive_problem:
            return Outcome(S.BLOCKED, self._archive_problem, tree.bytes)
        run.bytes_estimated += tree.bytes
        return Outcome(
            S.ELIGIBLE, "wip_found" if found.has_wip else "no_wip", tree.bytes
        )

    async def _real(
        self, run: RunState, cand: Candidate, tomb: str, prev: dict
    ) -> Outcome | None:
        root, name = cand.root, cand.dir
        # Ownership / readability before anything moves (spec 3.3).
        try:
            tree = await asyncio.to_thread(measure, root, name, self.uid)
        except Unsafe as exc:
            return Outcome(S.BLOCKED, exc.code, error=exc.detail or None)
        except OSError as exc:
            return Outcome(S.BLOCKED, "permission_denied", error=wa.sanitize(exc))
        if tree.unremovable_dir:
            return Outcome(
                S.BLOCKED, "permission_denied", tree.bytes, error="dir_not_writable"
            )
        try:
            rfd = _open_dir(root, None)
        except OSError as exc:
            return Outcome(S.BLOCKED, "root_invalid", error=wa.sanitize(exc))
        try:
            try:
                os.rename(name, tomb, src_dir_fd=rfd, dst_dir_fd=rfd)
            except FileNotFoundError:
                await self._release(run, cand, prev)
                return None  # someone else finished it: nothing to do
            except OSError as exc:
                return Outcome(S.BLOCKED, "path_changed", error=wa.sanitize(exc))
            try:
                outcome = await self._locked(run, cand, tomb)
            except asyncio.CancelledError:
                if not cand.deleting:
                    with contextlib.suppress(OSError):
                        _rename_back(rfd, tomb, name)
                raise
            except Exception as exc:
                log.error(
                    "workspace cleanup of %s failed (%s)",
                    name,
                    wa.sanitize(exc),
                )
                outcome = (
                    Outcome(S.FAILED, "delete_error", error=wa.sanitize(exc))
                    if cand.deleting
                    else Outcome(S.BLOCKED, "internal_error", error=wa.sanitize(exc))
                )
            if outcome.status in (S.BLOCKED, S.PRESERVED):
                try:
                    _rename_back(rfd, tomb, name)
                except OSError as exc:
                    outcome.reason = "path_changed"
                    outcome.error = wa.sanitize(exc)
            return outcome
        finally:
            os.close(rfd)

    async def _locked(self, run: RunState, cand: Candidate, tomb: str) -> Outcome:
        """The directory is at its tombstone: revalidate, archive, delete."""
        root = cand.root
        tomb_path = os.path.join(root, tomb)
        problem = await self._revalidate(cand, cand.paths(tomb))
        if problem:
            return Outcome(S.BLOCKED, problem)
        try:
            tree = await asyncio.to_thread(measure, root, tomb, self.uid)
        except Unsafe as exc:
            return Outcome(S.BLOCKED, exc.code, error=exc.detail or None)
        except OSError as exc:
            return Outcome(S.BLOCKED, "permission_denied", error=wa.sanitize(exc))
        if tree.unremovable_dir:
            return Outcome(
                S.BLOCKED, "permission_denied", tree.bytes, error="dir_not_writable"
            )
        try:
            found = await asyncio.to_thread(wa.scan, Path(tomb_path), self.git)
        except wa.ArchiveError as exc:
            return Outcome(S.BLOCKED, exc.code, tree.bytes, error=exc.detail or None)
        run.bytes_estimated += tree.bytes
        if run.low_disk:
            return await self._low_disk(run, cand, tomb, found, tree)
        archive_path: str | None = None
        if found.has_wip:
            if self._archive_problem:
                return Outcome(S.BLOCKED, self._archive_problem, tree.bytes)
            assert self.settings.workspace_cleanup_archive_root
            budget = self.settings.workspace_cleanup_max_archive_bytes
            try:
                used = await asyncio.to_thread(
                    _tree_bytes, self.settings.workspace_cleanup_archive_root
                )
            except OSError as exc:
                return Outcome(
                    S.BLOCKED, "archive_error", tree.bytes, error=wa.sanitize(exc)
                )
            room = budget - used
            if room <= 0:
                return Outcome(S.BLOCKED, "archive_cap_reached", tree.bytes)
            try:
                final = await asyncio.to_thread(
                    wa.archive,
                    Path(tomb_path),
                    found,
                    Path(self.settings.workspace_cleanup_archive_root),
                    cand.name,
                    run.id,
                    ts(self.db.now()),
                    self.git,
                    max_bytes=min(budget, room),
                    min_free=self.settings.workspace_cleanup_low_disk_bytes,
                    writer=self.writer,
                )
            except wa.ArchiveError as exc:
                code = exc.code
                if code == "archive_too_large" and room < budget:
                    code = "archive_cap_reached"
                return Outcome(S.BLOCKED, code, tree.bytes, error=exc.detail or None)
            archive_path = str(final)
        # Deletion starts: from here a leftover tombstone is finished, never restored.
        cand.deleting = True
        await self._mark_deleting(run, cand, tree.bytes, archive_path)
        return await self._delete(run, cand, tomb, tree.bytes, archive_path)

    async def _resume(self, run: RunState, cand: Candidate, tomb: str) -> Outcome:
        root = cand.root
        problem = await self._revalidate(cand, cand.paths(cand.name))
        if problem:
            # The reason keeps saying that deletion started: the tree is partial.
            return Outcome(S.FAILED, "delete_interrupted", error=problem)
        # Reuse the archive path recorded when deletion started so a later
        # finish keeps reason=archived and events say archived=true.
        archive_path: str | None = None
        estimated: int | None = None
        async with (
            self.db.read() as conn,
            conn.execute(
                "SELECT archive_path, bytes_estimated FROM workspace_cleanup"
                " WHERE root = ? AND name = ?",
                (root, cand.name),
            ) as cur,
        ):
            row = await cur.fetchone()
        if row is not None:
            archive_path = row["archive_path"]
            estimated = row["bytes_estimated"]
        return await self._delete(run, cand, tomb, estimated, archive_path)

    async def _delete(
        self,
        run: RunState,
        cand: Candidate,
        tomb: str,
        estimated: int | None,
        archive_path: str | None,
    ) -> Outcome:
        root = cand.root
        before = free_bytes(root)
        try:
            dev = os.lstat(root).st_dev
            await asyncio.to_thread(remove_tree, root, tomb, dev, self.mounts)
        except Unsafe as exc:
            return Outcome(
                S.FAILED,
                "delete_error",
                estimated,
                archive_path=archive_path,
                error=" ".join(filter(None, (exc.code, exc.detail))),
            )
        except OSError as exc:
            return Outcome(
                S.FAILED,
                "delete_error",
                estimated,
                archive_path=archive_path,
                error=wa.sanitize(exc),
            )
        after = free_bytes(root)
        freed = (
            max(0, after - before) if before is not None and after is not None else 0
        )
        run.bytes_freed += freed
        reason = "archived" if archive_path else "no_wip"
        return Outcome(S.CLEANED, reason, estimated, freed, archive_path)

    async def _low_disk(
        self, run: RunState, cand: Candidate, tomb: str, found: wa.Scan, tree: Tree
    ) -> Outcome:
        """No archive and no full delete; prune caches only when nothing is unique."""
        if found.has_wip or not found.cache_dirs:
            return Outcome(S.BLOCKED, "low_disk", tree.bytes)
        root = cand.root
        before = free_bytes(root)
        try:
            dev = os.lstat(root).st_dev
            await asyncio.to_thread(
                prune_caches, root, tomb, found.cache_dirs, dev, self.mounts
            )
        except Unsafe as exc:
            return Outcome(
                S.BLOCKED,
                "low_disk",
                tree.bytes,
                error=" ".join(filter(None, (exc.code, exc.detail))),
            )
        except OSError as exc:
            return Outcome(S.BLOCKED, "low_disk", tree.bytes, error=wa.sanitize(exc))
        after = free_bytes(root)
        freed = (
            max(0, after - before) if before is not None and after is not None else 0
        )
        run.bytes_freed += freed
        return Outcome(S.BLOCKED, "low_disk", tree.bytes, freed)

    # -- checks -------------------------------------------------------------------

    async def _revalidate(self, cand: Candidate, paths: list[str]) -> str | None:
        """Fresh DB read under the tombstone: state and references."""
        try:
            async with self.db.read() as conn:
                ended = await _ended(conn, cand)
        except Exception:
            return "db_error"
        if not ended:
            return "state_changed"
        return await self._references(cand.name, paths, cand)

    async def _references(
        self, name: str, paths: list[str], cand: Candidate | None = None
    ) -> str | None:
        """What still uses instance `name` or `paths`. For a slot directory (`cand`)
        the agents of every instance that had the slot count."""
        ref = cand.slot and HOST_REF_PREFIX + cand.slot if cand else None
        try:
            async with self.db.read() as conn:
                async with conn.execute(
                    "SELECT a.state, i.pool, (SELECT count(*) FROM tasks t WHERE"
                    " t.state = 'claimed' AND t.assignee_agent_id = a.id) AS claimed"
                    " FROM agents a LEFT JOIN instances i ON i.id = a.instance_id"
                    " WHERE a.instance_id = ? OR i.provider_ref = ?",
                    (name, ref),
                ) as cur:
                    agents = [
                        a
                        for a in await cur.fetchall()
                        if not (cand and a["pool"] in cand.elsewhere)
                    ]
                pools = await service.list_pools(conn)
        except Exception:
            return "db_error"
        if any(a["claimed"] for a in agents):
            return "task_claimed"
        if any(a["state"] in ("active", "draining") for a in agents):
            return "agent_active"
        for p in _pool_paths(pools, include_roots=True):
            if any(_within(p, path) for path in paths):
                return "shared_path"
        for target in self._local_targets:
            lister = getattr(target, "mount_sources", None)
            if lister is None:
                return "container_check_unavailable"
            try:
                sources = await asyncio.wait_for(lister(), TARGET_TIMEOUT_S)
            except (TargetError, TimeoutError):
                return "container_check_unavailable"
            for m in sources:
                src = _norm(m.source)
                if any(_within(src, path) for path in paths):
                    return "container_mount"
                if self._managed_root and self._own_mount(m, self._managed_root):
                    continue  # this container's own mount of the whole root
                if m.running and any(_within(path, src) for path in paths):
                    return "container_mount"
        try:
            mounts = await asyncio.to_thread(self.mounts)
        except OSError:
            return "mounts_unreadable"
        if any(_within(m, path) for m in mounts for path in paths):
            return "mount_present"
        try:
            busy = await asyncio.to_thread(process_refs, self.proc, paths)
        except OSError:
            return "mounts_unreadable"
        return "process_reference" if busy else None

    # -- audit ----------------------------------------------------------------------

    async def _lease(self, run: RunState, cand: Candidate) -> dict | None:
        """Take the audit row's lease if the instance is still terminated; return
        the previous status and reason, or None to skip the candidate."""
        s = self.settings
        async with self.db.write() as tx:
            ended = await _ended(tx.conn, cand)
            async with tx.conn.execute(
                "SELECT status, reason, lock_run_id, lock_expires_at FROM workspace_cleanup"
                " WHERE root = ? AND name = ?",
                (cand.root, cand.name),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                if row["status"] == S.CLEANED:
                    return None
                held = row["lock_run_id"] and row["lock_run_id"] != run.id
                if held and row["lock_expires_at"] > ts(tx.now):
                    return None
            if not ended:
                await _put(
                    tx,
                    run.id,
                    cand.root,
                    cand.name,
                    instance_id=cand.name,
                    pool=cand.pool.name,
                    status=S.BLOCKED,
                    reason="state_changed",
                )
                run.counts[S.BLOCKED] += 1
                return None
            expires = tx.now + timedelta(seconds=s.workspace_cleanup_run_timeout_s)
            prev = {"status": row["status"], "reason": row["reason"]} if row else None
            await _put(
                tx,
                run.id,
                cand.root,
                cand.name,
                attempts=1,
                instance_id=cand.name,
                pool=cand.pool.name,
                status=row["status"] if row else S.ELIGIBLE,
                reason=row["reason"] if row else "in_progress",
                lock_run_id=run.id,
                lock_expires_at=ts(expires),
                attempted_at=ts(tx.now),
            )
        return prev or {"status": S.ELIGIBLE, "reason": "in_progress"}

    async def _release(self, run: RunState, cand: Candidate, prev: dict) -> None:
        async with self.db.write() as tx:
            await _put(
                tx,
                run.id,
                cand.root,
                cand.name,
                status=prev["status"],
                reason=prev["reason"],
                lock_run_id=None,
                lock_expires_at=None,
            )

    async def _mark_deleting(
        self, run: RunState, cand: Candidate, estimated: int, archive_path: str | None
    ) -> None:
        async with self.db.write() as tx:
            await _put(
                tx,
                run.id,
                cand.root,
                cand.name,
                status=S.FAILED,
                reason="delete_interrupted",
                bytes_estimated=estimated,
                archive_path=archive_path,
                error=None,
            )

    async def _touch(self, run: RunState, root: str, name: str) -> None:
        async with self.db.write() as tx:
            await tx.conn.execute(
                "UPDATE workspace_cleanup SET last_run_id = ?, updated_at = ?"
                " WHERE root = ? AND name = ?",
                (run.id, ts(tx.now), root, name),
            )

    async def _finish(
        self,
        run: RunState,
        root: str,
        name: str,
        instance_id: str | None,
        pool: str | None,
        outcome: Outcome,
        *,
        event: bool = True,
        dirname: str | None = None,
    ) -> None:
        run.counts[outcome.status] += 1
        async with self.db.write() as tx:
            cols: dict[str, Any] = {
                "instance_id": instance_id,
                "pool": pool,
                "status": outcome.status,
                "reason": outcome.reason,
                "error": outcome.error,
                "lock_run_id": None,
                "lock_expires_at": None,
            }
            if outcome.bytes_estimated is not None:
                cols["bytes_estimated"] = outcome.bytes_estimated
            if outcome.bytes_freed is not None:
                cols["bytes_freed"] = outcome.bytes_freed
            if outcome.archive_path is not None:
                cols["archive_path"] = outcome.archive_path
            if outcome.status == S.CLEANED:
                cols["cleaned_at"] = ts(tx.now)
            decision = outcome.decision
            terminal = False
            if (
                not run.dry_run
                and outcome.status == S.BLOCKED
                and outcome.reason in TERMINAL
            ):
                async with tx.conn.execute(
                    "SELECT attempts FROM workspace_cleanup WHERE root = ? AND name = ?",
                    (root, name),
                ) as cur:
                    row = await cur.fetchone()
                attempts = row["attempts"] if row else 0
                if attempts >= self.settings.workspace_cleanup_max_attempts:
                    terminal = True
                    decision = _decision(
                        os.path.join(root, dirname or name),
                        outcome.reason,
                        outcome.error,
                        attempts,
                    )
            if not run.dry_run or decision:
                cols["terminal"] = int(terminal)
                cols["decision"] = decision
            await _put(tx, run.id, root, name, **cols)
            if (
                event
                and not run.dry_run
                and instance_id
                and outcome.status
                in (
                    S.CLEANED,
                    S.BLOCKED,
                    S.FAILED,
                )
            ):
                await record(
                    tx,
                    run.actor,
                    "instance",
                    instance_id,
                    f"workspace.{outcome.status}",
                    {
                        "run_id": run.id,
                        "reason": outcome.reason,
                        "bytes_estimated": outcome.bytes_estimated,
                        "bytes_freed": outcome.bytes_freed,
                        "archived": outcome.archive_path is not None,
                    },
                )


def _log_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        log.error("workspace cleanup run failed (%s)", wa.sanitize(exc))


def _exists(name: str, dir_fd: int) -> bool:
    try:
        os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    return True


def _slot_dir(inst: dict | None) -> str | None:
    """The directory name of a host-supervised instance: its slot."""
    ref = inst["provider_ref"] if inst else None
    if not ref or not ref.startswith(HOST_REF_PREFIX):
        return None
    slot = slot_from_ref(ref)
    return slot if SLOT_RE.fullmatch(slot) else None


def _last_of_slot(
    instances: dict[str, dict], elsewhere: Collection[str]
) -> dict[str, dict]:
    """Slot directory -> the instance it belongs to: successive instances reuse a
    slot, so a live one wins, then the one that ended last."""
    last: dict[str, tuple[tuple[bool, str], dict]] = {}
    for inst in instances.values():
        slot = _slot_dir(inst)
        if slot is None or inst["pool"] in elsewhere:
            continue
        key = (inst["state"] != "terminated", inst["terminated_at"] or "~")
        if slot not in last or key > last[slot][0]:
            last[slot] = (key, inst)
    return {slot: inst for slot, (_, inst) in last.items()}


async def _ended(conn: aiosqlite.Connection, cand: Candidate) -> bool:
    """Whether the candidate's instance is stored as terminated and, for a slot
    directory, no other instance has the slot or, unless it is a leftover tombstone,
    ended later: the directory would be that one's. Under the lease this stays true,
    `host_supervisor.sync` hands out no slot being cleaned."""
    async with conn.execute(
        "SELECT id, pool, provider_ref, state, terminated_at FROM instances"
        " WHERE id = ? OR provider_ref = ?",
        (cand.name, cand.slot and HOST_REF_PREFIX + cand.slot),
    ) as cur:
        rows = {r["id"]: dict(r) for r in await cur.fetchall()}
    own = rows.get(cand.name)
    if own is None or own["state"] != "terminated":
        return False
    leftover = cand.dir.startswith(TOMBSTONE)
    return cand.slot is None or all(
        r["pool"] in cand.elsewhere
        or (
            r["state"] == "terminated"
            and (
                leftover or (r["terminated_at"] or "~") <= (own["terminated_at"] or "")
            )
        )
        for r in rows.values()
        if r is not own
    )


def _rename_back(rfd: int, tomb: str, name: str) -> None:
    if name == tomb:  # a leftover taken where it was
        return
    if _exists(name, rfd):
        raise FileExistsError(errno.EEXIST, "exists")
    os.rename(tomb, name, src_dir_fd=rfd, dst_dir_fd=rfd)


def _restore_tombstone(root: str, tomb: str, original: str) -> None:
    with contextlib.suppress(OSError):
        rfd = _open_dir(root, None)
        try:
            if not _exists(original, rfd):
                os.rename(tomb, original, src_dir_fd=rfd, dst_dir_fd=rfd)
        finally:
            os.close(rfd)


def _list_dir(root: str) -> list[tuple[str, bool]]:
    rfd = _open_dir(root, None)
    try:
        with os.scandir(rfd) as it:
            return sorted((e.name, e.is_dir(follow_symlinks=False)) for e in it)
    finally:
        os.close(rfd)


def _pool_paths(pools: list[Pool], *, include_roots: bool) -> list[str]:
    paths: list[str] = []
    for p in pools:
        w = p.worker
        if w is None:
            continue
        candidates = [w.checkpoint_dir, w.workspace_recovery_dir]
        if include_roots:
            candidates.append(w.workspaces_root)
        paths += [os.path.normpath(c) for c in candidates if c]
    return paths


async def _put(
    tx: Tx, run_id: str, root: str, name: str, *, attempts: int = 0, **cols: Any
) -> None:
    """Upsert one audit row; `attempts` is added to the stored count."""
    cols = {**cols, "last_run_id": run_id, "updated_at": ts(tx.now)}
    names = list(cols)
    await tx.conn.execute(
        "INSERT INTO workspace_cleanup (root, name, first_seen_at, attempts, "  # noqa: S608 - code-controlled columns
        + ", ".join(names)
        + ") VALUES (?, ?, ?, ?, "
        + ", ".join("?" for _ in names)
        + ") ON CONFLICT (root, name) DO UPDATE SET attempts = attempts + excluded.attempts, "
        + ", ".join(f"{n} = excluded.{n}" for n in names),
        (
            root,
            name,
            ts(tx.now),
            attempts,
            *(str(v) if isinstance(v, S) else v for v in cols.values()),
        ),
    )


# ---------------------------------------------------------------------------
# Reads for the API


def _entry(row: aiosqlite.Row) -> WorkspaceCleanupEntry:
    return WorkspaceCleanupEntry.model_validate(dict(row))


def _run(row: aiosqlite.Row) -> WorkspaceCleanupRun:
    data = dict(row)
    data["dry_run"] = bool(data["dry_run"])
    data["low_disk"] = bool(data["low_disk"])
    data["skipped"] = json.loads(data["skipped"])
    return WorkspaceCleanupRun.model_validate(data)


async def get_run(
    conn: aiosqlite.Connection, run_id: str
) -> WorkspaceCleanupRun | None:
    async with conn.execute(
        "SELECT * FROM workspace_cleanup_runs WHERE id = ?", (run_id,)
    ) as cur:
        row = await cur.fetchone()
    return _run(row) if row else None


async def list_entries(
    conn: aiosqlite.Connection, status: S | None, limit: int, offset: int
) -> WorkspaceCleanupPage:
    wanted = str(status) if status else None
    async with conn.execute(
        "SELECT count(*) AS n FROM workspace_cleanup WHERE ? IS NULL OR status = ?",
        (wanted, wanted),
    ) as cur:
        row = await cur.fetchone()
    total = row["n"] if row else 0
    async with conn.execute(
        "SELECT * FROM workspace_cleanup WHERE ? IS NULL OR status = ?"
        " ORDER BY updated_at DESC, name LIMIT ? OFFSET ?",
        (wanted, wanted, limit, offset),
    ) as cur:
        items = [_entry(r) for r in await cur.fetchall()]
    return WorkspaceCleanupPage(total=total, items=items)


def cleanup_settings(s: Settings) -> WorkspaceCleanupSettings:
    return WorkspaceCleanupSettings(
        enabled=s.workspace_cleanup_enabled,
        dry_run=s.workspace_cleanup_dry_run,
        archive_root=s.workspace_cleanup_archive_root,
        min_age_hours=s.workspace_cleanup_min_age_hours,
        interval_s=s.workspace_cleanup_interval_s,
        run_timeout_s=s.workspace_cleanup_run_timeout_s,
        max_instances=s.workspace_cleanup_max_instances,
        max_archive_bytes=s.workspace_cleanup_max_archive_bytes,
        prune_archives=s.workspace_cleanup_prune_archives,
        max_attempts=s.workspace_cleanup_max_attempts,
        low_disk_bytes=s.workspace_cleanup_low_disk_bytes,
    )


async def summary(
    conn: aiosqlite.Connection, settings: Settings, running: bool
) -> WorkspaceCleanupSummary:
    async with conn.execute(
        "SELECT * FROM workspace_cleanup_runs ORDER BY started_at DESC, id LIMIT 1"
    ) as cur:
        last = await cur.fetchone()
    counts = dict.fromkeys(S, 0)
    estimated = freed = 0
    async with conn.execute(
        "SELECT status, count(*) AS n, sum(coalesce(bytes_estimated, 0)) AS est,"
        " sum(coalesce(bytes_freed, 0)) AS freed FROM workspace_cleanup GROUP BY status"
    ) as cur:
        for r in await cur.fetchall():
            counts[S(r["status"])] = r["n"]
            if r["status"] == S.CLEANED:
                freed += r["freed"]
            elif r["status"] != S.PRESERVED:
                estimated += r["est"]
    async with conn.execute(
        "SELECT coalesce(sum(bytes_estimated), 0) AS n FROM workspace_cleanup"
        " WHERE status IN ('blocked', 'failed')"
    ) as cur:
        held = await cur.fetchone()
    archive_bytes = last["archive_bytes"] if last else None
    async with conn.execute(
        "SELECT * FROM workspace_cleanup WHERE status IN ('blocked', 'failed')"
        " ORDER BY updated_at DESC, name LIMIT 10"
    ) as cur:
        problems = [_entry(r) for r in await cur.fetchall()]
    return WorkspaceCleanupSummary(
        settings=cleanup_settings(settings),
        running=running,
        last_run=_run(last) if last else None,
        counts=counts,
        bytes_estimated=estimated,
        bytes_freed=freed,
        archive_bytes=archive_bytes,
        archive_over_cap=archive_bytes is not None
        and archive_bytes > settings.workspace_cleanup_max_archive_bytes,
        blocked_bytes=held["n"] if held else 0,
        problems=problems,
    )
