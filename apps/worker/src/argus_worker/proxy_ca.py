"""The credential proxy's public CA on the worker host, mounted into task containers.

The CA certificate is public. The worker fetches it from the API, keeps one copy in a
directory it owns (the container never mounts the directory, only the file, read-only)
and rewrites it atomically when the API serves a different one.

A task can run with the worker's uid, so a directory it can write is never used: it
could point the name elsewhere and have the worker's own mkdir, chmod and rename follow.
"""

import contextlib
import errno
import os
import stat
import uuid
from collections.abc import Iterable
from pathlib import Path

from argus_worker.api_client import ArgusClient
from argus_worker.runner import Mount
from argus_worker.sessions.wiring import CA_CONTAINER_PATH


class ProxyUnavailable(RuntimeError):
    """The install's credential proxy is off or not ready: a configuration failure."""


PROXY_HINT = (
    "set ARGUS_CREDENTIAL_PROXY_BIND on the Argus API, or recreate the worker "
    "with `argus worker setup --native`"
)


class CaDirectoryUnsafe(ProxyUnavailable):
    """The CA directory is reached through a directory a task can write."""

    def __init__(self, directory: Path) -> None:
        super().__init__(
            f"the proxy CA directory {directory} goes through a task workspace; set "
            "ARGUS_PROXY_CA_DIR to a directory outside ARGUS_WORKSPACES_ROOT"
        )


_MAX_LINKS = 40
# Only to walk: search permission is enough, as it is for a path.
_WALK = (
    getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
)


def _is_any_of(held: int, trees: Iterable[Path]) -> bool:
    now = os.fstat(held)
    for tree in trees:
        with contextlib.suppress(FileNotFoundError):
            if os.path.samestat(now, os.stat(tree)):
                return True
    return False


def _open_directory(directory: Path, task_writable: Iterable[Path]) -> int:
    """Open `directory`, creating what is missing, and return its descriptor.

    Every component is opened from the descriptor of the one before, links are read
    and followed here, and no name is looked up or created in a directory at or below
    a `task_writable` one: from `/`, the way down passes through that directory, and it
    is recognised by the inode of the open descriptor. So what was judged is what is
    used, and a task cannot swap a name in between. Not seen: a mount alias of a
    directory further down such a tree, and trees that are not listed."""
    trees = list(task_writable)
    path = directory.absolute()
    real = Path(os.path.realpath(path))
    if any(real.is_relative_to(os.path.realpath(tree)) for tree in trees):
        # by name, for a tree that does not exist yet (the walk would create it)
        raise CaDirectoryUnsafe(directory)
    held = os.open("/", _WALK)
    todo, links = list(reversed(path.parts[1:])), 0
    try:
        while True:
            if _is_any_of(held, trees):
                raise CaDirectoryUnsafe(directory)
            if not todo:
                return held
            name = todo.pop()
            try:
                inner = os.open(name, _WALK, dir_fd=held)
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o755, dir_fd=held)
                inner = os.open(name, _WALK, dir_fd=held)
            except OSError as err:
                if err.errno not in (errno.ENOTDIR, errno.ELOOP):
                    raise
                if not stat.S_ISLNK(
                    os.stat(name, dir_fd=held, follow_symlinks=False).st_mode
                ):
                    raise
                links += 1
                if links > _MAX_LINKS:
                    raise
                target = Path(os.readlink(name, dir_fd=held))
                todo += reversed(target.parts[target.is_absolute() :])
                if not target.is_absolute():
                    continue
                inner = os.open("/", _WALK)
            os.close(held)
            held = inner
    except BaseException:
        os.close(held)
        raise


class ProxyCa:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "proxy-ca.pem"

    @property
    def mount(self) -> Mount:
        return Mount(str(self.path), CA_CONTAINER_PATH, read_only=True)

    async def refresh(
        self, client: ArgusClient, task_writable: Iterable[Path] = ()
    ) -> bool:
        """Fetch the CA and store it when it changed. True when the file was written.
        Raises `CaDirectoryUnsafe`, with nothing written, when the directory is reached
        through one of the `task_writable` directories."""
        pem = await client.proxy_ca()
        if not pem.strip():
            raise ProxyUnavailable("the credential proxy served an empty CA")
        held = _open_directory(self.directory, task_writable)
        try:
            if self._read(held) == pem:
                return False
            self._write(held, pem)
        finally:
            os.close(held)
        return True

    def _read(self, held: int) -> str | None:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(self.path.name, flags, dir_fd=held)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            return f.read().decode(errors="replace")

    def _write(self, held: int, pem: str) -> None:
        os.chmod(".", 0o755, dir_fd=held)  # noqa: S103 - public CA, readable by the container user
        tmp = f".proxy-ca-{uuid.uuid4().hex}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(tmp, flags, 0o600, dir_fd=held)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(pem)
                os.fchmod(f.fileno(), 0o644)
            os.replace(tmp, self.path.name, src_dir_fd=held, dst_dir_fd=held)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=held)
            raise
