"""Trust-scoped dependency download cache (native worker spec 3.1, dependency cache).

The supervisor keeps verified package downloads in a content-addressed store keyed by
the digest a lockfile pins, partitioned by project, prompt trust and platform. A task
never sees the store: before its container starts, the blobs its lockfiles pin are
copied into a private per-attempt directory (a wheelhouse for pip/uv, a content-only
npm cache), and after the attempt the supervisor admits, from that private directory
only, files whose digest a lockfile pins. Installs (`.venv`, `node_modules`) stay in
the task's workspace; nothing writable is shared between tasks. The supervisor never
downloads anything: a miss is a cold install through the task's own network path.
"""

import base64
import binascii
import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import platform as _platform
import re
import shutil
import stat
import tempfile
import tomllib
from collections.abc import Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

log = logging.getLogger("argus_worker")

LOCKFILES = ("uv.lock", "package-lock.json", "npm-shrinkwrap.json")
MAX_LOCKFILE_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_BYTES = 2 * 1024**3
DEFAULT_MAX_BLOB_BYTES = 512 * 1024**2
# Harvest reads at most this many files from one attempt's private directory.
MAX_HARVEST_FILES = 20_000
_CHUNK = 1024 * 1024
_HEX = {
    "sha256": re.compile(r"^[0-9a-f]{64}$"),
    "sha512": re.compile(r"^[0-9a-f]{128}$"),
}
_WHEEL_OS = ("win", "macosx", "linux", "manylinux", "musllinux", "any")
_STORE_TOP = frozenset({"scopes", "scratch", "preps"})


class StoreUntrusted(OSError):
    """The store or one of its existing directories failed the host trust checks."""

    def __init__(self, message: str) -> None:
        super().__init__(errno.EPERM, message)


def _worker_uid() -> int:
    return os.getuid()


def _owned(st: os.stat_result) -> bool:
    me = _worker_uid()
    return me == 0 or st.st_uid == me


def _real_dir(st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _private_dir(st: os.stat_result) -> bool:
    return _owned(st) and (st.st_mode & 0o077) == 0


def _paths_overlap(a: Path, b: Path) -> bool:
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _assert_no_workspace_overlap(store: Path, workspaces: Path) -> None:
    if _paths_overlap(store, workspaces):
        raise StoreUntrusted(
            "ARGUS_DEP_CACHE_DIR must not overlap ARGUS_WORKSPACES_ROOT: "
            "task containers mount the workspaces root"
        )


def _assert_store_path(store: Path, *, workspaces: Path | None) -> None:
    """Host trust for the store root (dependency-cache spec 3.7).

    Re-run on every store use. Ancestors must be real directories that are not
    writable by other users; the store itself must be a private directory the
    worker owns. Nothing here follows a symlink or chmods an existing path.
    """
    if not store.is_absolute():
        raise StoreUntrusted("ARGUS_DEP_CACHE_DIR must be an absolute path")
    if workspaces is not None:
        _assert_no_workspace_overlap(store, workspaces)
    path = store
    seen_root = False
    while True:
        try:
            st = os.lstat(path)
        except OSError as err:
            if path == store and err.errno == errno.ENOENT:
                parent = store.parent
                if parent != store:
                    _assert_store_path(parent, workspaces=None)
                    try:
                        os.mkdir(store, 0o700)
                    except FileExistsError:
                        pass
                    except OSError as mkdir_err:
                        raise StoreUntrusted(
                            "could not create the dependency cache directory"
                        ) from mkdir_err
                    st = os.lstat(store)
                else:
                    raise StoreUntrusted(
                        "the dependency cache directory cannot be created"
                    ) from err
            else:
                raise StoreUntrusted(
                    "the dependency cache directory is not readable"
                ) from err
        if stat.S_ISLNK(st.st_mode):
            raise StoreUntrusted("the dependency cache path is a symbolic link")
        if not stat.S_ISDIR(st.st_mode):
            raise StoreUntrusted("the dependency cache path is not a directory")
        if path == store:
            if not _private_dir(st):
                if not _owned(st):
                    raise StoreUntrusted(
                        "the dependency cache is not owned by the worker user"
                    )
                raise StoreUntrusted("the dependency cache is not private")
            seen_root = True
        elif st.st_mode & 0o022:
            raise StoreUntrusted(
                "a dependency cache ancestor is writable by other users"
            )
        if path == Path("/"):
            break
        path = path.parent
    if not seen_root:
        raise StoreUntrusted("the dependency cache directory could not be verified")


def _assert_store_child(path: Path, *, what: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as err:
        raise StoreUntrusted(f"the dependency cache {what} is not readable") from err
    if stat.S_ISLNK(st.st_mode):
        raise StoreUntrusted(f"the dependency cache {what} is a symbolic link")
    if not stat.S_ISDIR(st.st_mode):
        raise StoreUntrusted(f"the dependency cache {what} is not a directory")
    if not _private_dir(st):
        if not _owned(st):
            raise StoreUntrusted(
                f"the dependency cache {what} is not owned by the worker user"
            )
        raise StoreUntrusted(f"the dependency cache {what} is not private")


@dataclass(frozen=True)
class DepScope:
    """The partition a task reads from and feeds: blobs never cross it."""

    project: str
    trust: str
    platform: str = field(default_factory=lambda: host_platform())

    @property
    def key(self) -> str:
        raw = "\0".join((self.project, self.trust, self.platform)).encode()
        return hashlib.sha256(raw).hexdigest()[:32]


@dataclass(frozen=True)
class LockedArtifact:
    manager: str  # "python" | "npm"
    algo: str  # "sha256" | "sha512"
    digest: str  # lowercase hex
    filename: str


@dataclass
class Report:
    hits: list[LockedArtifact] = field(default_factory=list)
    misses: list[LockedArtifact] = field(default_factory=list)
    integrity_failures: list[LockedArtifact] = field(default_factory=list)
    bytes: int = 0


@dataclass
class HarvestReport:
    admitted: int = 0
    admitted_bytes: int = 0
    skipped: int = 0  # unpinned, oversized, already stored or not a regular file
    evicted: int = 0


@dataclass
class Reclaimed:
    """What one disk-pressure pass removed (or would, in a dry run) from the store."""

    items: int = 0
    bytes: int = 0  # allocated bytes of the removed blobs
    unknown: int = 0  # files and entries that are not store blobs: never touched
    limited: bool = False  # stopped by a per-pass limit, not by running out


@dataclass(frozen=True)
class Prepared:
    """One attempt's private cache directory, mounted at the same path."""

    dir: Path
    scope: DepScope
    report: Report

    @property
    def wheelhouse(self) -> Path:
        return self.dir / "wheelhouse"

    @property
    def npm_cache(self) -> Path:
        return self.dir / "npm"

    @property
    def pip_cache(self) -> Path:
        return self.dir / "pip"

    def env(self) -> dict[str, str]:
        wheelhouse = str(self.wheelhouse)
        return {
            "ARGUS_DEP_WHEELHOUSE": wheelhouse,
            "PIP_FIND_LINKS": wheelhouse,
            "UV_FIND_LINKS": wheelhouse,
            "PIP_CACHE_DIR": str(self.pip_cache),
            "npm_config_cache": str(self.npm_cache),
        }


def host_platform() -> str:
    return f"{_platform.system().lower()}-{_machine(_platform.machine())}"


def _machine(name: str) -> str:
    name = name.lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(name, name)


# -- lockfiles ---------------------------------------------------------------------


def read_capped(path: Path, limit: int = MAX_LOCKFILE_BYTES) -> bytes | None:
    """A regular file's bytes, never through a symlink; None when absent or refused."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        data = f.read(limit + 1)
    return None if len(data) > limit else data


def locked_artifacts(workspace: Path, platform: str) -> list[LockedArtifact]:
    """Every download the workspace's root lockfiles pin with a strong digest and
    a filename, minus wheels that cannot install on `platform`. Unreadable or
    malformed lockfiles contribute nothing (the install runs cold)."""
    found: dict[tuple[str, str], LockedArtifact] = {}
    for name in LOCKFILES:
        data = read_capped(workspace / name)
        if data is None:
            continue
        try:
            parsed = _uv_lock(data) if name == "uv.lock" else _npm_lock(data)
            for art in parsed:
                if art.manager == "python" and not wheel_fits(art.filename, platform):
                    continue
                found.setdefault((art.algo, art.digest), art)
        except (ValueError, TypeError, AttributeError, UnicodeDecodeError) as err:
            log.info("dependency cache: %s ignored: %s", name, err)
    return list(found.values())


def _uv_lock(data: bytes) -> Iterator[LockedArtifact]:
    doc = tomllib.loads(data.decode())
    for pkg in doc.get("package", []):
        entries = [*pkg.get("wheels", [])]
        if isinstance(pkg.get("sdist"), dict):
            entries.append(pkg["sdist"])
        for entry in entries:
            url, digest = entry.get("url"), entry.get("hash")
            if not isinstance(url, str) or not isinstance(digest, str):
                continue
            algo, _, hexdigest = digest.partition(":")
            filename = _url_filename(url)
            if algo == "sha256" and _HEX["sha256"].match(hexdigest) and filename:
                yield LockedArtifact("python", "sha256", hexdigest, filename)


def _npm_lock(data: bytes) -> Iterator[LockedArtifact]:
    doc = json.loads(data)
    for entry in (doc.get("packages") or {}).values():
        if not isinstance(entry, dict) or entry.get("link"):
            continue
        integrity, resolved = entry.get("integrity"), entry.get("resolved")
        if not isinstance(integrity, str) or not isinstance(resolved, str):
            continue
        filename = _url_filename(resolved)
        # Several hashes may be listed; only sha512 is accepted (no sha1).
        for item in integrity.split():
            algo, _, b64 = item.partition("-")
            if algo != "sha512" or not filename:
                continue
            try:
                raw = base64.b64decode(b64, validate=True)
            except (binascii.Error, ValueError):
                continue
            if len(raw) == 64:
                yield LockedArtifact("npm", "sha512", raw.hex(), filename)
                break


def _url_filename(url: str) -> str | None:
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
        return None
    return name


def wheel_fits(filename: str, platform: str) -> bool:
    """False only for a wheel whose platform tags all name another OS or machine; an
    sdist, a pure wheel or an unknown tag fits. The installer still checks the tags."""
    if not filename.endswith(".whl"):
        return True
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return False
    host_os, _, host_machine = platform.partition("-")
    return any(_tag_fits(tag, host_os, host_machine) for tag in parts[-1].split("."))


def _tag_fits(tag: str, host_os: str, host_machine: str) -> bool:
    if tag.startswith("win"):
        tag_os, machine = "windows", {"win32": "x86"}.get(tag, tag[4:])
    elif tag.startswith("macosx_"):
        tag_os, machine = "darwin", tag.rsplit("_", 1)[-1]
    elif tag.startswith(("linux_", "manylinux", "musllinux_")):
        tag_os = "linux"
        machine = next(
            (
                m
                for m in ("x86_64", "aarch64", "ppc64le", "s390x", "armv7l", "i686")
                if tag.endswith("_" + m)
            ),
            "",
        )
    else:
        return True  # `any` or a tag this check does not know
    if tag_os != host_os:
        return False
    return machine in ("universal", "universal2") or _machine(machine) == host_machine


# -- the store ---------------------------------------------------------------------


class DepCache:
    """The supervisor-owned store. Only this process writes it; tasks get copies."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
        workspaces_root: Path | str | None = None,
    ) -> None:
        self.root = Path(root).expanduser()
        self.max_bytes = max_bytes
        self.max_blob_bytes = max_blob_bytes
        self._workspaces_root = (
            Path(workspaces_root).expanduser() if workspaces_root is not None else None
        )

    def _guard(self) -> None:
        """Trust checks immediately before store I/O (see dependency-cache spec 3.7)."""
        _assert_store_path(self.root, workspaces=self._workspaces_root)
        for name in _STORE_TOP:
            child = self.root / name
            if child.exists() or child.is_symlink():
                _assert_store_child(child, what=name)

    def _assert_under_store(self, path: Path) -> None:
        if not path.is_absolute():
            raise StoreUntrusted("dependency cache paths must be absolute")
        root = str(self.root)
        try:
            common = os.path.commonpath([root, str(path)])
        except ValueError as err:
            raise StoreUntrusted(
                "a dependency cache operation escaped the store root"
            ) from err
        if common != root:
            raise StoreUntrusted("a dependency cache operation escaped the store root")

    def _assert_scope_layout(self, scope: DepScope) -> None:
        scopes = self.root / "scopes"
        if scopes.exists() or scopes.is_symlink():
            _assert_store_child(scopes, what="scopes")
        base = self.scope_dir(scope)
        if base.exists() or base.is_symlink():
            _assert_store_child(base, what="scope directory")

    def _mkdir_private(self, path: Path) -> None:
        """A directory under the store at mode 0700; refuse to chmod one that exists."""
        self._assert_under_store(path)
        if path.exists() or path.is_symlink():
            try:
                rel = path.relative_to(self.root).as_posix()
            except ValueError:
                rel = path.name
            _assert_store_child(path, what=rel)
            return
        parent = path.parent
        if parent != path and not parent.exists() and not parent.is_symlink():
            self._mkdir_private(parent)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            try:
                rel = path.relative_to(self.root).as_posix()
            except ValueError:
                rel = path.name
            _assert_store_child(path, what=rel)

    def scope_dir(self, scope: DepScope) -> Path:
        return self.root / "scopes" / scope.key

    def blob_path(self, scope: DepScope, algo: str, digest: str) -> Path:
        return self.scope_dir(scope) / "blobs" / algo / digest

    @contextlib.contextmanager
    def _locked(self, scope: DepScope) -> Generator[Path]:
        self._guard()
        self._assert_scope_layout(scope)
        self._mkdir_private(self.root / "scopes")
        base = self.scope_dir(scope)
        self._mkdir_private(base)
        self._mkdir_private(base / "tmp")
        fd = os.open(base / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield base
        finally:
            os.close(fd)

    # -- before the attempt --

    def prepare(
        self, scope: DepScope, workspace: Path | None, scratch: Path
    ) -> Prepared:
        """A fresh private directory holding copies of the pinned blobs the store
        has. A blob whose bytes no longer match its digest is removed and missed."""
        self._guard()
        self._assert_under_store(scratch)
        if scratch.exists() or scratch.is_symlink():
            _remove(scratch)
        self._mkdir_private(scratch)
        for sub in ("wheelhouse", "npm", "pip"):
            self._mkdir_private(scratch / sub)
        prepared = Prepared(scratch, scope, Report())
        if workspace is None:
            return prepared
        for art in locked_artifacts(workspace, scope.platform):
            self._materialize(prepared, art)
        return prepared

    def _materialize(self, prepared: Prepared, art: LockedArtifact) -> None:
        self._assert_scope_layout(prepared.scope)
        report = prepared.report
        blob = self.blob_path(prepared.scope, art.algo, art.digest)
        if art.manager == "npm":
            d = art.digest
            dest = (
                prepared.npm_cache
                / "_cacache/content-v2"
                / art.algo
                / d[:2]
                / d[2:4]
                / d[4:]
            )
        else:
            dest = prepared.wheelhouse / art.filename
        if dest.exists():
            return  # the same filename pinned twice; the first copy stands
        try:
            fd = os.open(blob, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            report.misses.append(art)
            return
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        h = hashlib.new(art.algo)
        size = 0
        with os.fdopen(fd, "rb") as src, open(dest, "xb") as out:
            while chunk := src.read(_CHUNK):
                h.update(chunk)
                out.write(chunk)
                size += len(chunk)
        if h.hexdigest() != art.digest:
            dest.unlink()
            with self._locked(prepared.scope):
                blob.unlink(missing_ok=True)
            log.warning("dependency cache: %s failed its integrity check", art.filename)
            report.integrity_failures.append(art)
            report.misses.append(art)
            return
        with contextlib.suppress(OSError):
            os.utime(blob)  # recency for eviction
        report.hits.append(art)
        report.bytes += size

    # -- after the attempt --

    def harvest(self, prepared: Prepared, workspace: Path | None) -> HarvestReport:
        """Admit files from the attempt's private directory whose digest a lockfile
        pins (as read now and before the attempt), then evict to the quota."""
        self._guard()
        result = HarvestReport()
        pinned: dict[tuple[str, str], LockedArtifact] = {
            (a.algo, a.digest): a for a in prepared.report.misses
        }
        if workspace is not None:
            for art in locked_artifacts(workspace, prepared.scope.platform):
                pinned.setdefault((art.algo, art.digest), art)
        stored = {
            (a.algo, a.digest)
            for a in pinned.values()
            if self.blob_path(prepared.scope, a.algo, a.digest).exists()
        }
        wanted = {k for k in pinned if k not in stored}
        if not wanted:
            return result
        with self._locked(prepared.scope) as base:
            for leftover in (base / "tmp").iterdir():  # an interrupted admission
                _remove(leftover)
            for path in _regular_files(prepared.dir, MAX_HARVEST_FILES):
                if not wanted:
                    break
                admitted = self._admit(prepared.scope, base, path, wanted)
                if admitted:
                    result.admitted += 1
                    result.admitted_bytes += admitted
                else:
                    result.skipped += 1
            result.evicted = self._evict(base)
        return result

    def _admit(
        self, scope: DepScope, base: Path, path: Path, wanted: set[tuple[str, str]]
    ) -> int:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return 0
        with os.fdopen(fd, "rb") as src:
            st = os.fstat(src.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > self.max_blob_bytes:
                return 0
            tmp_fd, tmp_name = _mkstemp(base / "tmp")
            hashes = {"sha256": hashlib.sha256(), "sha512": hashlib.sha512()}
            size = 0
            try:
                with os.fdopen(tmp_fd, "wb") as out:
                    while chunk := src.read(_CHUNK):
                        size += len(chunk)
                        if size > self.max_blob_bytes:
                            return 0
                        for h in hashes.values():
                            h.update(chunk)
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                key = next(
                    (
                        (algo, h.hexdigest())
                        for algo, h in hashes.items()
                        if (algo, h.hexdigest()) in wanted
                    ),
                    None,
                )
                if key is None:
                    return 0
                final = self.blob_path(scope, *key)
                final.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(tmp_name, 0o400)
                os.replace(tmp_name, final)  # atomic; same digest means same bytes
                wanted.discard(key)
                return size
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_name)

    def _evict(self, base: Path) -> int:
        """Remove least recently used blobs until the scope is within its quota.
        The caller holds the scope lock."""
        blobs: list[tuple[float, int, Path]] = []
        for path in _regular_files(base / "blobs", 10**7):
            with contextlib.suppress(OSError):
                st = path.lstat()
                blobs.append((st.st_mtime, st.st_size, path))
        total = sum(b[1] for b in blobs)
        evicted = 0
        for _, size, path in sorted(blobs, key=lambda b: (b[0], str(b[2]))):
            if total <= self.max_bytes:
                break
            path.unlink(missing_ok=True)
            total -= size
            evicted += 1
        return evicted

    def reclaim(
        self, *, need_bytes: int, max_items: int, max_bytes: int, dry_run: bool
    ) -> Reclaimed:
        """Disk pressure (disk-pressure spec 3.3): remove least recently served blobs
        across every scope until `need_bytes` are freed or a per-pass limit is hit.
        Only a regular file at `scopes/<key>/blobs/<algo>/<digest>` whose name is a
        digest of that algorithm counts; anything else is left and counted unknown.
        Each removal holds its scope lock, the one admission and eviction take."""
        self._guard()
        out = Reclaimed()
        blobs: list[tuple[float, str, int, Path]] = []
        scopes = self.root / "scopes"
        try:
            entries = sorted(os.scandir(scopes), key=lambda e: e.name)
        except OSError:
            return out
        for scope in entries:
            if not scope.is_dir(follow_symlinks=False):
                out.unknown += 1
                continue
            for path in _regular_files(Path(scope.path) / "blobs", 10**7):
                algo = path.parent.name
                pattern = _HEX.get(algo)
                if (
                    pattern is None
                    or not pattern.match(path.name)
                    or path.parent.parent != Path(scope.path) / "blobs"
                ):
                    out.unknown += 1
                    continue
                with contextlib.suppress(OSError):
                    st = path.lstat()
                    blobs.append((st.st_mtime, scope.name, st.st_blocks * 512, path))
        for _, key, size, path in sorted(blobs, key=lambda b: (b[0], str(b[3]))):
            if out.bytes >= need_bytes:
                break
            if out.items >= max_items or out.bytes + size > max_bytes:
                out.limited = True
                break
            if not dry_run:
                fd = os.open(
                    scopes / key / ".lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                )
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        continue  # evicted by a harvest meanwhile
                finally:
                    os.close(fd)
            out.items += 1
            out.bytes += size
        return out

    def discard(self, prepared: Prepared) -> None:
        _remove(prepared.dir)

    def discard_dir(self, path: Path) -> None:
        self._guard()
        self._assert_under_store(path)
        _remove(path)


def _mkstemp(directory: Path) -> tuple[int, str]:
    return tempfile.mkstemp(dir=directory, prefix="in-")


def _regular_files(top: Path, limit: int) -> Iterable[Path]:
    """Regular files under `top`, never following a symlink, at most `limit`."""
    count = 0
    stack = [top]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    count += 1
                    if count > limit:
                        return
                    yield Path(entry.path)
            except OSError:
                continue


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)


def from_env(env: Mapping[str, str], workspaces_root: str) -> DepCache | None:
    """`ARGUS_DEP_CACHE_DIR` turns the cache on; unset leaves every install cold.
    The store must lie outside the workspaces root, which task containers mount."""
    root = (env.get("ARGUS_DEP_CACHE_DIR") or "").strip()
    if not root:
        return None
    store = Path(root).expanduser()
    tasks = Path(workspaces_root).expanduser()
    if not store.is_absolute():
        store = store.resolve()
    if not tasks.is_absolute():
        tasks = tasks.resolve()
    if _paths_overlap(store, tasks):
        raise ValueError(
            "ARGUS_DEP_CACHE_DIR must not overlap ARGUS_WORKSPACES_ROOT: "
            "task containers mount the workspaces root"
        )
    max_bytes = int(env.get("ARGUS_DEP_CACHE_MAX_BYTES") or DEFAULT_MAX_BYTES)
    if max_bytes <= 0:
        raise ValueError("ARGUS_DEP_CACHE_MAX_BYTES must be positive")
    return DepCache(store, max_bytes=max_bytes, workspaces_root=tasks)
