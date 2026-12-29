"""Reclaim regenerable dependency and tool caches from a terminal task's workspace on
a native worker (task-workspace spec 3.8.1), well before the workspace TTL.

Argus says when (`caches_reclaimable`: terminal, unleased, no checkpoint step running,
the newest attempt of this worker finished its checkpoint step). The worker removes a
directory only when its content proves what it is, never by name alone:

- a Python environment: a regular `pyvenv.cfg` with a `home =` line, under a tracked
  Python manifest or lock (`pyproject.toml`, `uv.lock`, `requirements*.txt`, ...) in
  its directory or above;
- `node_modules` holding a package manager's install marker, beside a tracked
  `package.json` with a tracked lockfile in that directory or above;
- a tool cache tagged with a regular `CACHEDIR.TAG` carrying the standard signature.

Each one must also be ignored by the repository's own ignore rules, hold no tracked
file, be a real directory reached without a symlink, on the workspace's device with no
mount at or below it, and hold no nested repository, credential file or second marker
(`ambiguous`). Discovery never enters `.git`, a nested repository, a mount, or the
worker's own evidence directories (`.argus`, `.argus-delegate`). Tracked files, local
edits, task inputs (outside the workspace), checkpoints and artifacts are never touched.

A removal renames the cache into `<group>/.argus-cache-reclaim/` first, so a crash
leaves either the cache or an entry the next pass deletes; the workspace never holds a
half-deleted cache. Checkpoints save tracked and untracked work only (ignored files
are excluded), so a retry restores or reuses the same workspace and reinstalls.
"""

import asyncio
import contextlib
import logging
import os
import re
import secrets
import shutil
import stat
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, get_args

from argus_core.fleet import (
    CACHE_RECLAIM_MAX_PATHS,
    WorkspaceCacheOutcome,
    WorkspaceCacheResult,
    WorkspaceCacheSkip,
    WorkspaceRetentionVerdict,
)

from argus_worker.workspace.checkout import TASK_WORKSPACES_DIR, check_workspace_clean
from argus_worker.workspace.git import GitError, GitRunner, default_git

log = logging.getLogger("argus_worker")

CacheReclaimMode = Literal["on", "dry_run", "off"]
CACHE_RECLAIM_MODES: tuple[CacheReclaimMode, ...] = get_args(CacheReclaimMode)
TRASH_DIR = ".argus-cache-reclaim"
# Workspaces scanned per pass, and directories discovery visits per workspace: the
# pass runs between claims, so it stays short; the rest waits for the next pass.
MAX_TASKS_PER_PASS = 20
MAX_DEPTH = 8
MAX_DIRS = 20_000

CacheKind = Literal["python_env", "node_modules", "tool_cache"]
CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
NODE_MARKERS = (
    ".package-lock.json",
    ".modules.yaml",
    ".yarn-integrity",
    ".yarn-state.yml",
)
NODE_LOCKS = (
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
)
PY_MANIFESTS = (
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "pdm.lock",
    "Pipfile",
    "Pipfile.lock",
    "setup.py",
    "setup.cfg",
)
_REQUIREMENTS = re.compile(r"^requirements[\w.-]*\.(txt|in)$")
# Names that suggest a cache: reported (`ambiguous`, `symlink`, `mount`) when they
# cannot be proven, so an operator sees what stayed. Never enough on their own.
SUGGESTIVE = frozenset(
    {"node_modules", ".venv", "venv", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
)
# Evidence and handoff directories the worker writes: never searched.
EVIDENCE_DIRS = frozenset({".argus", ".argus-delegate"})
# Files that carry credentials in a package manager's or tool's own layout. Package
# payloads (`cacert.pem`, test keys) are not on this list: certifi alone would make
# every environment credential-bearing.
CREDENTIAL_FILES = frozenset(
    {
        ".npmrc",
        ".yarnrc",
        ".yarnrc.yml",
        ".pypirc",
        "pip.conf",
        "pip.ini",
        ".netrc",
        ".git-credentials",
        ".credentials.json",
        "auth.json",
        ".env",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
CREDENTIAL_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".docker", "secrets"})
_TRASH_ENTRY = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-[0-9a-f]{8}$"
)


@dataclass
class Candidate:
    rel: str
    kind: CacheKind | None = None
    skip: WorkspaceCacheSkip | None = None
    bytes: int = 0


def _lstat(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _real_dir(st: os.stat_result | None) -> bool:
    return st is not None and stat.S_ISDIR(st.st_mode)


def _regular(path: str) -> bool:
    st = _lstat(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def _inside(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _read_head(path: str, limit: int = 4096) -> bytes:
    """The first bytes of a regular file, opened without following a symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        return os.read(fd, limit)
    finally:
        os.close(fd)


def _venv_cfg(path: str) -> bool:
    cfg = os.path.join(path, "pyvenv.cfg")
    if not _regular(cfg):
        return False
    try:
        text = _read_head(cfg).decode("utf-8", "replace")
    except OSError:
        return False
    return any(re.match(r"^\s*home\s*=", line) for line in text.splitlines())


def _cachedir_tag(path: str) -> bool:
    tag = os.path.join(path, "CACHEDIR.TAG")
    if not _regular(tag):
        return False
    try:
        return _read_head(tag, len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
    except OSError:
        return False


def kind_of(path: str, name: str) -> CacheKind | Literal["ambiguous"] | None:
    """What the directory's own content proves it is; `ambiguous` when it proves
    two incompatible environment kinds at once.

    A standard `CACHEDIR.TAG` corroborates a Python environment (as `uv` writes in
    `.venv`) or `node_modules` rather than conflicting with it; the stricter
    environment kind wins so its tracked manifest is still required."""
    primary: list[CacheKind] = []
    if _venv_cfg(path):
        primary.append("python_env")
    if name == "node_modules" and any(
        _regular(os.path.join(path, m)) for m in NODE_MARKERS
    ):
        primary.append("node_modules")
    if len(primary) > 1:
        return "ambiguous"
    if primary:
        return primary[0]
    if _cachedir_tag(path):
        return "tool_cache"
    return None


def discover(ws: str, mounts: Collection[str]) -> list[Candidate]:
    """Candidate caches under the workspace `ws` (a resolved real directory), in a
    bounded walk that never follows a symlink or enters `.git`, a nested repository,
    a mount, an evidence directory or a found cache."""
    root_st = os.lstat(ws)
    found: list[Candidate] = []
    stack: list[tuple[str, int]] = [("", 0)]
    visited = 0
    while stack:
        rel, depth = stack.pop()
        here = os.path.join(ws, rel) if rel else ws
        try:
            with os.scandir(here) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            if rel:
                found.append(Candidate(rel, skip="unreadable"))
            continue
        for entry in entries:
            name = entry.name
            child = f"{rel}/{name}" if rel else name
            if name == ".git" or (not rel and name in EVIDENCE_DIRS):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                if name in SUGGESTIVE:
                    found.append(Candidate(child, skip="symlink"))
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue
            path = os.path.join(ws, child)
            if st.st_dev != root_st.st_dev or path in mounts:
                if name in SUGGESTIVE or kind_of(path, name) is not None:
                    found.append(Candidate(child, skip="mount"))
                continue
            kind = kind_of(path, name)
            if kind == "ambiguous":
                found.append(Candidate(child, skip="ambiguous"))
                continue
            if kind is not None:
                found.append(Candidate(child, kind=kind))
                continue
            if name in SUGGESTIVE:
                found.append(Candidate(child, skip="ambiguous"))
                continue
            if _lstat(os.path.join(path, ".git")) is not None:
                continue  # a nested repository is not this workspace's to judge
            visited += 1
            if depth + 1 < MAX_DEPTH and visited < MAX_DIRS:
                stack.append((child, depth + 1))
    return found


def _empty_regular(st: os.stat_result) -> bool:
    """An empty regular file holds zero bytes: no credential and no gitdir."""
    return stat.S_ISREG(st.st_mode) and st.st_size == 0


def _credential(rel_parts: list[str], name: str, st: os.stat_result) -> bool:
    if name in CREDENTIAL_DIRS:
        return True
    if name == "gh" and bool(rel_parts) and rel_parts[-1] == ".config":
        return True
    if name in CREDENTIAL_FILES:
        return not _empty_regular(st)
    return False


def inspect(
    path: str, dev: int, mounts: Collection[str]
) -> tuple[WorkspaceCacheSkip | None, int]:
    """Walk a candidate without following symlinks: its allocated bytes, or why it
    stays (`mount`, `credentials`, `ambiguous` for a nested repository)."""
    if any(_inside(m, path) for m in mounts):
        return "mount", 0
    total = 0
    stack: list[tuple[str, list[str]]] = [(path, [])]
    while stack:
        here, parts = stack.pop()
        try:
            with os.scandir(here) as it:
                entries = list(it)
        except OSError:
            return "unreadable", 0
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                return "unreadable", 0
            if st.st_dev != dev:
                return "mount", 0
            if entry.name == ".git" and not _empty_regular(st):
                return "ambiguous", 0  # a repository inside may hold local work
            if _credential(parts, entry.name, st):
                return "credentials", 0
            total += st.st_blocks * 512
            if stat.S_ISDIR(st.st_mode):
                stack.append((entry.path, [*parts, entry.name]))
    return None, total


def _z(raw: str) -> list[str]:
    return [p for p in raw.split("\0") if p]


def _ancestors(rel: str) -> list[str]:
    """The directories containing `rel`, nearest first ("" is the workspace)."""
    parts = rel.split("/")[:-1]
    return ["/".join(parts[:i]) for i in range(len(parts), -1, -1)]


def _join(directory: str, name: str) -> str:
    return f"{directory}/{name}" if directory else name


def reproducible(c: Candidate, tracked: set[str]) -> bool:
    """A tracked manifest that regenerates the cache sits beside it or above."""
    if c.kind == "tool_cache":
        return True
    dirs = _ancestors(c.rel)
    if c.kind == "python_env":
        return any(_join(d, m) in tracked for d in dirs for m in PY_MANIFESTS) or any(
            os.path.dirname(t) == d and _REQUIREMENTS.match(os.path.basename(t))
            for d in dirs
            for t in tracked
        )
    if c.kind == "node_modules":
        return _join(dirs[0], "package.json") in tracked and any(
            _join(d, lock) in tracked for d in dirs for lock in NODE_LOCKS
        )
    return False


@dataclass
class CacheReclaim:
    """One instance's cache reclaim, run inside the TTL sweep and its lock."""

    group_dir: str
    mode: CacheReclaimMode = "on"
    protected: list[str] = field(default_factory=list)
    mounts: Callable[[], list[str]] = list
    git: GitRunner = default_git
    max_tasks: int = MAX_TASKS_PER_PASS
    # Workspaces found with nothing left to reclaim, keyed by their mtimes: not
    # scanned again until they change (in memory; a restart rescans).
    _settled: dict[str, tuple[int, ...]] = field(default_factory=dict)

    @property
    def root(self) -> str:
        return os.path.join(self.group_dir, TASK_WORKSPACES_DIR)

    @property
    def trash(self) -> str:
        return os.path.join(self.group_dir, TRASH_DIR)

    def forget(self, task_id: str) -> None:
        self._settled.pop(task_id, None)

    def _stamp(self, ws: str) -> tuple[int, ...]:
        out = []
        for p in (ws, os.path.join(ws, ".git"), os.path.join(ws, ".git", "index")):
            st = _lstat(p)
            out.append(st.st_mtime_ns if st else 0)
        return tuple(out)

    def settled(self, task_id: str) -> bool:
        stamp = self._settled.get(task_id)
        return stamp is not None and stamp == self._stamp(
            os.path.join(self.root, task_id)
        )

    # -- trash ------------------------------------------------------------------

    def purge_trash(self) -> None:
        """Delete entries a crash left in the trash; they were proven before the
        rename that put them there."""
        if not _real_dir(_lstat(self.trash)):
            return
        try:
            points = [os.path.realpath(p) for p in self.mounts() if p]
        except OSError:
            return
        for name in sorted(os.listdir(self.trash)):
            path = os.path.join(self.trash, name)
            if not _TRASH_ENTRY.match(name) or not _real_dir(_lstat(path)):
                continue
            if any(_inside(p, os.path.realpath(path)) for p in points):
                continue
            with contextlib.suppress(OSError):
                shutil.rmtree(Path(path))

    def _trash_dir(self) -> str:
        st = _lstat(self.trash)
        if st is None:
            os.mkdir(self.trash, 0o700)
            st = _lstat(self.trash)
        if not _real_dir(st):
            raise OSError("the cache trash is not a real directory")
        return self.trash

    # -- one workspace ----------------------------------------------------------

    def _workspace(self, task_id: str) -> tuple[str, int] | None:
        """The workspace's resolved path and device when it is a real directory
        directly under a real root, not a mount, enclosing no protected store."""
        root = self.root
        root_st = _lstat(root)
        ws = os.path.join(root, task_id)
        st = _lstat(ws)
        if not _real_dir(root_st) or not _real_dir(st) or root_st is None or st is None:
            return None
        real_root = os.path.realpath(root)
        if real_root != os.path.join(
            os.path.realpath(self.group_dir), TASK_WORKSPACES_DIR
        ):
            return None
        real = os.path.realpath(ws)
        if os.path.dirname(real) != real_root or st.st_dev != root_st.st_dev:
            return None
        if any(_inside(p, real) for p in self.protected):
            return None
        return real, st.st_dev

    def _locate(
        self, task_id: str
    ) -> tuple[str, int, tuple[int, ...], list[str]] | str | None:
        """The workspace, its device, its stamp and the mount points; None when it is
        gone, else a reason it cannot be judged."""
        if _lstat(os.path.join(self.root, task_id)) is None:
            return None
        found = self._workspace(task_id)
        if found is None:
            return "the workspace is not a plain directory of this root"
        try:
            points = [os.path.realpath(p) for p in self.mounts() if p]
        except OSError as err:
            return f"mounts unreadable: {err}"
        ws, dev = found
        return ws, dev, self._stamp(ws), points

    def _still_there(self, ws: str, rel: str, dev: int) -> bool:
        """Every component from the workspace down to the cache is still a real
        directory on the workspace's device."""
        path = ws
        for part in rel.split("/"):
            path = os.path.join(path, part)
            st = _lstat(path)
            if not _real_dir(st) or st is None or st.st_dev != dev:
                return False
        return os.path.realpath(path) == os.path.join(ws, rel)

    async def _ignored(self, ws: str, rel: str) -> bool | None:
        try:
            await self.git(
                ["check-ignore", "-q", "--", f"{rel}/"], ws, os.path.dirname(ws)
            )
        except GitError as err:
            return False if err.code == 1 else None
        return True

    async def reclaim(
        self,
        verdict: WorkspaceRetentionVerdict,
        recheck: Callable[[], Awaitable[bool]],
        *,
        dry_run: bool = False,
    ) -> WorkspaceCacheResult | None:
        """Reclaim one task's proven caches; None when there was nothing to judge.
        `recheck` asks Argus again right before the first removal; `dry_run`
        (disk pressure) proves and measures as the `dry_run` mode does."""
        task_id = verdict.task_id
        found = await asyncio.to_thread(self._locate, task_id)
        if found is None:
            return None  # already gone (the TTL removed it)
        if isinstance(found, str):
            log.info("caches of %s left in place: %s", task_id, found)
            return self._result(task_id, "unreadable", [])
        ws, dev, stamp, points = found
        # The same proof the TTL uses: the task's origin, inert git config, readable.
        clean = await check_workspace_clean(
            group_dir=self.group_dir,
            task_id=task_id,
            repository_url=verdict.repository_url,
            git=self.git,
        )
        if not clean.ok:
            log.info("caches of %s left in place: %s", task_id, clean.error)
            return self._result(task_id, "unreadable", [])
        candidates = await asyncio.to_thread(discover, ws, points)
        if not candidates:
            self._settled[task_id] = stamp
            return None
        try:
            tracked = set(
                _z(await self.git(["ls-files", "-z"], ws, os.path.dirname(ws)))
            )
        except GitError:
            return self._result(task_id, "unreadable", [])
        for c in candidates:
            if c.skip is not None:
                continue
            if any(t.startswith(c.rel + "/") for t in tracked):
                c.skip = "tracked"
                continue
            ignored = await self._ignored(ws, c.rel)
            if ignored is None:
                c.skip = "unreadable"
                continue
            if not ignored:
                c.skip = "not_ignored"
                continue
            if not reproducible(c, tracked):
                c.skip = "ambiguous"
                continue
            c.skip, c.bytes = await asyncio.to_thread(
                inspect, os.path.join(ws, c.rel), dev, points
            )
        ready = [c for c in candidates if c.skip is None]
        if self.mode == "dry_run" or dry_run or not ready:
            outcome: WorkspaceCacheOutcome = "dry_run" if ready else "kept"
            if outcome == "kept":
                self._settled[task_id] = stamp
            return self._result(task_id, outcome, candidates, ready)
        if not await recheck():
            return None  # a retry claimed it or a checkpoint started: keep all
        removed: list[Candidate] = []
        failed = False
        for c in ready:
            try:
                await asyncio.to_thread(self._remove, task_id, ws, c, dev)
            except OSError as err:
                log.warning("cache %s of %s not removed: %s", c.rel, task_id, err)
                failed = True
                continue
            removed.append(c)
        if not failed:
            self._settled[task_id] = self._stamp(ws)
        return self._result(
            task_id, "remove_failed" if failed else "reclaimed", candidates, removed
        )

    def _remove(self, task_id: str, ws: str, c: Candidate, dev: int) -> None:
        if not self._still_there(ws, c.rel, dev):
            raise OSError("the cache changed before its removal")
        trash = self._trash_dir()
        entry = os.path.join(trash, f"{task_id}-{secrets.token_hex(4)}")
        os.rename(os.path.join(ws, c.rel), entry)
        with contextlib.suppress(OSError):
            shutil.rmtree(Path(entry))

    def _result(
        self,
        task_id: str,
        outcome: WorkspaceCacheOutcome,
        candidates: list[Candidate],
        acted: list[Candidate] | None = None,
    ) -> WorkspaceCacheResult:
        acted = acted or []
        skipped: dict[WorkspaceCacheSkip, int] = {}
        for c in candidates:
            if c.skip is not None:
                skipped[c.skip] = skipped.get(c.skip, 0) + 1
        return WorkspaceCacheResult(
            task_id=task_id,
            outcome=outcome,
            bytes=sum(c.bytes for c in acted),
            paths=[c.rel for c in acted][:CACHE_RECLAIM_MAX_PATHS],
            skipped=skipped,
        )
