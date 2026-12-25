"""TTL of a finished task's live workspace on a native worker (task-workspace spec 3.8).

The API may not share this host's filesystem, so the worker sweeps its own registered
root, `<workspaces_root>/<instance>/task-workspaces`, between claims: no claim of this
instance can start while the sweep runs. Argus decides which tasks are expired (its
clock, its task state, its lease grants); the worker removes a workspace only when it
also proves it clean and fully published. Everything else stays:

- an id Argus does not know, or a task that is not terminal, leased, still saving a
  checkpoint, or terminal for less than `task_workspace.retain_days` (0: off);
- a workspace that is a symlink, a mount, holds a mount, resolves outside the root,
  or encloses the checkpoint or recovery store;
- local-only commits, staged, unstaged or untracked files (`unpublished`), and a
  workspace that cannot be read or proven clean (`unreadable`).

A removal renames the workspace to a hidden tombstone in the same directory first,
so a crash leaves either the untouched workspace or a tombstone the next sweep
finishes. Checkpoints, preservations and archives live outside that directory and are
never touched.

The same pass, under the same lock, reclaims proven dependency and tool caches of
terminal tasks before their TTL (`cachereclaim.py`, spec 3.8.1).
"""

import asyncio
import contextlib
import fcntl
import logging
import os
import re
import secrets
import shutil
import stat
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Literal, Protocol

from argus_core.fleet import (
    WORKSPACE_RETENTION_BATCH,
    WorkspaceCacheReport,
    WorkspaceCacheResult,
    WorkspaceRetentionOutcome,
    WorkspaceRetentionReport,
    WorkspaceRetentionResult,
    WorkspaceRetentionVerdict,
    WorkspaceRetentionVerdicts,
)

from argus_worker.workspace.cachereclaim import CacheReclaim, CacheReclaimMode
from argus_worker.workspace.checkout import TASK_WORKSPACES_DIR, check_workspace_clean
from argus_worker.workspace.git import GitRunner, default_git

log = logging.getLogger("argus_worker")

INTERVAL_S = 3600.0
# Disk pressure runs one part of a sweep at a time (disk-pressure spec 3.3).
Phase = Literal["caches", "expire"]
LOCK_NAME = ".argus-task-workspace-retention.lock"
TOMBSTONE_PREFIX = ".ttl-expired-"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_TOMBSTONE = re.compile(
    rf"^{re.escape(TOMBSTONE_PREFIX)}"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-[0-9a-f]{8}$"
)


class RetentionApi(Protocol):
    """The `ArgusClient` calls the sweep makes."""

    async def workspace_retention(
        self, task_ids: list[str]
    ) -> WorkspaceRetentionVerdicts: ...

    async def workspace_retention_report(
        self, report: WorkspaceRetentionReport
    ) -> None: ...

    async def workspace_cache_report(self, report: WorkspaceCacheReport) -> None: ...


def read_mounts() -> list[str]:
    """Mount points this process sees (`/proc/self/mountinfo`, octal escapes undone).
    Unreadable: raises, so the caller removes nothing."""
    points = []
    with open("/proc/self/mountinfo", encoding="utf-8") as fh:
        for line in fh:
            fields = line.split(" ")
            if len(fields) > 4:
                points.append(
                    re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
                )
    return points


def _lstat(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _real_dir(st: os.stat_result | None) -> bool:
    return st is not None and stat.S_ISDIR(st.st_mode)


def acted_on(outcomes: dict[str, int]) -> int:
    """Workspaces a sweep removed something from, or tried to (in a disk-pressure dry
    run: would have); those it only looked at do not count."""
    return sum(
        outcomes.get(key, 0)
        for key in (
            "clean",
            "remove_failed",
            "cache_reclaimed",
            "cache_remove_failed",
            "dry_run_clean",
            "dry_run_cache_dry_run",
        )
    )


def _inside(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


class WorkspaceRetention:
    """One instance's TTL sweep; `maybe_sweep` runs at most once per `interval_s`."""

    def __init__(
        self,
        client: RetentionApi,
        *,
        group_dir: str,
        protected: Collection[str | None] = (),
        interval_s: float = INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        mounts: Callable[[], list[str]] = read_mounts,
        git: GitRunner = default_git,
        cache_reclaim: CacheReclaimMode = "on",
    ) -> None:
        self.client = client
        self.group_dir = os.path.abspath(group_dir)
        self.root = os.path.join(self.group_dir, TASK_WORKSPACES_DIR)
        # Checkpoint and recovery stores: a workspace that encloses one is never removed.
        self.protected = [os.path.realpath(p) for p in protected if p]
        self.interval_s = interval_s
        self.clock = clock
        self.mounts = mounts
        self.git = git
        self._last: float | None = None
        self._cache_scans = 0
        self._cache_deferred = 0  # left for a later pass by the per-pass cap
        self.caches = CacheReclaim(
            group_dir=self.group_dir,
            mode=cache_reclaim,
            protected=self.protected,
            mounts=mounts,
            git=git,
        )

    async def maybe_sweep(self, held: Collection[str] = ()) -> dict[str, int] | None:
        now = self.clock()
        if self._last is not None and now - self._last < self.interval_s:
            return None
        self._last = now
        try:
            return await self.sweep(held)
        except Exception:
            log.exception("task workspace retention failed")
            return None

    async def sweep(
        self,
        held: Collection[str] = (),
        *,
        dry_run: bool = False,
        stop: Callable[[int], bool] | None = None,
        phase: Phase | None = None,
    ) -> dict[str, int]:
        """One pass; returns the outcome counts. `held`: task ids this worker holds
        now, never touched whatever Argus says. Disk pressure (disk-pressure spec
        3.3) may pass `phase` to run only the cache reclaim or only the expiry,
        `dry_run`, which proves each candidate but removes, purges and reports
        nothing (counted `dry_run_<outcome>`), and `stop`, asked before each
        workspace with the number acted on so far (`acted_on`), which ends the pass
        early. `cache_deferred` counts those the cache reclaim's per-pass cap left."""
        lock = await asyncio.to_thread(self._lock)
        if lock is None:
            return {"busy": 1}
        try:
            return await self._sweep(set(held), dry_run=dry_run, stop=stop, phase=phase)
        finally:
            os.close(lock)

    def _lock(self) -> int | None:
        """An exclusive, non-blocking lock beside the root: two processes on the same
        instance directory never sweep at once."""
        if not _real_dir(_lstat(self.group_dir)):
            return None
        fd = os.open(
            os.path.join(self.group_dir, LOCK_NAME),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        return fd

    def _root_ok(self) -> bool:
        """The root is a real directory that resolves where it says."""
        if not _real_dir(_lstat(self.root)):
            return False
        return os.path.realpath(self.root) == os.path.join(
            os.path.realpath(self.group_dir), TASK_WORKSPACES_DIR
        )

    def _listing(self) -> tuple[list[str], list[str]]:
        names = sorted(os.listdir(self.root))
        tasks = [
            n for n in names if _UUID.match(n) and _real_dir(_lstat(self._path(n)))
        ]
        stones = [
            n for n in names if _TOMBSTONE.match(n) and _real_dir(_lstat(self._path(n)))
        ]
        return tasks, stones

    def _path(self, name: str) -> str:
        return os.path.join(self.root, name)

    async def _sweep(
        self,
        held: set[str],
        *,
        dry_run: bool = False,
        stop: Callable[[int], bool] | None = None,
        phase: Phase | None = None,
    ) -> dict[str, int]:
        outcomes: dict[str, int] = {}
        if not await asyncio.to_thread(self._root_ok):
            return outcomes
        tasks, stones = await asyncio.to_thread(self._listing)
        # A removal a crash interrupted: already proven clean. A dry run removes none.
        for stone in [] if dry_run else stones:
            if await asyncio.to_thread(self._removable, self._path(stone)) is None:
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(self._rmtree, self._path(stone))
        self._cache_scans = self._cache_deferred = 0
        if self.caches.mode != "off" and not dry_run:
            await asyncio.to_thread(self.caches.purge_trash)
        candidates = [t for t in tasks if t not in held]
        report: list[WorkspaceRetentionResult] = []
        cache_report: list[WorkspaceCacheResult] = []
        stopped = False
        for start in range(0, len(candidates), WORKSPACE_RETENTION_BATCH):
            if stopped:
                break
            batch = candidates[start : start + WORKSPACE_RETENTION_BATCH]
            verdicts = await self.client.workspace_retention(batch)
            for verdict in verdicts.items:
                if verdict.task_id not in batch:
                    continue
                # retain_days 0 turns the TTL off, not the cache reclaim.
                expired = verdicts.retain_days > 0 and verdict.verdict == "expired"
                acts = (expired and phase != "caches") or (
                    verdict.caches_reclaimable and phase != "expire"
                )
                if acts and stop is not None and stop(acted_on(outcomes)):
                    stopped = True
                    break
                if expired and phase != "caches":
                    outcome = await self._expire(verdict, held, dry_run=dry_run)
                    if outcome is not None and dry_run:
                        key = f"dry_run_{outcome}"
                        outcomes[key] = outcomes.get(key, 0) + 1
                    elif outcome is not None:
                        outcomes[outcome] = outcomes.get(outcome, 0) + 1
                        report.append(
                            WorkspaceRetentionResult(
                                task_id=verdict.task_id, outcome=outcome
                            )
                        )
                    if outcome == "clean":
                        continue
                if phase == "expire":
                    continue
                result = await self._reclaim_caches(verdict, dry_run=dry_run)
                if result is None:
                    continue
                key = f"cache_{result.outcome}"
                if dry_run:
                    key = f"dry_run_{key}"
                else:
                    cache_report.append(result)
                outcomes[key] = outcomes.get(key, 0) + 1
        if self._cache_deferred:
            outcomes["cache_deferred"] = self._cache_deferred
        for start in range(0, len(report), WORKSPACE_RETENTION_BATCH):
            items = report[start : start + WORKSPACE_RETENTION_BATCH]
            try:
                await self.client.workspace_retention_report(
                    WorkspaceRetentionReport(items=items)
                )
            except Exception as err:  # the removal stands; only the audit is lost
                log.warning("could not report task workspace retention: %s", err)
        for start in range(0, len(cache_report), WORKSPACE_RETENTION_BATCH):
            items = cache_report[start : start + WORKSPACE_RETENTION_BATCH]
            try:
                await self.client.workspace_cache_report(
                    WorkspaceCacheReport(items=items)
                )
            except Exception as err:
                log.warning("could not report task workspace caches: %s", err)
        return outcomes

    async def _reclaim_caches(
        self, verdict: WorkspaceRetentionVerdict, *, dry_run: bool
    ) -> WorkspaceCacheResult | None:
        caches = self.caches
        task_id = verdict.task_id
        if not verdict.caches_reclaimable:
            caches.forget(task_id)  # a retry may install again: scan it next time
            return None
        if caches.mode == "off" or await asyncio.to_thread(caches.settled, task_id):
            return None
        if self._cache_scans >= caches.max_tasks:
            self._cache_deferred += 1
            return None
        self._cache_scans += 1

        async def still_reclaimable() -> bool:
            again = await self.client.workspace_retention([task_id])
            return any(
                v.task_id == task_id and v.caches_reclaimable for v in again.items
            )

        return await caches.reclaim(verdict, still_reclaimable, dry_run=dry_run)

    def _removable(self, path: str) -> WorkspaceRetentionOutcome | None:
        """None when `path` may be removed; else why not. Fails closed."""
        st = _lstat(path)
        root_st = _lstat(self.root)
        if not _real_dir(st) or root_st is None or st is None:
            return "unreadable"
        if os.path.dirname(os.path.realpath(path)) != os.path.realpath(self.root):
            return "protected"  # escapes the root
        if st.st_dev != root_st.st_dev:
            return "protected"  # a mount point
        try:
            points = self.mounts()
        except OSError:
            return "unreadable"
        real = os.path.realpath(path)
        if any(_inside(os.path.realpath(p), real) for p in points if p):
            return "protected"  # holds a mount
        if any(_inside(p, real) for p in self.protected):
            return "protected"  # encloses the checkpoint or recovery store
        return None

    async def _expire(
        self, verdict: WorkspaceRetentionVerdict, held: set[str], *, dry_run: bool
    ) -> WorkspaceRetentionOutcome | None:
        task_id = verdict.task_id
        ws = self._path(task_id)
        if task_id in held:
            return None
        blocked = await asyncio.to_thread(self._removable, ws)
        if blocked is not None:
            return blocked
        if not verdict.repository_url:
            return "unreadable"  # nothing to prove the work published against
        clean = await check_workspace_clean(
            group_dir=self.group_dir,
            task_id=task_id,
            repository_url=verdict.repository_url,
            git=self.git,
        )
        if not clean.ok:
            log.info(
                "task workspace %s unreadable, left in place: %s", task_id, clean.error
            )
            return "unreadable"
        if not clean.clean:
            return "unpublished"
        if dry_run:
            return "clean"
        # Argus again, right before the removal: a retry or a running checkpoint step
        # that appeared during the checks keeps the workspace.
        again = await self.client.workspace_retention([task_id])
        if again.retain_days <= 0 or not any(
            v.task_id == task_id and v.verdict == "expired" for v in again.items
        ):
            return None
        stone = self._path(f"{TOMBSTONE_PREFIX}{task_id}-{secrets.token_hex(4)}")
        try:
            await asyncio.to_thread(self._retire, ws, stone)
        except OSError as err:
            log.warning("task workspace %s not removed: %s", task_id, err)
            return "remove_failed"
        with contextlib.suppress(OSError):
            await asyncio.to_thread(self._rmtree, stone)
        return "clean"

    def _retire(self, ws: str, stone: str) -> None:
        if self._removable(ws) is not None:
            raise OSError("the workspace changed before its removal")
        os.rename(ws, stone)

    def _rmtree(self, path: str) -> None:
        # rmtree never follows a symlink; a mount below was refused above.
        if self._removable(path) is not None:
            raise OSError("refusing to remove")
        shutil.rmtree(Path(path))
