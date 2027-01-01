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
import grp
import hashlib
import json
import logging
import os
import platform as _platform
import pwd
import re
import shutil
import stat
import tempfile
import tomllib
import uuid
from collections.abc import Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

log = logging.getLogger("argus_worker")

LOCKFILES = ("uv.lock", "package-lock.json", "npm-shrinkwrap.json")
MAX_LOCKFILE_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_BYTES = 2 * 1024**3
# Directly in the home: below a 0775 ~/.local (umask 002 hosts) the store is refused.
DEFAULT_SCRATCH_DIR = "~/.argus-worker-scratch"
DEFAULT_MAX_BLOB_BYTES = 512 * 1024**2
# Harvest reads at most this many files from one attempt's private directory.
MAX_HARVEST_FILES = 20_000
# Measuring a scratch holds a descriptor per level, so it goes at most this deep.
_MEASURE_DEPTH = 256
_CHUNK = 1024 * 1024
_HEX = {
    "sha256": re.compile(r"[0-9a-f]{64}\Z"),
    "sha512": re.compile(r"[0-9a-f]{128}\Z"),
}
_WHEEL_OS = ("win", "macosx", "linux", "manylinux", "musllinux", "any")
_STORE_TOP = frozenset({"scopes", "scratch", "preps"})
_STORE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
_INSTANCE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PREP_ECOS = frozenset({"uv", "pnpm"})
_PREP_STORE_NAMES = frozenset({"cache", "store"})
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
# Must match `depprep` prep containers (`--user`); session task containers use the same uid.
_PREP_SESSION_CONTAINER_UID = 1000
_PREP_SYMLINK_MAX_DEPTH = 40
# Prep container mount points (`depprep.OUT_DIR`); uv may emit absolute symlinks here.
_PREP_CONTAINER_CACHE_PATH = "/prep/out/cache"
_PREP_CONTAINER_STORE_PATH = "/prep/out/store"


class StoreUntrusted(OSError):
    """The store or one of its existing directories failed the host trust checks."""

    def __init__(self, message: str) -> None:
        super().__init__(errno.EPERM, message)


def _worker_uid() -> int:
    return os.getuid()


def _worker_owns(st: os.stat_result) -> bool:
    return st.st_uid == _worker_uid()


def _private_dir(st: os.stat_result) -> bool:
    return _worker_owns(st) and (st.st_mode & 0o077) == 0


def _safe_segment(name: str) -> bool:
    return bool(_STORE_SEGMENT.fullmatch(name))


def _normalize_config_dir(raw: str, *, label: str) -> Path:
    text = raw.strip()
    if (
        "/.." in text
        or text.startswith("..")
        or text.endswith("/..")
        or "/../" in f"/{text}/"
    ):
        raise ValueError(f"{label} must not contain ..")
    path = Path(os.path.normpath(os.path.abspath(os.path.expanduser(text))))
    return path


def _canonical_dir(path: Path, *, label: str) -> Path:
    """The resolved path of a directory without following a symlink at `path`."""
    try:
        st = os.lstat(path)
    except OSError as err:
        raise StoreUntrusted(f"{label} is not readable") from err
    if stat.S_ISLNK(st.st_mode):
        raise StoreUntrusted(f"{label} is a symbolic link")
    if not stat.S_ISDIR(st.st_mode):
        raise StoreUntrusted(f"{label} is not a directory")
    return Path(os.path.realpath(path))


def _canonical_overlap_path(path: Path) -> Path:
    """Canonical path for overlap checks; may follow trusted parents when absent."""
    try:
        return _canonical_dir(path, label="ARGUS_DEP_CACHE_DIR")
    except StoreUntrusted:
        parent = path.parent
        if parent == path:
            raise
        base = Path(os.path.realpath(parent))
        return base / path.name


def _dirs_overlap(a: Path, b: Path) -> bool:
    ar, br = os.path.realpath(a), os.path.realpath(b)
    return ar == br or ar.startswith(br + os.sep) or br.startswith(ar + os.sep)


def _workspaces_canonical(workspaces: Path) -> Path:
    try:
        os.lstat(workspaces)
    except FileNotFoundError:
        return Path(os.path.abspath(workspaces))
    except OSError as err:
        raise StoreUntrusted("ARGUS_WORKSPACES_ROOT is not readable") from err
    return Path(os.path.realpath(workspaces))


def _assert_no_workspace_overlap(
    store: Path, workspaces: Path, *, label: str = "ARGUS_DEP_CACHE_DIR"
) -> None:
    ws = _workspaces_canonical(workspaces)
    store_c = _canonical_overlap_path(store)
    if _dirs_overlap(store_c, ws):
        raise StoreUntrusted(
            f"{label} must not overlap ARGUS_WORKSPACES_ROOT: "
            "task containers mount the workspaces root"
        )


def _ancestor_ok(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_mode & 0o022:
        return False
    uid = st.st_uid
    return uid == _worker_uid() or uid == 0


def _walk_ancestors(path: Path) -> None:
    while True:
        try:
            st = os.lstat(path)
        except FileNotFoundError as err:
            raise StoreUntrusted("a dependency cache ancestor does not exist") from err
        except OSError as err:
            raise StoreUntrusted("a dependency cache ancestor is not readable") from err
        if not _ancestor_ok(st):
            if stat.S_ISLNK(st.st_mode):
                raise StoreUntrusted("the dependency cache path is a symbolic link")
            if st.st_uid not in (_worker_uid(), 0):
                raise StoreUntrusted(
                    "a dependency cache ancestor is owned by another user"
                )
            if st.st_mode & 0o022:
                raise StoreUntrusted(
                    "a dependency cache ancestor is writable by other users"
                )
            raise StoreUntrusted("a dependency cache ancestor is not trusted")
        if path == Path("/"):
            break
        path = path.parent


def _only_worker_group(path: Path, gid: int) -> bool:
    """Whether the group-write bit of `path` looks harmless: the group is the worker's
    own user-private group (umask 002 hosts) with no other member listed, and there is
    no POSIX ACL (its mask shows up as the group bits). A heuristic, not proof: an
    account the user database does not enumerate, a process that kept the group after
    losing it, and other kinds of ACL are not seen."""
    uid = _worker_uid()
    try:
        os.getxattr(path, "system.posix_acl_access", follow_symlinks=False)
        return False
    except OSError as err:
        if err.errno not in (errno.ENODATA, errno.ENOTSUP):
            return False
    try:
        me = pwd.getpwuid(uid)
        members = set(grp.getgrgid(gid).gr_mem)
    except KeyError:
        return False
    return (
        gid == me.pw_gid
        and members <= {me.pw_name}
        and all(u.pw_uid == uid for u in pwd.getpwall() if u.pw_gid == gid)
    )


def _assert_entry_fixed(
    parent: Path, held: os.stat_result, entry: os.stat_result | None
) -> None:
    """Refuse when the owner and mode bits of `parent` let a user other than the worker
    or root change what a name in it means. `entry` is what the name is now, None when
    it is absent."""
    trusted = (_worker_uid(), 0)
    writable = held.st_mode & 0o002 or (
        held.st_mode & 0o020 and not _only_worker_group(parent, held.st_gid)
    )
    sticky = held.st_mode & stat.S_ISVTX and entry and entry.st_uid in trusted
    if held.st_uid not in trusted or (writable and not sticky):
        raise StoreUntrusted(f"another user could retarget a mount source in {parent}")


def _fixed_path(path: Path, task_writable: Iterable[Path | str] = ()) -> Path:
    """Resolve an absolute path one component at a time, refusing a name that looks
    replaceable, in the directories that hold its symbolic links too: one another user
    may write by owner and mode, or one at or below a `task_writable` directory, where
    a task running with the worker's own uid may. Those directories are recognised by
    inode, since every way into them from `/` passes through one.

    Docker resolves a bind source by name when the container starts, long after this.
    The check narrows who can change the name by then; it is not proof. It does not
    see a mount alias of a directory further down a `task_writable` tree, a tree that
    is not listed, what `_only_worker_group` misses, or a host process of this uid."""
    barred: set[tuple[int, int]] = set()
    for tree in task_writable:
        with contextlib.suppress(FileNotFoundError):
            st = os.stat(tree)
            barred.add((st.st_dev, st.st_ino))
    at, held = Path("/"), os.lstat("/")
    todo, links = list(reversed(path.parts[1:])), 0
    while todo:
        if (held.st_dev, held.st_ino) in barred:
            raise StoreUntrusted(f"a task could retarget a mount source in {at}")
        name = todo.pop()
        if name == "..":  # only link text can hold one: a source with it is refused
            at = at.parent
            held = os.lstat(at)
            continue
        try:
            st = os.lstat(at / name)
        except FileNotFoundError:
            _assert_entry_fixed(at, held, None)
            if ".." in todo:
                raise StoreUntrusted("a mount source link is dangling") from None
            return at.joinpath(name, *reversed(todo))
        _assert_entry_fixed(at, held, st)
        if not stat.S_ISLNK(st.st_mode):
            at, held = at / name, st
            continue
        links += 1
        if links > _PREP_SYMLINK_MAX_DEPTH:
            raise StoreUntrusted("a mount source has too many symbolic links")
        target = Path(os.readlink(at / name))
        if target.is_absolute():
            at, held = Path("/"), os.lstat("/")
        todo += reversed(target.parts[1:] if target.is_absolute() else target.parts)
    return at


def _assert_store_path(store: Path, *, workspaces: Path | None) -> None:
    """Host trust for the store root (dependency-cache spec 3.7)."""
    if _worker_uid() == 0:
        raise StoreUntrusted("the native worker is unsupported when run as root")
    if not store.is_absolute() or ".." in store.parts:
        raise StoreUntrusted("ARGUS_DEP_CACHE_DIR must be an absolute path")
    if workspaces is not None:
        _assert_no_workspace_overlap(store, workspaces)
    try:
        st = os.lstat(store)
    except OSError as err:
        if err.errno != errno.ENOENT:
            raise StoreUntrusted(
                "the dependency cache directory is not readable"
            ) from err
        if store.parent == store:
            raise StoreUntrusted(
                "the dependency cache directory cannot be created"
            ) from err
        _walk_ancestors(store.parent)
        try:
            os.mkdir(store, 0o700)
        except FileExistsError:
            st = os.lstat(store)
        except OSError as mkdir_err:
            raise StoreUntrusted(
                "could not create the dependency cache directory"
            ) from mkdir_err
        else:
            st = os.lstat(store)
    if stat.S_ISLNK(st.st_mode):
        raise StoreUntrusted("the dependency cache path is a symbolic link")
    if not stat.S_ISDIR(st.st_mode):
        raise StoreUntrusted("the dependency cache path is not a directory")
    if not _private_dir(st):
        if not _worker_owns(st):
            raise StoreUntrusted("the dependency cache is not owned by the worker user")
        raise StoreUntrusted("the dependency cache is not private")
    path = store.parent
    while path != Path("/"):
        st = os.lstat(path)
        if not _ancestor_ok(st):
            if stat.S_ISLNK(st.st_mode):
                raise StoreUntrusted("the dependency cache path is a symbolic link")
            if st.st_uid not in (_worker_uid(), 0):
                raise StoreUntrusted(
                    "a dependency cache ancestor is owned by another user"
                )
            if st.st_mode & 0o022:
                raise StoreUntrusted(
                    "a dependency cache ancestor is writable by other users"
                )
            raise StoreUntrusted("a dependency cache ancestor is not trusted")
        path = path.parent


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
        if not _worker_owns(st):
            raise StoreUntrusted(
                f"the dependency cache {what} is not owned by the worker user"
            )
        raise StoreUntrusted(f"the dependency cache {what} is not private")


def _rel_under_store(root: Path, path: Path) -> Path:
    if not path.is_absolute():
        raise StoreUntrusted("dependency cache paths must be absolute")
    try:
        rel = path.relative_to(root)
    except ValueError as err:
        raise StoreUntrusted(
            "a dependency cache operation escaped the store root"
        ) from err
    for part in rel.parts:
        if not _safe_segment(part):
            raise StoreUntrusted("a dependency cache path component is not allowed")
    return rel


def _verify_resolves_under(root: Path, rel: Path) -> None:
    """Prove `rel` reaches a path inside `root` without following a symlink out."""
    if not rel.parts:
        return
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in rel.parts:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
    except OSError as err:
        if err.errno == errno.ENOENT:
            return
        raise StoreUntrusted(
            "a dependency cache path does not resolve inside the store"
        ) from err
    finally:
        os.close(fd)


def _assert_scratch_layout(rel: Path) -> None:
    if not rel.parts or rel.parts[0] != "scratch":
        raise StoreUntrusted("scratch paths must live under store/scratch/")
    if len(rel.parts) < 2 or not _INSTANCE_SEGMENT.fullmatch(rel.parts[1]):
        raise StoreUntrusted("scratch paths must include a valid instance id")


def _open_store_dir(root: Path, rel: Path, *, create: bool = False) -> int:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in rel.parts:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = next_fd
        return fd
    except OSError:
        os.close(fd)
        raise


def _open_store_regfile(root: Path, rel: Path) -> int:
    """Open a regular blob or metadata file via `openat`, never following a link."""
    if not rel.parts:
        raise OSError(errno.ENOENT, "empty store path")
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    file_fd = -1
    try:
        for part in rel.parts[:-1]:
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
            )
            os.close(dir_fd)
            dir_fd = next_fd
        file_fd = os.open(
            rel.parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
        st = os.fstat(file_fd)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise StoreUntrusted("dependency cache blob is not a regular file")
        return file_fd
    except OSError:
        if file_fd >= 0:
            os.close(file_fd)
        raise
    finally:
        os.close(dir_fd)


def _fstat_private_dir(fd: int, *, what: str) -> None:
    st = os.fstat(fd)
    if stat.S_ISLNK(st.st_mode):
        raise StoreUntrusted(f"the dependency cache {what} is a symbolic link")
    if not stat.S_ISDIR(st.st_mode):
        raise StoreUntrusted(f"the dependency cache {what} is not a directory")
    if not _private_dir(st):
        if not _worker_owns(st):
            raise StoreUntrusted(
                f"the dependency cache {what} is not owned by the worker user"
            )
        raise StoreUntrusted(f"the dependency cache {what} is not private")


def _mkdir_private_openat(root: Path, rel: Path, *, durable: bool = False) -> None:
    """Create or validate every path component via `openat`, never following a link.

    `durable` is for records a later safety decision depends on (a fence, a launch
    record): every component's entry is then fsynced through its parent, new
    directories first (child, then its parent), top-down, so a crash can never lose
    an ancestor of something already relied on. Any mkdir or fsync error raises and
    the directories this call created are removed again, leaving nothing half-made.
    """
    if not rel.parts:
        return
    created: list[int] = []  # indexes into rel.parts of the components made here
    try:
        _mkdir_private_walk(root, rel, durable, created)
    except BaseException:
        for idx in reversed(created):
            with contextlib.suppress(OSError):
                parent = _open_store_dir(root, Path(*rel.parts[:idx]))
                try:
                    os.rmdir(rel.parts[idx], dir_fd=parent)
                finally:
                    os.close(parent)
        raise


def _mkdir_private_walk(
    root: Path, rel: Path, durable: bool, created: list[int]
) -> None:
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    walk_fd = root_fd
    try:
        built: list[str] = []
        for part in rel.parts:
            built.append(part)
            what = "/".join(built)
            try:
                next_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=walk_fd
                )
            except OSError as err:
                if err.errno != errno.ENOENT:
                    raise StoreUntrusted(
                        "a dependency cache path does not resolve inside the store"
                    ) from err
                try:
                    os.mkdir(part, 0o700, dir_fd=walk_fd)
                    created.append(len(built) - 1)
                except OSError as mkdir_err:
                    if mkdir_err.errno != errno.EEXIST:
                        raise StoreUntrusted(
                            "a dependency cache path does not resolve inside the store"
                        ) from mkdir_err
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=walk_fd,
                    )
                except OSError as open_err:
                    raise StoreUntrusted(
                        "a dependency cache path does not resolve inside the store"
                    ) from open_err
            try:
                _fstat_private_dir(next_fd, what=what)
                if durable:
                    os.fsync(next_fd)  # the directory itself, then its entry:
                    os.fsync(walk_fd)  # a new or an earlier unflushed component
            except Exception:
                os.close(next_fd)
                raise
            if walk_fd != root_fd:
                os.close(walk_fd)
            walk_fd = next_fd
    finally:
        if walk_fd != root_fd:
            os.close(walk_fd)
        os.close(root_fd)


def _copied_file_mode(st: os.stat_result) -> int:
    """Owner/group/other permissions from a prep store file, never setuid/setgid/sticky."""
    return stat.S_IMODE(st.st_mode) & 0o777


def _session_mount_mode(st: os.stat_result, *, is_dir: bool) -> int:
    """Attempt copies bind-mounted into session containers (typically uid 1000; see spec 3.7).

    Group and other bits are both widened: session containers often run with the host
    owner's gid, and POSIX checks group before other.
    """
    base = _copied_file_mode(st)
    if is_dir:
        return (base | 0o077) & 0o777
    return (base | 0o066) & 0o777


def _resolve_prep_symlink_rel(parent_rel: Path, target: str) -> Path:
    """Resolved path of a relative symlink inside a prep store tree."""
    cur = parent_rel
    for part in Path(target).parts:
        if part == "..":
            if cur == Path("."):
                raise StoreUntrusted("prep store symlink escapes the store")
            parent = cur.parent
            cur = parent if parent.parts else Path(".")
        elif part != ".":
            cur = cur / part if cur != Path(".") else Path(part)
    return cur


def _dest_rel_from_symlink(
    store_root_path: Path, parent_rel: Path, target: str
) -> Path:
    if os.path.isabs(target):
        normalized = os.path.normpath(target)
        for prefix in (_PREP_CONTAINER_CACHE_PATH, _PREP_CONTAINER_STORE_PATH):
            if normalized == prefix or normalized.startswith(prefix + os.sep):
                tail = normalized[len(prefix) :].lstrip(os.sep)
                return Path(tail) if tail else Path(".")
        dest_abs = Path(normalized)
        store_abs = Path(os.path.normpath(store_root_path))
        try:
            rel = dest_abs.relative_to(store_abs)
        except ValueError:
            raise StoreUntrusted("prep store symlink escapes the store") from None
        return rel if rel.parts else Path(".")
    return _resolve_prep_symlink_rel(parent_rel, target)


def _open_literal_dir_at_rel(store_root_fd: int, rel: Path) -> tuple[int, list[int]]:
    """Open a path that has no symlink components, relative to the store root fd."""
    if not rel.parts:
        return os.dup(store_root_fd), []
    walk = store_root_fd
    to_close: list[int] = []
    try:
        for part in rel.parts:
            nxt = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=walk
            )
            if walk != store_root_fd:
                to_close.append(walk)
            walk = nxt
        return walk, to_close
    except OSError:
        if walk != store_root_fd:
            os.close(walk)
        for fd in to_close:
            os.close(fd)
        raise


def _resolve_contained_dir_rel(
    store_root_fd: int,
    store_root_path: Path,
    dir_rel: Path,
    *,
    seen: frozenset[Path] | None = None,
    depth: int = 0,
) -> Path:
    if depth > _PREP_SYMLINK_MAX_DEPTH:
        raise StoreUntrusted("prep store symlink depth exceeded")
    seen = seen or frozenset()
    if dir_rel in seen:
        raise StoreUntrusted("prep store symlink cycle")
    seen = seen | {dir_rel}
    if not dir_rel.parts:
        return Path(".")
    parent = Path(*dir_rel.parts[:-1]) if len(dir_rel.parts) > 1 else Path(".")
    name = dir_rel.parts[-1]
    resolved_parent = _resolve_contained_dir_rel(
        store_root_fd, store_root_path, parent, seen=seen, depth=depth + 1
    )
    parent_fd, close = _open_literal_dir_at_rel(store_root_fd, resolved_parent)
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(name, dir_fd=parent_fd)
            redirected = _dest_rel_from_symlink(
                store_root_path, resolved_parent, target
            )
            return _resolve_contained_dir_rel(
                store_root_fd,
                store_root_path,
                redirected,
                seen=seen,
                depth=depth + 1,
            )
        if not stat.S_ISDIR(st.st_mode):
            raise StoreUntrusted("prep store path is not a directory")
        if resolved_parent == Path("."):
            return Path(name)
        return resolved_parent / name
    finally:
        for fd in close:
            os.close(fd)
        os.close(parent_fd)


def _resolve_contained_entry_rel(
    store_root_fd: int,
    store_root_path: Path,
    entry_rel: Path,
) -> Path:
    if not entry_rel.parts:
        return Path(".")
    seen: set[Path] = set()
    current = entry_rel
    for _ in range(_PREP_SYMLINK_MAX_DEPTH):
        if not current.parts:
            return Path(".")
        if current in seen:
            raise StoreUntrusted("prep store symlink cycle")
        seen.add(current)
        parent = Path(*current.parts[:-1]) if len(current.parts) > 1 else Path(".")
        name = current.parts[-1]
        resolved_parent = _resolve_contained_dir_rel(
            store_root_fd, store_root_path, parent
        )
        parent_fd, close = _open_literal_dir_at_rel(store_root_fd, resolved_parent)
        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISLNK(st.st_mode):
                return current
            target = os.readlink(name, dir_fd=parent_fd)
            current = _dest_rel_from_symlink(store_root_path, resolved_parent, target)
        except FileNotFoundError as err:
            raise StoreUntrusted("prep store symlink target is missing") from err
        except OSError as err:
            raise StoreUntrusted("prep store symlink target is not readable") from err
        finally:
            for fd in close:
                os.close(fd)
            os.close(parent_fd)
    raise StoreUntrusted("prep store symlink depth exceeded")


def _entry_mode_at_rel(
    store_root_fd: int, store_root_path: Path, entry_rel: Path
) -> os.stat_result:
    final = _resolve_contained_entry_rel(store_root_fd, store_root_path, entry_rel)
    if not final.parts:
        return os.fstat(store_root_fd)
    parent = Path(*final.parts[:-1]) if len(final.parts) > 1 else Path(".")
    name = final.parts[-1]
    resolved_parent = _resolve_contained_dir_rel(store_root_fd, store_root_path, parent)
    parent_fd, close = _open_literal_dir_at_rel(store_root_fd, resolved_parent)
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    finally:
        for fd in close:
            os.close(fd)
        os.close(parent_fd)


def _verify_prep_symlink(
    store_root_fd: int,
    store_root_path: Path,
    parent_rel: Path,
    target: str,
) -> Path:
    try:
        dest = _dest_rel_from_symlink(store_root_path, parent_rel, target)
        final = _resolve_contained_entry_rel(store_root_fd, store_root_path, dest)
        _entry_mode_at_rel(store_root_fd, store_root_path, final)
    except IndexError as err:
        raise StoreUntrusted("prep store symlink is invalid") from err
    return final


def _symlink_copy_text_from_final(
    store_root_path: Path, parent_rel: Path, final_rel: Path
) -> str:
    link_parent = store_root_path / parent_rel if parent_rel.parts else store_root_path
    dest_path = store_root_path / final_rel if final_rel.parts else store_root_path
    return os.path.relpath(dest_path, link_parent)


def _validate_prep_tree_at(
    store_root_fd: int,
    store_root_path: Path,
    dir_fd: int,
    cur_rel: Path,
) -> None:
    for name in sorted(os.listdir(dir_fd)):
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(name, dir_fd=dir_fd)
            _verify_prep_symlink(store_root_fd, store_root_path, cur_rel, target)
        elif stat.S_ISREG(st.st_mode):
            continue
        elif stat.S_ISDIR(st.st_mode):
            sub = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
            )
            try:
                _validate_prep_tree_at(
                    store_root_fd, store_root_path, sub, cur_rel / name
                )
            finally:
                os.close(sub)
        else:
            raise StoreUntrusted("prep store contains a special file")


def _copy_prep_tree_at(
    store_root_fd: int,
    store_root_path: Path,
    dir_fd: int,
    cur_rel: Path,
    dst: Path,
    *,
    session_mount: bool = False,
) -> None:
    for name in sorted(os.listdir(dir_fd)):
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        target_path = dst / name
        if stat.S_ISLNK(st.st_mode):
            link_target = os.readlink(name, dir_fd=dir_fd)
            final = _verify_prep_symlink(
                store_root_fd, store_root_path, cur_rel, link_target
            )
            os.symlink(
                _symlink_copy_text_from_final(store_root_path, cur_rel, final),
                target_path,
            )
        elif stat.S_ISREG(st.st_mode):
            mode = (
                _session_mount_mode(st, is_dir=False)
                if session_mount
                else _copied_file_mode(st)
            )
            in_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                with (
                    os.fdopen(in_fd, "rb") as inp,
                    open(target_path, "xb") as out,
                ):
                    shutil.copyfileobj(inp, out, length=_CHUNK)
                os.chmod(target_path, mode)
            except OSError:
                raise
        elif stat.S_ISDIR(st.st_mode):
            mode = (
                _session_mount_mode(st, is_dir=True)
                if session_mount
                else _copied_file_mode(st)
            )
            target_path.mkdir(mode=0o700, exist_ok=True)
            sub = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
            )
            try:
                _copy_prep_tree_at(
                    store_root_fd,
                    store_root_path,
                    sub,
                    cur_rel / name,
                    target_path,
                    session_mount=session_mount,
                )
            finally:
                os.close(sub)
            os.chmod(target_path, mode)  # last: it may take the write bit away
        else:
            raise StoreUntrusted("prep store contains a special file")


def _open_scope_lock(root: Path, scope_key: str) -> int:
    if not _safe_segment(scope_key):
        raise StoreUntrusted("invalid scope directory")
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        scopes_fd = os.open(
            "scopes",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=root_fd,
        )
    except OSError as err:
        os.close(root_fd)
        raise StoreUntrusted("the dependency cache scopes are not readable") from err
    try:
        scope_fd = os.open(
            scope_key,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=scopes_fd,
        )
    except OSError as err:
        os.close(scopes_fd)
        os.close(root_fd)
        raise StoreUntrusted("the dependency cache scope is not readable") from err
    try:
        _fstat_private_dir(scope_fd, what="scope directory")
        lock_fd = os.open(
            ".lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=scope_fd,
        )
    finally:
        os.close(scope_fd)
        os.close(scopes_fd)
        os.close(root_fd)
    return lock_fd


def _rmtree_at(parent_fd: int, name: str) -> None:
    """Remove `name` below `parent_fd`, whatever is left of it; raises when another
    uid's entries stay."""
    if not _purge_at(parent_fd, name, set()):
        raise PermissionError(errno.EACCES, "another user owns part of the tree", name)


def _remove_under_store(root: Path, path: Path) -> None:
    rel = _rel_under_store(root, path)
    if not rel.parts:
        raise StoreUntrusted("refusing to remove the dependency cache store root")
    parent_rel = Path(*rel.parts[:-1]) if len(rel.parts) > 1 else Path()
    leaf = rel.parts[-1]
    if parent_rel.parts:
        parent_fd = _open_store_dir(root, parent_rel)
    else:
        parent_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        _rmtree_at(parent_fd, leaf)
    finally:
        os.close(parent_fd)


def _unlink_store_file(root: Path, rel: Path) -> bool:
    """Unlink one file by `openat` from the store root; False when it is gone already.
    A parent directory that is a link raises instead of redirecting the removal."""
    try:
        parent_fd = _open_store_dir(root, rel.parent)
    except FileNotFoundError:
        return False
    try:
        os.unlink(rel.name, dir_fd=parent_fd)
    except FileNotFoundError:
        return False
    finally:
        os.close(parent_fd)
    return True


def _store_files(
    root: Path, top: Path, odd: list[Path] | None = None
) -> Iterator[tuple[Path, os.stat_result]]:
    """The regular files below the store directory `top`, by store-relative path. Walked
    by directory fds from the store root: a link inside is not followed, one on the way
    to `top` raises. An absent `top` has none. `odd` collects every other entry, the
    `<algo>` directories aside."""
    try:
        fd = _open_store_dir(root, top)
    except FileNotFoundError:
        return
    try:
        for cur, dirs, names, dir_fd in os.fwalk(".", dir_fd=fd, follow_symlinks=False):
            for name in (*dirs, *names):
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    yield top / cur / name, st
                elif odd is not None and not (
                    stat.S_ISDIR(st.st_mode) and cur == "." and name in _HEX
                ):
                    odd.append(top / cur / name)
    finally:
        os.close(fd)


_FENCE_TOKEN = re.compile(r"[0-9a-f]{32}")
_FENCE_NAME = re.compile(r"\.f-([0-9a-f]{32})$")


@dataclass
class _Level:
    """One directory a removal is inside of: its name in the level above, its identity,
    the entries still to visit, and whether everything visited so far is gone."""

    name: str
    inode: tuple[int, int]
    todo: list[str]
    clear: bool = True


def _inode(fd: int) -> tuple[int, int]:
    st = os.fstat(fd)
    return st.st_dev, st.st_ino


def _purge_at(parent_fd: int, name: str, blockers: set[tuple[int, int]]) -> bool:
    """Remove `name` below `parent_fd`; True when it is gone.

    A permission failure on an entry owned by a different uid is recorded in
    `blockers` and the walk goes on with the siblings. Worker-owned directories get
    their owner bits back through the fd that was just opened, never through a path.

    A session decides how deep its tree is, so neither the call stack nor the number of
    open descriptors grows with it: only the current directory is held, and the way up
    is `..`, taken only if it is the very directory the walk came down from.
    """
    cur = os.dup(parent_fd)
    try:
        levels = [_Level("", _inode(cur), [name])]
        while True:
            level = levels[-1]
            if level.todo:
                entry = level.todo.pop()
                got = _purge_entry(cur, entry, blockers)
                if isinstance(got, bool):
                    level.clear &= got
                    continue
                os.close(cur)
                cur, names = got
                levels.append(_Level(entry, _inode(cur), names))
                continue
            levels.pop()
            if not levels:
                return level.clear
            up = os.open("..", os.O_RDONLY | os.O_DIRECTORY, dir_fd=cur)
            os.close(cur)
            cur = up
            if _inode(cur) != levels[-1].inode:
                raise StoreUntrusted("a directory was moved while it was removed")
            levels[-1].clear &= level.clear and _purge_rmdir(cur, level.name, blockers)
    finally:
        os.close(cur)


def _purge_entry(
    parent_fd: int, name: str, blockers: set[tuple[int, int]]
) -> bool | tuple[int, list[str]]:
    """Remove one entry that needs no descent and say whether it is gone; for a
    directory with entries of its own, its descriptor and their names instead."""
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if not stat.S_ISDIR(st.st_mode):
        try:
            os.unlink(name, dir_fd=parent_fd)
        except PermissionError:
            blockers.add(_owner_of_parent(parent_fd))
            return False
        return True
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        dir_fd = os.open(name, os.O_RDONLY | flags, dir_fd=parent_fd)
    except PermissionError:
        if not _worker_owns(st):
            blockers.add((st.st_uid, st.st_gid))
            return False
        path_fd = os.open(name, os.O_PATH | flags, dir_fd=parent_fd)
        try:
            if not _worker_owns(os.fstat(path_fd)):
                raise StoreUntrusted("attempt directory changed owner") from None
            os.chmod(f"/proc/self/fd/{path_fd}", 0o700)
        finally:
            os.close(path_fd)
        dir_fd = os.open(name, os.O_RDONLY | flags, dir_fd=parent_fd)
    names: list[str] = []
    entered = False
    try:
        fst = os.fstat(dir_fd)
        if _worker_owns(fst) and fst.st_mode & 0o700 != 0o700:
            os.fchmod(dir_fd, 0o700)
        names = os.listdir(dir_fd)
        if names and not os.access(".", os.X_OK, dir_fd=dir_fd):
            # listed but closed to lookups, `..` included: there is no way back up
            blockers.add((fst.st_uid, fst.st_gid))
            return False
        entered = bool(names)
    finally:
        if not entered:
            os.close(dir_fd)
    return (dir_fd, names) if entered else _purge_rmdir(parent_fd, name, blockers)


def _purge_rmdir(parent_fd: int, name: str, blockers: set[tuple[int, int]]) -> bool:
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except PermissionError:
        blockers.add(_owner_of_parent(parent_fd))
        return False
    return True


def _owner_of_parent(parent_fd: int) -> tuple[int, int]:
    st = os.fstat(parent_fd)
    if _worker_owns(st):  # nothing a foreign helper could fix
        raise PermissionError(errno.EACCES, "worker-owned attempt directory refused")
    return (st.st_uid, st.st_gid)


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
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
        os.close(fd)  # `fdopen` would raise on a directory and keep the descriptor
        return None
    with os.fdopen(fd, "rb") as f:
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
            # parsed to its end first: an error in it discards the entries before it
            parsed = list(_uv_lock(data) if name == "uv.lock" else _npm_lock(data))
            for art in parsed:
                if art.manager == "python" and not wheel_fits(art.filename, platform):
                    continue
                found.setdefault((art.algo, art.digest), art)
        except (
            ValueError,
            TypeError,
            AttributeError,
            UnicodeDecodeError,
            RecursionError,  # nesting past the parser's limit
        ) as err:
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
        blobs: bool = True,
    ) -> None:
        self.root = Path(root).expanduser()
        self.blobs = blobs  # False: a store for session scratch only, nothing cached
        self.max_bytes = max_bytes
        self.max_blob_bytes = max_blob_bytes
        self._workspaces_root = (
            Path(workspaces_root).expanduser() if workspaces_root is not None else None
        )

    def use_store(self) -> None:
        """Trust checks immediately before any store I/O (dependency-cache spec 3.7)."""
        self._guard()

    def assert_scratch(self, path: Path) -> None:
        self.use_store()
        rel = self._assert_under_store(path)
        _assert_scratch_layout(rel)
        if rel.parts:
            parent = Path(*rel.parts[:-1]) if len(rel.parts) > 1 else Path()
            if parent.parts:
                _verify_resolves_under(self.root, parent)

    def assert_mount_source(self, source: Path | str) -> str:
        """Validate the path Docker will bind-mount, as it will be used: the final
        component must be a real directory (never a symbolic link, which the daemon
        would follow to wherever it points then), opened without following links and
        identical to what was inspected, and its canonical location must not overlap
        the private store in either direction. Returns the canonical path, which a
        caller can compare with what the daemon reports afterwards.

        Docker resolves the path again when the container starts, and cannot be handed
        an opened directory. `_fixed_path` narrows who can retarget it until then and
        says what it misses; the window itself stays open."""
        path = Path(source)
        if not path.is_absolute() or ".." in path.parts:
            raise StoreUntrusted(
                "the workspace mount source must be a clean absolute path"
            )
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            pass
        except OSError as err:
            raise StoreUntrusted("the workspace mount source is not readable") from err
        else:
            if stat.S_ISLNK(st.st_mode):
                raise StoreUntrusted("the workspace mount source is a symbolic link")
            if not stat.S_ISDIR(st.st_mode):
                raise StoreUntrusted("the workspace mount source is not a directory")
            try:
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError as err:
                raise StoreUntrusted("the workspace mount source changed") from err
            try:
                now = os.fstat(fd)
            finally:
                os.close(fd)
            if (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
                raise StoreUntrusted("the workspace mount source changed")
        return self._outside_store(path)

    def assert_bind_source(
        self, source: Path | str, task_writable: Iterable[Path | str] = ()
    ) -> str:
        """Validate any other bind source of a session container: an attempt directory
        of this store, or a path outside it that no name in a `task_writable` tree
        takes part in and that passes `_fixed_path`."""
        path = Path(source)
        if not path.is_absolute() or ".." in path.parts:
            raise StoreUntrusted("a mount source must be a clean absolute path")
        if path.is_relative_to(self.root):
            return self.attempt_mount_source(path)
        return self._outside_store(path, task_writable)

    def _outside_store(
        self, path: Path, task_writable: Iterable[Path | str] = ()
    ) -> str:
        real = _fixed_path(path, task_writable)
        if _dirs_overlap(real, self.root):
            raise StoreUntrusted("a mount source overlaps the private dependency store")
        return str(real)

    def _guard(self) -> None:
        _assert_store_path(self.root, workspaces=self._workspaces_root)
        for name in _STORE_TOP:
            child = self.root / name
            if child.exists() or child.is_symlink():
                _assert_store_child(child, what=name)

    def prep_dir(self, scope: DepScope, eco_id: str, digest: str) -> Path:
        if eco_id not in _PREP_ECOS or not _SHA256_HEX.fullmatch(digest):
            raise StoreUntrusted("invalid dependency prep path")
        if not _safe_segment(scope.key) or not _safe_segment(eco_id):
            raise StoreUntrusted("invalid dependency prep path")
        short = digest[:12]
        if not _safe_segment(short):
            raise StoreUntrusted("invalid dependency prep path")
        return self.root / "preps" / scope.key / eco_id / digest

    def _assert_under_store(self, path: Path) -> Path:
        return _rel_under_store(self.root, path)

    def _verify_exists_under(self, path: Path) -> Path:
        rel = self._assert_under_store(path)
        if rel.parts:
            _verify_resolves_under(self.root, rel)
        return rel

    def _assert_scope_layout(self, scope: DepScope) -> None:
        scopes = self.root / "scopes"
        if scopes.exists() or scopes.is_symlink():
            _assert_store_child(scopes, what="scopes")
        base = self.scope_dir(scope)
        if base.exists() or base.is_symlink():
            _assert_store_child(base, what="scope directory")

    def remove_under_store(self, path: Path) -> None:
        self.use_store()
        _remove_under_store(self.root, path)

    def read_json_under_store(self, path: Path, *, what: str) -> dict[str, object]:
        self.use_store()
        rel = self._assert_under_store(path)
        if len(rel.parts) < 2:
            raise StoreUntrusted(f"the dependency cache {what} is not readable")
        parent = Path(*rel.parts[:-1])
        _verify_resolves_under(self.root, parent)
        file_fd = -1
        dir_fd = _open_store_dir(self.root, parent)
        try:
            try:
                file_fd = os.open(
                    rel.parts[-1],
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=dir_fd,
                )
            except OSError as err:
                raise StoreUntrusted(
                    f"the dependency cache {what} is not readable"
                ) from err
            try:
                st = os.fstat(file_fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_LOCKFILE_BYTES:
                    raise StoreUntrusted(
                        f"the dependency cache {what} is not a plain file"
                    )
                handle_fd, file_fd = file_fd, -1  # fdopen owns the fd from here
                with os.fdopen(handle_fd, "rb") as handle:
                    parsed = json.load(handle)
            except (OSError, ValueError) as err:
                raise StoreUntrusted(
                    f"the dependency cache {what} is not readable"
                ) from err
        finally:
            if file_fd >= 0:
                os.close(file_fd)
            os.close(dir_fd)
        if not isinstance(parsed, dict):
            raise StoreUntrusted(f"the dependency cache {what} is not readable")
        return parsed

    def verify_prep_output_store(self, store_path: Path) -> None:
        """Refuse prep-container output outside the contained symlink policy."""
        self.use_store()
        rel = self._assert_under_store(store_path)
        store_root_path = self.root / rel
        fd = _open_store_dir(self.root, rel)
        try:
            st = os.fstat(fd)
            if stat.S_ISLNK(st.st_mode):
                raise StoreUntrusted("prep output is a symbolic link")
            if not stat.S_ISDIR(st.st_mode):
                raise StoreUntrusted("prep output is not a directory")
            _validate_prep_tree_at(fd, store_root_path, fd, Path("."))
            if _worker_owns(st):  # publishing moves it, which needs its write bit
                os.fchmod(fd, _copied_file_mode(st) | 0o700)
        finally:
            os.close(fd)

    def prep_store_relpath(self, published: Path, store_name: str) -> Path:
        if store_name not in _PREP_STORE_NAMES:
            raise StoreUntrusted("invalid prep store name")
        store_path = published / store_name
        rel = self._assert_under_store(store_path)
        self.use_store()
        _verify_resolves_under(self.root, rel)
        store_root_path = self.root / rel
        fd = _open_store_dir(self.root, rel)
        try:
            st = os.fstat(fd)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise StoreUntrusted("prep store is not a real directory")
            _validate_prep_tree_at(fd, store_root_path, fd, Path("."))
        finally:
            os.close(fd)
        return rel

    def open_directory_lock(self, directory: Path) -> int:
        """Create or open `.lock` under a verified private directory inside the store."""
        self.use_store()
        rel = self._assert_under_store(directory)
        _mkdir_private_openat(self.root, rel)
        dir_fd = _open_store_dir(self.root, rel)
        try:
            lock_fd = os.open(
                ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd
            )
        finally:
            os.close(dir_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        return lock_fd

    def link_prep_store(self, src_rel: Path, dst: Path) -> None:
        """Copy a validated prep store tree into a private attempt directory."""
        self.use_store()
        dst_rel = self._assert_under_store(dst)
        _mkdir_private_openat(self.root, dst_rel)
        if dst.exists() or dst.is_symlink():
            _remove_under_store(self.root, dst)
        _mkdir_private_openat(self.root, dst_rel)
        store_root_path = self.root / src_rel
        src_fd = _open_store_dir(self.root, src_rel)
        try:
            _validate_prep_tree_at(src_fd, store_root_path, src_fd, Path("."))
            _copy_prep_tree_at(
                src_fd,
                store_root_path,
                src_fd,
                Path("."),
                dst,
                session_mount=True,
            )
        finally:
            os.close(src_fd)
        for path in (dst.parent, dst):
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise StoreUntrusted("attempt prep directory layout is invalid")
            os.chmod(path, _session_mount_mode(st, is_dir=True))

    def _mkdir_private(self, path: Path) -> None:
        """A directory under the store at mode 0700; refuse to chmod one that exists."""
        rel = self._assert_under_store(path)
        _mkdir_private_openat(self.root, rel)

    def scope_dir(self, scope: DepScope) -> Path:
        return self.root / "scopes" / scope.key

    def blob_path(self, scope: DepScope, algo: str, digest: str) -> Path:
        return self.scope_dir(scope) / "blobs" / algo / digest

    def _blob_readable(self, scope: DepScope, algo: str, digest: str) -> bool:
        try:
            rel = self._assert_under_store(self.blob_path(scope, algo, digest))
            fd = _open_store_regfile(self.root, rel)
        except (OSError, StoreUntrusted):
            return False
        os.close(fd)
        return True

    @contextlib.contextmanager
    def _locked(self, scope: DepScope) -> Generator[Path]:
        self._guard()
        self._assert_scope_layout(scope)
        scope_rel = self._assert_under_store(self.root / "scopes")
        _mkdir_private_openat(self.root, scope_rel)
        base = self.scope_dir(scope)
        base_rel = self._assert_under_store(base)
        _mkdir_private_openat(self.root, base_rel)
        _mkdir_private_openat(self.root, self._assert_under_store(base / "tmp"))
        base_fd = _open_store_dir(self.root, base_rel)
        try:
            fd = os.open(
                ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=base_fd
            )
        finally:
            os.close(base_fd)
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
        self.use_store()
        rel = self._assert_under_store(scratch)
        _assert_scratch_layout(rel)
        if scratch.exists() or scratch.is_symlink():
            self._verify_exists_under(scratch)
            _remove_under_store(self.root, scratch)
        self._mkdir_private(scratch)
        for sub in ("wheelhouse", "npm", "pip"):
            self._mkdir_private(scratch / sub)
        prepared = Prepared(scratch, scope, Report())
        if workspace is None:
            return prepared
        for art in locked_artifacts(workspace, scope.platform):
            self._materialize(prepared, art)
        return prepared

    def make_session_scratch(self, scratch: Path) -> Path:
        """A fresh attempt directory for the session's `TMPDIR` and caches. The session
        may run as another uid, so it is open to all; its parents stay `0700`."""
        self.assert_scratch(scratch)
        if scratch.exists() or scratch.is_symlink():
            self._verify_exists_under(scratch)
            _remove_under_store(self.root, scratch)
        for path in (scratch, scratch / "tmp", scratch / "cache"):
            self._mkdir_private(path)
        for path in (scratch, scratch / "tmp", scratch / "cache"):
            os.chmod(path, 0o777)  # noqa: S103 - reachable only through the bind mount
        return scratch

    def scratch_bytes(self, scratch: Path) -> int:
        """Allocated bytes below an attempt directory a session is writing to: walked
        by directory fds, never through a link; what vanishes, cannot be read or lies
        deeper than `_MEASURE_DEPTH` is not counted."""
        fd = _open_store_dir(self.root, self._attempt_rel(scratch))
        total = 0
        linked: set[int] = set()
        try:
            for at, dirs, files, dir_fd in os.fwalk(
                ".", dir_fd=fd, follow_symlinks=False
            ):
                if at.count("/") >= _MEASURE_DEPTH:
                    dirs.clear()
                for name in files:
                    with contextlib.suppress(OSError):
                        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                        if st.st_nlink > 1:
                            if st.st_ino in linked:
                                continue
                            linked.add(st.st_ino)
                        total += st.st_blocks * 512
        finally:
            os.close(fd)
        return total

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
        blob_rel = self._assert_under_store(blob)
        try:
            fd = _open_store_regfile(self.root, blob_rel)
        except (OSError, StoreUntrusted):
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
            _unlink_store_file(self.root, dest.relative_to(self.root))
            with self._locked(prepared.scope):
                _unlink_store_file(self.root, blob_rel)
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
            if self._blob_readable(prepared.scope, a.algo, a.digest)
        }
        wanted = {k for k in pinned if k not in stored}
        if not wanted:
            return result
        with self._locked(prepared.scope) as base:
            tmp_fd = _open_store_dir(self.root, self._assert_under_store(base / "tmp"))
            try:
                for leftover in os.listdir(tmp_fd):  # an interrupted admission
                    _rmtree_at(tmp_fd, leftover)
            finally:
                os.close(tmp_fd)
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
        # over the whole quota, eviction would empty the scope and then drop it too
        limit = min(self.max_blob_bytes, self.max_bytes)
        with os.fdopen(fd, "rb") as src:
            st = os.fstat(src.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                return 0
            tmp_fd, tmp_name = _mkstemp(base / "tmp")
            hashes = {"sha256": hashlib.sha256(), "sha512": hashlib.sha512()}
            size = 0
            try:
                with os.fdopen(tmp_fd, "wb") as out:
                    while chunk := src.read(_CHUNK):
                        size += len(chunk)
                        if size > limit:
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
                final = self._assert_under_store(self.blob_path(scope, *key))
                blobs_fd = _open_store_dir(self.root, final.parent, create=True)
                try:
                    os.chmod(tmp_name, 0o400)
                    # atomic; same digest means same bytes
                    os.replace(tmp_name, final.name, dst_dir_fd=blobs_fd)
                finally:
                    os.close(blobs_fd)
                wanted.discard(key)
                return size
            finally:
                _unlink_store_file(self.root, Path(tmp_name).relative_to(self.root))

    def _evict(self, base: Path) -> int:
        """Remove least recently used blobs until the scope is within its quota.
        The caller holds the scope lock."""
        top = self._assert_under_store(base / "blobs")
        blobs = [
            (st.st_mtime, st.st_size, rel) for rel, st in _store_files(self.root, top)
        ]
        total = sum(b[1] for b in blobs)
        evicted = 0
        for _, size, rel in sorted(blobs, key=lambda b: (b[0], str(b[2]))):
            if total <= self.max_bytes:
                break
            _unlink_store_file(self.root, rel)
            total -= size
            evicted += 1
        return evicted

    def reclaim(
        self, *, need_bytes: int, max_items: int, max_bytes: int, dry_run: bool
    ) -> Reclaimed:
        """Disk pressure (disk-pressure spec 3.3): remove least recently served blobs
        across every scope until `need_bytes` are freed or a per-pass limit is hit.
        Only a regular file at `scopes/<key>/blobs/<algo>/<digest>` whose name is a
        digest of that algorithm counts; anything else is left and counted unknown, and
        so is a scope that is not a private directory or is reached through a link.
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
            top = Path("scopes", scope.name, "blobs")
            odd: list[Path] = []
            try:
                _assert_store_child(scopes / scope.name, what="scope directory")
                files = list(_store_files(self.root, top, odd))
            except OSError as err:
                log.warning("dependency cache: %s not reclaimed: %s", top, err)
                out.unknown += 1
                continue
            out.unknown += len(odd)
            for rel, st in files:
                pattern = _HEX.get(rel.parent.name)
                if (
                    pattern is None
                    or not pattern.match(rel.name)
                    or rel.parent.parent != top
                ):
                    out.unknown += 1
                    continue
                blobs.append((st.st_mtime, scope.name, st.st_blocks * 512, rel))
        refused: set[str] = set()
        for _, key, size, rel in sorted(blobs, key=lambda b: (b[0], str(b[3]))):
            if out.bytes >= need_bytes:
                break
            if key in refused:
                continue
            if out.items >= max_items or out.bytes + size > max_bytes:
                out.limited = True
                break
            if not dry_run:
                try:
                    fd = _open_scope_lock(self.root, key)
                except OSError as err:
                    log.warning("dependency cache: %s not reclaimed: %s", key, err)
                    out.unknown += 1
                    refused.add(key)
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    if not _unlink_store_file(self.root, rel):
                        continue  # evicted by a harvest meanwhile
                finally:
                    os.close(fd)
            out.items += 1
            out.bytes += size
        return out

    def _attempt_rel(self, path: Path) -> Path:
        """The store-relative path of an attempt copy: a scratch directory below an
        instance, or an entry of `quarantine/<instance>/<container>/`."""
        self.use_store()
        rel = self._assert_under_store(path)
        if rel.parts and rel.parts[0] == "quarantine":
            if len(rel.parts) != 4 or not _INSTANCE_SEGMENT.fullmatch(rel.parts[1]):
                raise StoreUntrusted("a quarantine path must name one attempt entry")
            return rel
        _assert_scratch_layout(rel)
        if len(rel.parts) < 3:
            raise StoreUntrusted("attempt path is too broad")
        return rel

    def discard_attempt(self, attempt_dir: Path) -> frozenset[tuple[int, int]]:
        """Remove an attempt copy once its session container is confirmed stopped.

        Every step is anchored on directory fds with `O_NOFOLLOW`, so a symlink the
        task planted is unlinked, never followed. Worker-owned directories that the
        session left unreadable are fixed through their own fd. Entries that another
        uid made unreadable or unwritable cannot be removed from here: the result is
        the set of `(uid, gid)` owners that block the removal, empty when the tree is
        gone. Raises for anything else (a path outside the layout, I/O errors).
        """
        rel = self._attempt_rel(attempt_dir)
        parent_fd = _open_store_dir(self.root, Path(*rel.parts[:-1]))
        blockers: set[tuple[int, int]] = set()
        try:
            _purge_at(parent_fd, rel.parts[-1], blockers)
        finally:
            os.close(parent_fd)
        return frozenset(blockers)

    def attempt_mount_source(self, attempt_dir: Path) -> str:
        """The host path of an attempt directory that exists as a real directory."""
        rel = self._attempt_rel(attempt_dir)
        os.close(_open_store_dir(self.root, rel))
        return str(self.root / rel)

    def quarantine_attempt(
        self, attempt_dir: Path, key: str, *, fence_token: str | None = None
    ) -> Path | None:
        """Move an attempt copy out of `scratch/` without touching its contents.

        `key` is the session container's name. Nothing is read, changed or deleted
        inside the tree, so a task that is somehow still running keeps its bind mount
        (it follows the inode) and later scratch cleanup never meets this debris.
        Only an entry the worker owns is moved; None when it is already gone.
        """
        rel = self._attempt_rel(attempt_dir)
        if rel.parts[0] != "scratch" or not _safe_segment(key):
            raise StoreUntrusted("only scratch attempts can be quarantined")
        qrel = Path("quarantine", rel.parts[1], key)
        _mkdir_private_openat(self.root, qrel, durable=fence_token is not None)
        src_fd = _open_store_dir(self.root, Path(*rel.parts[:-1]))
        try:
            dst_fd = _open_store_dir(self.root, qrel)
            try:
                try:
                    st = os.stat(rel.parts[-1], dir_fd=src_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return None
                if not stat.S_ISDIR(st.st_mode) or not _worker_owns(st):
                    raise StoreUntrusted("an attempt directory changed type or owner")
                dest = f"{rel.parts[-1][:100]}-{uuid.uuid4().hex[:8]}"
                if fence_token is not None:
                    dest += f".f-{fence_token}"
                os.rename(rel.parts[-1], dest, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
                try:
                    os.fsync(dst_fd)
                    os.fsync(src_fd)
                except OSError:
                    if fence_token is None:
                        pass  # a plain quarantine is best effort
                    else:  # a fence must be durable or must not exist: undo it
                        os.rename(
                            dest, rel.parts[-1], src_dir_fd=dst_fd, dst_dir_fd=src_fd
                        )
                        raise
            finally:
                os.close(dst_fd)
        finally:
            os.close(src_fd)
        return self.root / qrel / dest

    def fence_begin(self, attempt_dir: Path, key: str, token: str) -> Path:
        """Fence an attempt *before* a helper creation that may end unsettled, in one
        atomic rename: a scratch attempt moves into quarantine, a quarantine entry is
        renamed in place, and the new name ends in `.f-<token>`. The fence is the name,
        so there is no marker to fail to write and no instant at which the attempt is
        quarantined but unfenced (or fenced but still in scratch). If the rename or its
        directory fsync fails nothing is left changed and no helper may be created.
        Returns the entry's new path."""
        if not _FENCE_TOKEN.fullmatch(token):
            raise StoreUntrusted("a fence token must be 32 hex characters")
        rel = self._attempt_rel(attempt_dir)
        if _FENCE_NAME.search(rel.parts[-1]) or ".f-" in rel.parts[-1]:
            raise StoreUntrusted("the attempt is already fenced")
        if rel.parts[0] == "scratch":
            moved = self.quarantine_attempt(attempt_dir, key, fence_token=token)
            if moved is None:
                raise FileNotFoundError(errno.ENOENT, "the attempt directory is gone")
            return moved
        # the entry's ancestors may predate a durable fsync (a plain quarantine)
        _mkdir_private_openat(self.root, Path(*rel.parts[:-1]), durable=True)
        parent_fd = _open_store_dir(self.root, Path(*rel.parts[:-1]))
        try:
            old, new = rel.parts[-1], f"{rel.parts[-1]}.f-{token}"
            os.rename(old, new, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            try:
                os.fsync(parent_fd)
            except OSError:
                os.rename(new, old, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                raise
        finally:
            os.close(parent_fd)
        return attempt_dir.parent / new

    def fence_end(self, entry: Path, token: str) -> Path:
        """Lift a fence once its helper creation is settled: rename the entry back.
        A failure leaves the entry fenced, which is the safe direction."""
        rel = self._attempt_rel(entry)
        suffix = f".f-{token}"
        if not rel.parts[-1].endswith(suffix):
            raise StoreUntrusted("the attempt is not fenced by this token")
        parent_fd = _open_store_dir(self.root, Path(*rel.parts[:-1]))
        try:
            plain = rel.parts[-1][: -len(suffix)]
            os.rename(rel.parts[-1], plain, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            with contextlib.suppress(OSError):
                os.fsync(parent_fd)  # losing this only reverts to the fenced name
        finally:
            os.close(parent_fd)
        return entry.parent / plain

    @staticmethod
    def fence_token(entry: Path) -> str | None:
        """The token fencing `entry` (from its name), "unreadable" for a damaged fence
        name that can never be cleared, or None when it is not fenced."""
        if m := _FENCE_NAME.search(entry.name):
            return m.group(1)
        return "unreadable" if ".f-" in entry.name else None

    def launch_begin(self, instance: str, token: str) -> None:
        """Durably record, before `docker run`, that a container of this instance may
        come to exist: an empty directory `launches/<instance>/<token>`, fsynced.
        Raises when it cannot be recorded, so the caller must not launch."""
        self.use_store()
        if not _FENCE_TOKEN.fullmatch(token) or not _INSTANCE_SEGMENT.fullmatch(
            instance
        ):
            raise StoreUntrusted("invalid launch record")
        rel = Path("launches", instance)
        _mkdir_private_openat(self.root, rel, durable=True)
        fd = _open_store_dir(self.root, rel)
        try:
            os.mkdir(token, 0o700, dir_fd=fd)
            try:
                os.fsync(fd)
            except OSError:
                with contextlib.suppress(OSError):  # not durable: not a record
                    os.rmdir(token, dir_fd=fd)
                raise
        finally:
            os.close(fd)

    def launch_end(self, instance: str, token: str) -> None:
        """Forget a launch record once its container's outcome is known."""
        self.use_store()
        if not _FENCE_TOKEN.fullmatch(token):
            raise StoreUntrusted("invalid launch record")
        fd = _open_store_dir(self.root, Path("launches", instance))
        try:
            with contextlib.suppress(FileNotFoundError):
                os.rmdir(token, dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(fd)

    def launch_tokens(self, instance: str) -> list[str]:
        """Launch records still standing: each one is a container that may exist."""
        self.use_store()
        return [
            n
            for n in self._quarantine_names(Path("launches", instance))
            if _FENCE_TOKEN.fullmatch(n)
        ]

    def scratch_children(self, instance: str) -> list[Path]:
        self.use_store()
        base = Path("scratch", instance)
        return [self.root / base / n for n in self._quarantine_names(base)]

    def quarantine_keys(self, instance: str) -> list[str]:
        """Container names that have quarantined attempts for this instance."""
        self.use_store()
        return self._quarantine_names(Path("quarantine", instance))

    def quarantine_entries(self, instance: str, key: str) -> list[Path]:
        self.use_store()
        base = Path("quarantine", instance, key)
        return [self.root / base / n for n in self._quarantine_names(base)]

    def _quarantine_names(self, rel: Path) -> list[str]:
        try:
            fd = _open_store_dir(self.root, rel)
        except FileNotFoundError:
            return []
        try:
            return sorted(n for n in os.listdir(fd) if _safe_segment(n))
        finally:
            os.close(fd)

    def drop_quarantine_key(self, instance: str, key: str) -> None:
        """Remove the (empty) per-container quarantine directory."""
        self.use_store()
        parent_fd = _open_store_dir(self.root, Path("quarantine", instance))
        try:
            with contextlib.suppress(FileNotFoundError, OSError):
                os.rmdir(key, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)

    def discard_dir(self, path: Path) -> None:
        self.use_store()
        rel = self._assert_under_store(path)
        _assert_scratch_layout(rel)
        if not path.exists() and not path.is_symlink():
            return
        self._verify_exists_under(path)
        _remove_under_store(self.root, path)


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


def from_env(env: Mapping[str, str], workspaces_root: str) -> DepCache | None:
    """`ARGUS_DEP_CACHE_DIR` turns the cache on; unset leaves every install cold.
    The store must lie outside the workspaces root, which task containers mount."""
    key = "ARGUS_DEP_CACHE_DIR"
    if not (env.get(key) or "").strip():
        return None
    store, tasks = _configured_store(env[key], key, workspaces_root)
    return DepCache(store, max_bytes=_max_bytes(env), workspaces_root=tasks)


def _max_bytes(env: Mapping[str, str]) -> int:
    max_bytes = int(env.get("ARGUS_DEP_CACHE_MAX_BYTES") or DEFAULT_MAX_BYTES)
    if max_bytes <= 0:
        raise ValueError("ARGUS_DEP_CACHE_MAX_BYTES must be positive")
    return max_bytes


def store_from_env(env: Mapping[str, str], workspaces_root: str) -> DepCache | None:
    """The worker's private store: the dependency cache's when it is on, else one that
    holds session scratch (3.9) and declared preparations (3.6), else None
    (`ARGUS_WORKER_SCRATCH_DIR=off`)."""
    key = "ARGUS_WORKER_SCRATCH_DIR"
    raw = (env.get(key) or "").strip()
    cache = from_env(env, workspaces_root)
    if cache is not None:
        if raw not in ("", "off"):
            raise ValueError(
                f"{key} names a directory but the scratch lives in ARGUS_DEP_CACHE_DIR; "
                "set only one of them"
            )
        return cache
    if raw == "off":
        return None
    store, tasks = _configured_store(raw or DEFAULT_SCRATCH_DIR, key, workspaces_root)
    return DepCache(
        store, max_bytes=_max_bytes(env), workspaces_root=tasks, blobs=False
    )


def _configured_store(raw: str, key: str, workspaces_root: str) -> tuple[Path, Path]:
    store = _normalize_config_dir(raw, label=key)
    tasks = _normalize_config_dir(workspaces_root, label="ARGUS_WORKSPACES_ROOT")
    try:
        _assert_no_workspace_overlap(store, tasks, label=key)
    except StoreUntrusted as err:
        raise ValueError(str(err)) from err
    try:
        st = os.lstat(store)
    except OSError as err:
        if err.errno != errno.ENOENT:
            raise ValueError(f"{key} is not readable") from err
    else:
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"{key} must not be a symbolic link")
    return store, tasks
