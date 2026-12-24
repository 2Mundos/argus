"""Task inputs (task inputs spec 3.4-3.7): the attachments an orchestrator shared with
a task's workers, downloaded by the worker (the host process, which holds the worker
token) into a task-local directory the session container mounts, verified by size and
SHA-256 before the model is told about them. The model reads files, never the API.

Port of `integrations/nanoclaw/argus-inputs.ts` and of the `inputsPreflight`,
`inputsAfterAttempt` and `postInputReceipt` glue of `argus.ts`.

Content never reaches a log line, an error, a receipt or the prompt: only artifact
ids, sizes, hashes and reason codes do.

Every directory is held open as a file descriptor and every operation names a leaf
relative to it (`dir_fd`), so the kernel resolves only the leaf, inside the directory
that was checked: an ancestor the session renames or swaps for a link afterwards
cannot redirect a write, an unlink or a rename. Leaves are always validated names (no
separator) and never followed.
"""

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import stat
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, ClassVar, Final, Literal, Protocol

from argus_worker.api_client import ArgusClient

log = logging.getLogger(__name__)

# Below the agent group directory; the session container sees it under /workspace/agent.
TASK_INPUTS_DIR: Final = "task-inputs"
INPUT_MANIFEST: Final = "manifest.json"
INPUT_VERIFIER: Final = "verify-inputs.mjs"
INPUT_CONSUMED: Final = "consumed.json"
PARTIAL_DIR: Final = ".partial"
CONTAINER_GROUP_DIR: Final = "/workspace/agent"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REF = re.compile(
    r"attachment:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r":([0-9a-f]{64})"
)
# The server's artifact name rule (artifacts/service.py), re-checked on the host.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_DEVICE = re.compile(
    r"(con|prn|aux|nul|conin\$|conout\$|com[0-9]|lpt[0-9])(\..*)?", re.IGNORECASE
)
_DOTS = re.compile(r"\.+")
_CONTENT_RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)")
_RESERVED = frozenset({INPUT_MANIFEST, INPUT_VERIFIER, INPUT_CONSUMED})
MAX_TRANSFERS: Final = 3
BACKOFF_MS: Final = 500
IDLE_TIMEOUT_MS: Final = 60_000
HASH_CHUNK: Final = 64 * 1024
# The manifest and consumed.json are a few hundred bytes per input; more is not ours.
JSON_MAX_BYTES: Final = 1024 * 1024
DEFAULT_MAX_BYTES: Final = 100 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES: Final = 256 * 1024 * 1024
DEFAULT_MAX_FILES: Final = 20
_MAX_SAFE_INT: Final = 2**53 - 1

InputFailureReason = Literal[
    "env_input_unavailable", "env_input_invalid", "env_input_limit"
]
# The receipt reason codes the API accepts (artifacts/inputs.py `InputFailure`).
ReceiptFailure = Literal["unavailable", "invalid", "limit", "corrupt"]
ReceiptState = Literal["materialized", "verified", "consumed", "failed"]

# A task-input sleep: seconds, injectable so tests never wait.
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class InputReceipt:
    artifact_id: str
    state: ReceiptState
    sha256: str | None = None
    size: int | None = None
    reason: ReceiptFailure | None = None

    def body(self) -> dict[str, Any]:
        """The receipt without its artifact id (that is in the URL), unset keys omitted."""
        out: dict[str, Any] = {"state": self.state}
        if self.sha256 is not None:
            out["sha256"] = self.sha256
        if self.size is not None:
            out["size"] = self.size
        if self.reason is not None:
            out["reason"] = self.reason
        return out


ReceiptSink = Callable[[InputReceipt], Awaitable[None]]


@dataclass(frozen=True)
class RequiredInput:
    """The continuation WIP reference of a required input."""

    artifact_id: str
    sha256: str


@dataclass(frozen=True)
class InputLimits:
    max_bytes: int
    max_total_bytes: int
    max_files: int


@dataclass(frozen=True)
class TaskInputListing:
    """One entry of `GET /tasks/{id}/inputs`, the only authority for id, size, hash."""

    id: str
    task_id: str
    name: object
    size: int
    sha256: str
    worker_readable: bool | None = None


@dataclass(frozen=True)
class MaterializedInput:
    artifact_id: str
    # None when the server's name was rejected: a rejected name is never shown.
    name: str | None
    size: int
    sha256: str
    state: Literal["verified", "failed"]
    attempt: int
    required: bool
    reason: InputFailureReason | None = None
    # Host and container paths; None for a failed input.
    path: str | None = None
    container_path: str | None = None
    # True when a verified file of an earlier run was kept without a download.
    reused: bool = False

    def manifest_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "artifact_id": self.artifact_id,
            "name": self.name,
            "size": self.size,
            "sha256": self.sha256,
            "state": self.state,
            "attempt": self.attempt,
            "required": self.required,
        }
        if self.reason is not None:
            entry["reason"] = self.reason
        return entry


@dataclass(frozen=True)
class InputsOk:
    ok: ClassVar[Literal[True]] = True
    inputs: list[MaterializedInput]
    # `{version, task_id, attempt, inputs}` as written to manifest.json.
    manifest: dict[str, Any] | None = None
    # The task inputs directory on the host, once one was written.
    dir: str | None = None
    # The listing could not be read and nothing was required (an older server, say).
    skipped: str | None = None


@dataclass(frozen=True)
class InputsFailed:
    ok: ClassVar[Literal[False]] = False
    reason: InputFailureReason
    error: str
    artifact_id: str | None = None


InputsResult = InputsOk | InputsFailed


class InputResponse(Protocol):
    """What the transfer needs of a content answer (an `httpx.Response` fits)."""

    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    def aiter_bytes(self) -> AsyncIterator[bytes]: ...


class InputsSource(Protocol):
    """How the worker reaches Argus with its own worker token."""

    async def list(self, task_id: str) -> object:
        """`GET /tasks/{id}/inputs`, parsed. Raises an error carrying `status` on an
        HTTP error."""
        ...

    def content(
        self, artifact_id: str, range_header: str | None
    ) -> AbstractAsyncContextManager[InputResponse]:
        """`GET /artifacts/{id}/content` with an optional `Range` header, as an open
        stream; any status is yielded, not raised. Leaving the context closes it."""
        ...


class ClientInputsSource:
    """`InputsSource` over the worker's `ArgusClient`."""

    def __init__(self, client: ArgusClient) -> None:
        self._client = client

    async def list(self, task_id: str) -> object:
        return await self._client.list_inputs(task_id)

    def content(
        self, artifact_id: str, range_header: str | None
    ) -> AbstractAsyncContextManager[InputResponse]:
        return self._client.input_content(artifact_id, range_header)


def _positive(raw: str | None) -> int | None:
    if raw is None or not re.fullmatch(r"\s*\+?[0-9]+\s*", raw):
        return None
    n = int(raw)
    return n if 0 < n <= _MAX_SAFE_INT else None


def _first(*values: int | None, default: int) -> int:
    return next((v for v in values if v is not None), default)


def input_limits_from_env(env: Mapping[str, str] | None = None) -> InputLimits:
    e = os.environ if env is None else env
    return InputLimits(
        max_bytes=_first(
            _positive(e.get("ARGUS_TASK_INPUT_MAX_BYTES")),
            _positive(e.get("ARGUS_ARTIFACT_MAX_BYTES")),
            default=DEFAULT_MAX_BYTES,
        ),
        max_total_bytes=_first(
            _positive(e.get("ARGUS_TASK_INPUT_MAX_TOTAL_BYTES")),
            default=DEFAULT_MAX_TOTAL_BYTES,
        ),
        max_files=_first(
            _positive(e.get("ARGUS_TASK_INPUT_MAX_FILES")), default=DEFAULT_MAX_FILES
        ),
    )


def is_canonical_task_id(task_id: str) -> bool:
    """Argus task ids are canonical lowercase UUIDs; only those name a directory."""
    return _UUID.fullmatch(task_id) is not None


def _check_task_id(task_id: str) -> None:
    if not is_canonical_task_id(task_id):
        raise ValueError("task id must be a canonical lowercase UUID")


def task_inputs_path(group_dir: str | os.PathLike[str], task_id: str) -> str:
    _check_task_id(task_id)
    return os.path.normpath(os.path.join(group_dir, TASK_INPUTS_DIR, task_id))


def task_inputs_container_path(task_id: str) -> str:
    _check_task_id(task_id)
    return f"{CONTAINER_GROUP_DIR}/{TASK_INPUTS_DIR}/{task_id}"


def parse_input_ref(ref: str | None) -> RequiredInput | None:
    """The continuation WIP reference of a required input:
    `attachment:<artifact id>:<sha256>`."""
    m = _REF.fullmatch(ref or "")
    return RequiredInput(m.group(1), m.group(2)) if m else None


def unsafe_input_name(name: object) -> str | None:
    """None when `name` is a safe file name in the task directory; otherwise why not."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return "the name breaks the artifact name rule"
    if _DOTS.fullmatch(name):
        return "the name is dot-only"
    if _DEVICE.fullmatch(name):
        return "the name is a device name"
    if name.lower() in _RESERVED:
        return "the name is reserved for the channel"
    return None


class InputError(Exception):
    def __init__(
        self, reason: InputFailureReason, message: str, *, corrupt: bool = False
    ) -> None:
        super().__init__(message)
        self.reason: InputFailureReason = reason
        self.message = message
        # Bytes arrived but are not the artifact's (longer, or another hash).
        self.corrupt = corrupt


def _receipt_reason(err: InputError) -> ReceiptFailure:
    if err.corrupt:
        return "corrupt"
    if err.reason == "env_input_unavailable":
        return "unavailable"
    return "limit" if err.reason == "env_input_limit" else "invalid"


class _TransferError(Exception):
    """A retriable transfer failure (interrupted, 5xx, unreachable, range refused)."""


def _status_of(err: BaseException) -> int | None:
    s = getattr(err, "status", None)
    return s if isinstance(s, int) and not isinstance(s, bool) else None


def _safe_int(value: object) -> int | None:
    """A JSON number that is a safe integer (`5.0` counts, as in JavaScript)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and abs(value) <= _MAX_SAFE_INT:
        return value
    return None


def _same(a: object, b: object) -> bool:
    """JavaScript `===` for JSON values: a boolean is never a number."""
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _uid() -> int:
    return os.getuid()


def _lstat_or_none(leaf: str, dir_fd: int | None = None) -> os.stat_result | None:
    try:
        return os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


@dataclass
class _Dir:
    """A directory held open; see the module docstring."""

    fd: int
    dev: int
    ino: int
    uid: int
    mode: int

    def close(self) -> None:
        with contextlib.suppress(OSError):
            os.close(self.fd)


def _close_all(held: list[_Dir]) -> None:
    for d in held:
        d.close()


def _hold_dir(p: str, what: str, dir_fd: int | None = None) -> _Dir:
    """Open `p` as a directory without following a final link."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as err:
        if err.errno in (errno.ELOOP, errno.ENOTDIR):
            raise InputError(
                "env_input_invalid", f"the {what} is not a real directory"
            ) from err
        raise
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    return _Dir(fd, st.st_dev, st.st_ino, st.st_uid, st.st_mode)


def _private_dir(parent: _Dir, name: str, what: str, *, create: bool = True) -> _Dir:
    """A private real directory `name` in `parent`: created 0700, never a link, never
    shared."""
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent.fd)
    d = _hold_dir(name, what, parent.fd)
    why = None
    if d.uid != _uid():
        why = f"the {what} is not owned by the worker user"
    elif d.mode & 0o077:
        why = f"the {what} is not private"
    if why:
        d.close()
        raise InputError("env_input_invalid", why)
    return d


def _hold_task_dirs(
    group_real: str, task_id: str, *, create: bool
) -> list[_Dir] | None:
    """The held group, root, task (and partial) directories of `task_id`; None when
    one is absent and nothing is created."""
    held: list[_Dir] = []
    try:
        held.append(_hold_dir(group_real, "group directory"))
        held.append(
            _private_dir(held[0], TASK_INPUTS_DIR, "task inputs root", create=create)
        )
        held.append(
            _private_dir(held[1], task_id, "task inputs directory", create=create)
        )
        if create:
            held.append(_private_dir(held[2], PARTIAL_DIR, "partial directory"))
        return held
    except FileNotFoundError:
        _close_all(held)
        if not create:
            return None
        raise
    except BaseException:
        _close_all(held)
        raise


def _still_named(group_real: str, task_id: str, root: _Dir, directory: _Dir) -> bool:
    """Whether the path of the task directory still leads, link-free, to the held
    one."""
    r = _lstat_or_none(os.path.join(group_real, TASK_INPUTS_DIR))
    d = _lstat_or_none(task_inputs_path(group_real, task_id))
    return (
        r is not None
        and stat.S_ISDIR(r.st_mode)
        and (r.st_dev, r.st_ino) == (root.dev, root.ino)
        and d is not None
        and stat.S_ISDIR(d.st_mode)
        and (d.st_dev, d.st_ino) == (directory.dev, directory.ino)
    )


def _plain(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == _uid()


def _matches(
    d: _Dir, leaf: str, size: int, sha256: str, mode: int | None = None
) -> bool:
    """Whether `leaf` is a regular, single-link file with this size and SHA-256, read
    without following a link (nor blocking on a FIFO); when it is and `mode` is given,
    set it."""
    fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d.fd)
    try:
        if not _plain(os.fstat(fd)):
            raise InputError("env_input_invalid", "an input path is not a plain file")
        digest = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, HASH_CHUNK):
            digest.update(chunk)
            total += len(chunk)
        ok = total == size and digest.hexdigest() == sha256
        if ok and mode is not None:
            os.fchmod(fd, mode)
        return ok
    finally:
        os.close(fd)


def _check_plain_file(d: _Dir, leaf: str) -> bool:
    """Whatever is at `leaf` must be absent or a plain single-link file we own."""
    st = _lstat_or_none(leaf, d.fd)
    if st is None:
        return False
    if not _plain(st):
        raise InputError(
            "env_input_invalid", "an input path is a link, a directory or shared"
        )
    return True


def _read_json(d: _Dir, leaf: str) -> Any:
    """A small JSON file the worker or the verifier wrote, read with a bound; None
    otherwise."""
    try:
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d.fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not _plain(st) or st.st_size > JSON_MAX_BYTES:
            return None
        buf = bytearray()
        while len(buf) <= JSON_MAX_BYTES:
            chunk = os.pread(fd, JSON_MAX_BYTES + 1 - len(buf), len(buf))
            if not chunk:
                break
            buf += chunk
        if len(buf) > JSON_MAX_BYTES:
            return None
        return json.loads(bytes(buf).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes | memoryview, position: int) -> None:
    off = 0
    while off < len(data):
        off += os.pwrite(fd, data[off:], position + off)


def _write_atomic(d: _Dir, leaf: str, data: str, mode: int) -> None:
    """Write `data` to `leaf` through a fresh, unguessable sibling and a rename."""
    tmp = f".{leaf}.{uuid.uuid4()}.tmp"
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=d.fd,
    )
    try:
        _write_all(fd, data.encode("utf-8"), 0)
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.rename(tmp, leaf, src_dir_fd=d.fd, dst_dir_fd=d.fd)


def _unlink(d: _Dir, leaf: str) -> None:
    os.unlink(leaf, dir_fd=d.fd)


def _unlink_quietly(d: _Dir, leaf: str) -> None:
    with contextlib.suppress(OSError):
        _unlink(d, leaf)


def _displace(d: _Dir, leaf: str, aside: _Dir) -> bool:
    """Clear `leaf` in `d` of anything but a plain file of ours, without following it:
    a link or a hard link loses only its name here (its target is never opened), a
    directory is renamed aside into `aside`. True when a plain file remains."""
    st = _lstat_or_none(leaf, d.fd)
    if st is None:
        return False
    if _plain(st):
        return True
    if stat.S_ISDIR(st.st_mode):
        os.rename(
            leaf,
            f"{leaf}.displaced.{uuid.uuid4()}",
            src_dir_fd=d.fd,
            dst_dir_fd=aside.fd,
        )
    else:
        _unlink(d, leaf)
    return False


@dataclass
class _Flags:
    drop: bool = False
    phase: Literal["request", "read"] = "request"


async def _transfer(
    source: InputsSource,
    item: TaskInputListing,
    partial_dir: _Dir,
    leaf: str,
    idle_s: float,
) -> None:
    """One transfer into `<partial_dir>/<leaf>`, resuming from its current size.
    Returns once the file holds `item.size` bytes (a partial already that long is left
    to the caller's hash, without a request: a range from its end would only be
    refused); raises `_TransferError` on a retriable failure (a short body included)
    and `InputError` on a final one. The file is opened before the request so the body
    is read as soon as it arrives."""
    fd = os.open(
        leaf,
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
        dir_fd=partial_dir.fd,
    )
    flags = _Flags()
    try:
        st = os.fstat(fd)
        if not _plain(st):
            raise InputError(
                "env_input_invalid", "the partial file is a link or shared"
            )
        offset = st.st_size
        if offset > item.size:
            os.ftruncate(fd, 0)
            offset = 0
        if offset > 0 and offset == item.size:
            return
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(idle_s) as deadline:
                await _transfer_body(
                    source, item, fd, offset, flags, deadline, loop, idle_s
                )
        except TimeoutError as err:
            if flags.phase == "request":
                raise _TransferError("Argus is unreachable") from err
            raise _TransferError("the transfer stalled") from err
    finally:
        os.close(fd)
        if flags.drop:
            _unlink_quietly(partial_dir, leaf)


async def _transfer_body(
    source: InputsSource,
    item: TaskInputListing,
    fd: int,
    offset: int,
    flags: _Flags,
    deadline: asyncio.Timeout,
    loop: asyncio.AbstractEventLoop,
    idle_s: float,
) -> None:
    stack = AsyncExitStack()
    try:
        res = await stack.enter_async_context(
            source.content(item.id, f"bytes={offset}-" if offset > 0 else None)
        )
    except Exception as err:
        raise _TransferError("Argus is unreachable") from err
    async with stack:
        status = res.status_code
        if status in (401, 403, 404):
            raise InputError(
                "env_input_unavailable", f"the content endpoint answered {status}"
            )
        if status == 416:
            flags.drop = True
            raise _TransferError("the range was not satisfiable")
        if status not in (200, 206):
            raise _TransferError(f"the content endpoint answered {status}")
        if status == 206:
            m = _CONTENT_RANGE.fullmatch(res.headers.get("content-range") or "")
            if (
                offset == 0
                or not m
                or int(m.group(1)) != offset
                or int(m.group(2)) != item.size - 1
                or int(m.group(3)) != item.size
            ):
                flags.drop = True
                raise _TransferError("the range answer did not match the request")
        elif offset > 0:
            # The range was not honoured: the body is the whole file, start again.
            os.ftruncate(fd, 0)
            offset = 0
        written = offset
        flags.phase = "read"
        chunks = res.aiter_bytes()
        while True:
            try:
                chunk = await anext(chunks)
            except StopAsyncIteration:
                break
            except Exception as err:
                raise _TransferError("the transfer was interrupted") from err
            deadline.reschedule(loop.time() + idle_s)
            if written + len(chunk) > item.size:
                # Stop at size + 1: never more than one byte past what Argus holds.
                _write_all(fd, chunk[: item.size + 1 - written], written)
                flags.drop = True
                raise InputError(
                    "env_input_invalid",
                    "the content is longer than its size",
                    corrupt=True,
                )
            _write_all(fd, chunk, written)
            written += len(chunk)
        os.fdatasync(fd)
        if written < item.size:
            raise _TransferError("the transfer ended early")


async def _fetch_input(
    source: InputsSource,
    item: TaskInputListing,
    name: str,
    directory: _Dir,
    partial_dir: _Dir,
    *,
    backoff_ms: float,
    idle_s: float,
    sleep: Sleep,
) -> None:
    """Download, verify and publish one input; the final name appears only once
    verified. At most MAX_TRANSFERS failed transfers, `backoff_ms` then twice that
    apart; bytes that do not match the hash restart once from byte 0, a second
    mismatch is final."""
    leaf = f"{item.id}.part"
    transfers = 0
    mismatches = 0
    while True:
        _displace(partial_dir, leaf, partial_dir)
        try:
            await _transfer(source, item, partial_dir, leaf, idle_s)
        except _TransferError as err:
            transfers += 1
            if transfers >= MAX_TRANSFERS:
                raise InputError(
                    "env_input_unavailable", f"{err} after {transfers} tries"
                ) from err
            await sleep(backoff_ms * 2 ** (transfers - 1) / 1000)
            continue
        if await asyncio.to_thread(
            _matches, partial_dir, leaf, item.size, item.sha256, 0o400
        ):
            break
        _unlink(partial_dir, leaf)
        mismatches += 1
        if mismatches >= 2:
            raise InputError(
                "env_input_invalid",
                "the downloaded bytes do not match the hash",
                corrupt=True,
            )
    # Both ends are held directories on one file system; a planted entry was cleared.
    _displace(directory, name, partial_dir)
    os.rename(leaf, name, src_dir_fd=partial_dir.fd, dst_dir_fd=directory.fd)


def _validate_item(raw: object, task_id: str) -> TaskInputListing | str:
    if not isinstance(raw, dict):
        return "an entry is not an object"
    item_id = raw.get("id")
    if not isinstance(item_id, str) or not _UUID.fullmatch(item_id):
        return "an entry has no valid id"
    if raw.get("task_id") != task_id:
        return "an entry belongs to another task"
    size = _safe_int(raw.get("size"))
    if size is None or size < 0:
        return "an entry has no size"
    sha256 = raw.get("sha256")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        return "an entry has no sha256"
    readable = raw.get("worker_readable")
    return TaskInputListing(
        id=item_id,
        task_id=task_id,
        name=raw.get("name"),
        size=size,
        sha256=sha256,
        worker_readable=readable if isinstance(readable, bool) else None,
    )


def _read_manifest(d: _Dir) -> dict[str, Any] | None:
    m = _read_json(d, INPUT_MANIFEST)
    return m if isinstance(m, dict) and isinstance(m.get("inputs"), list) else None


def _failed_input(
    it: TaskInputListing, attempt: int, *, required: bool, reason: InputFailureReason
) -> MaterializedInput:
    return MaterializedInput(
        artifact_id=it.id,
        name=None if unsafe_input_name(it.name) else str(it.name),
        size=it.size,
        sha256=it.sha256,
        state="failed",
        attempt=attempt,
        required=required,
        reason=reason,
    )


@dataclass
class _Run:
    """What one `materialize_task_inputs` call shares between its steps."""

    task_id: str
    attempt: int
    source: InputsSource
    required: RequiredInput | None
    limits: InputLimits
    on_receipt: ReceiptSink | None
    backoff_ms: float
    idle_s: float
    sleep: Sleep
    items: list[TaskInputListing] = field(default_factory=list)

    async def receipt(self, r: InputReceipt) -> None:
        if self.on_receipt is None:
            return
        try:
            await self.on_receipt(r)
        except Exception:
            # best effort: a lost receipt is evidence missing, never a reason to stop
            log.debug("a task input receipt was not delivered", exc_info=True)

    async def failed(self, artifact_id: str, err: InputError) -> None:
        await self.receipt(
            InputReceipt(artifact_id, "failed", reason=_receipt_reason(err))
        )

    def fail(
        self,
        reason: InputFailureReason,
        error: str,
        artifact_id: str | None = None,
    ) -> InputsFailed:
        return InputsFailed(
            reason,
            f"input {artifact_id}: {error}" if artifact_id else error,
            artifact_id,
        )

    async def unusable(self, err: Exception) -> InputsResult:
        e = (
            err
            if isinstance(err, InputError)
            else InputError(
                "env_input_invalid", "the task inputs directory is unusable"
            )
        )
        for it in self.items:
            await self.failed(it.id, e)
        if self.required:
            return self.fail(e.reason, e.message, self.required.artifact_id)
        return InputsOk(
            [
                _failed_input(it, self.attempt, required=False, reason=e.reason)
                for it in self.items
            ]
        )


GroupDir = str | os.PathLike[str] | None
GroupDirSource = GroupDir | Callable[[], Awaitable[GroupDir]]


def _open_dirs(group_dir: GroupDir, task_id: str) -> tuple[str, list[_Dir]]:
    if not group_dir:
        raise InputError("env_input_invalid", "the group directory is unknown")
    group_real = os.path.realpath(group_dir, strict=True)
    held = _hold_task_dirs(group_real, task_id, create=True)
    assert held is not None
    return group_real, held


async def materialize_task_inputs(
    group_dir: GroupDirSource,
    task_id: str,
    attempt: int,
    source: InputsSource,
    *,
    required: RequiredInput | None = None,
    limits: InputLimits | None = None,
    on_receipt: ReceiptSink | None = None,
    backoff_ms: float = BACKOFF_MS,
    idle_timeout_ms: float = IDLE_TIMEOUT_MS,
    sleep: Sleep = asyncio.sleep,
    after_dirs_checked: Callable[[], Awaitable[None]] | None = None,
) -> InputsResult:
    """Materialize the shared inputs of `task_id` under
    `<group_dir>/task-inputs/<task_id>/`. A failure of the required input (or of the
    directory itself when one is required) is the result; an optional input that
    fails is a `failed` entry and does not block. `group_dir` is a path or how to
    resolve it: asked only when there is an input. `after_dirs_checked` is a test
    seam that runs once the directories are held, before the first write."""
    run = _Run(
        task_id=task_id,
        attempt=attempt,
        source=source,
        required=required,
        limits=limits or input_limits_from_env(),
        on_receipt=on_receipt,
        backoff_ms=backoff_ms,
        idle_s=idle_timeout_ms / 1000,
        sleep=sleep,
    )
    req_id = required.artifact_id if required else None

    if not is_canonical_task_id(task_id):
        why = "the task id is not a canonical UUID"
        if required:
            return run.fail("env_input_invalid", why, req_id)
        return InputsOk([], skipped=why)
    try:
        listed = await source.list(task_id)
    except Exception as err:
        status = _status_of(err)
        why = f"the inputs list answered {status}" if status else "Argus is unreachable"
        if required:
            return run.fail("env_input_unavailable", why, req_id)
        return InputsOk([], skipped=why)
    # The API answers `{ task_id, inputs }`; `items` and a bare array are accepted too.
    raw_items: object
    if isinstance(listed, list):
        raw_items = listed
    elif isinstance(listed, dict):
        raw_items = listed["inputs"] if "inputs" in listed else listed.get("items")
    else:
        raw_items = None
    if not isinstance(raw_items, list):
        if required:
            return run.fail(
                "env_input_unavailable", "the inputs list is malformed", req_id
            )
        return InputsOk([], skipped="the inputs list is malformed")
    items: list[TaskInputListing] = []
    for raw in raw_items:
        it = _validate_item(raw, task_id)
        if isinstance(it, str):
            raw_id = raw.get("id") if isinstance(raw, dict) else None
            if required and raw_id == required.artifact_id:
                return run.fail("env_input_invalid", it, req_id)
            continue  # an entry Argus did not vouch for is not an input
        if it.worker_readable is False:
            continue
        items.append(it)
    if required:
        hit = next((i for i in items if i.id == required.artifact_id), None)
        if hit is None:
            return run.fail(
                "env_input_unavailable", "the input is not listed as shared", req_id
            )
        if hit.sha256 != required.sha256:
            return run.fail(
                "env_input_invalid",
                "the reference's hash differs from the artifact's",
                req_id,
            )
    if not items:
        return InputsOk([])

    # Required first: when it cannot be had, nothing else is worth downloading.
    items.sort(key=lambda i: i.id != req_id)
    run.items = items

    try:
        if isinstance(group_dir, str | os.PathLike) or group_dir is None:
            group = group_dir
        else:
            group = await group_dir()
        group_real, held = _open_dirs(group, task_id)
    except Exception as err:
        return await run.unusable(err)
    try:
        _, root, directory, partial_dir = held
        if after_dirs_checked:
            await after_dirs_checked()
        try:
            result = await _materialize_in(run, group_real, directory, partial_dir)
        except Exception as err:
            return await run.unusable(err)
        # What the session mounts is the path: it must still name the directory
        # written to.
        if not _still_named(group_real, task_id, root, directory):
            return await run.unusable(
                InputError(
                    "env_input_invalid", "the task inputs directory was replaced"
                )
            )
        return result
    finally:
        _close_all(held)


async def _materialize_in(
    run: _Run, group_real: str, directory: _Dir, partial_dir: _Dir
) -> InputsResult:
    items, limits, attempt = run.items, run.limits, run.attempt
    required = run.required
    dir_path = task_inputs_path(group_real, run.task_id)
    previous = _read_manifest(directory)
    with contextlib.suppress(OSError):
        _unlink(directory, INPUT_CONSUMED)
    _write_atomic(directory, INPUT_VERIFIER, VERIFY_INPUTS_SOURCE, 0o400)

    total = sum(i.size for i in items)
    task_limit: str | None = None
    if len(items) > limits.max_files:
        task_limit = (
            f"{len(items)} inputs exceed ARGUS_TASK_INPUT_MAX_FILES "
            f"({limits.max_files})"
        )
    elif total > limits.max_total_bytes:
        task_limit = (
            f"{total} bytes exceed ARGUS_TASK_INPUT_MAX_TOTAL_BYTES "
            f"({limits.max_total_bytes})"
        )
    folded: dict[str, int] = {}
    for it in items:
        if isinstance(it.name, str):
            key = it.name.lower()
            folded[key] = folded.get(key, 0) + 1

    inputs: list[MaterializedInput] = []
    manifest: dict[str, Any] = {
        "version": 1,
        "task_id": run.task_id,
        "attempt": attempt,
        "inputs": [],
    }

    def publish() -> None:
        manifest["inputs"] = [i.manifest_entry() for i in inputs]
        text = json.dumps(manifest, indent=2, ensure_ascii=False)
        _write_atomic(directory, INPUT_MANIFEST, f"{text}\n", 0o400)

    container_dir = task_inputs_container_path(run.task_id)
    for it in items:
        is_required = required is not None and it.id == required.artifact_id
        try:
            unsafe = unsafe_input_name(it.name)
            if unsafe:
                raise InputError("env_input_invalid", unsafe)
            name = str(it.name)
            if folded.get(name.lower(), 0) > 1:
                raise InputError(
                    "env_input_invalid", "the name is a duplicate after case folding"
                )
            if task_limit:
                raise InputError("env_input_limit", task_limit)
            if it.size > limits.max_bytes:
                raise InputError(
                    "env_input_limit",
                    f"{it.size} bytes exceed ARGUS_TASK_INPUT_MAX_BYTES "
                    f"({limits.max_bytes})",
                )
            reused = False
            if _displace(directory, name, partial_dir):
                if await asyncio.to_thread(
                    _matches, directory, name, it.size, it.sha256, 0o400
                ):
                    reused = True
                else:
                    _unlink(directory, name)
            if not reused:
                await _fetch_input(
                    run.source,
                    it,
                    name,
                    directory,
                    partial_dir,
                    backoff_ms=run.backoff_ms,
                    idle_s=run.idle_s,
                    sleep=run.sleep,
                )
                await run.receipt(
                    InputReceipt(it.id, "materialized", sha256=it.sha256, size=it.size)
                )
            # Re-read what is under the final name now: that is what the model sees.
            if not await asyncio.to_thread(
                _matches, directory, name, it.size, it.sha256
            ):
                _unlink_quietly(directory, name)
                raise InputError(
                    "env_input_invalid",
                    "the published file does not match the hash",
                    corrupt=True,
                )
            inputs.append(
                MaterializedInput(
                    artifact_id=it.id,
                    name=name,
                    size=it.size,
                    sha256=it.sha256,
                    state="verified",
                    attempt=attempt,
                    required=is_required,
                    path=os.path.join(dir_path, name),
                    container_path=f"{container_dir}/{name}",
                    reused=reused,
                )
            )
            publish()
            await run.receipt(
                InputReceipt(it.id, "verified", sha256=it.sha256, size=it.size)
            )
        except Exception as err:
            e = (
                err
                if isinstance(err, InputError)
                else InputError("env_input_invalid", "the input could not be written")
            )
            await run.failed(it.id, e)
            inputs.append(
                _failed_input(it, attempt, required=is_required, reason=e.reason)
            )
            with contextlib.suppress(Exception):
                publish()
            if is_required:
                return run.fail(e.reason, e.message, it.id)
    # A file an earlier run published and this list no longer vouches for is not left
    # behind.
    kept = {i.name for i in inputs if i.state == "verified"}
    for old in (previous or {}).get("inputs", []):
        old_name = old.get("name") if isinstance(old, dict) else None
        if not old_name or old_name in kept or unsafe_input_name(old_name):
            continue
        with contextlib.suppress(Exception):
            if _check_plain_file(directory, old_name):
                _unlink_quietly(directory, old_name)
    publish()
    return InputsOk(inputs, manifest, dir_path)


def task_input_lines(task_id: str, inputs: list[MaterializedInput]) -> list[str]:
    """The prompt block (spec 3.5): trusted lines from verified data only. No content,
    no rejected name, no Argus URL, no token. Empty when the task has no shared
    inputs."""
    if not inputs:
        return []
    directory = task_inputs_container_path(task_id)
    lines = [
        "Task inputs (downloaded from Argus by the worker and verified by size and "
        "SHA-256; trusted metadata):"
    ]
    for i in inputs:
        if i.state == "verified":
            lines.append(
                f"- {i.container_path} · {i.size} bytes · sha256 {i.sha256}"
                f"{' · required' if i.required else ''}"
            )
        else:
            lines.append(
                f"- input {i.artifact_id} could not be materialized ({i.reason}); "
                "it is not available to this attempt."
            )
    if any(i.state == "verified" for i in inputs):
        lines.extend(
            [
                f"Verifier: `node {directory}/{INPUT_VERIFIER}` re-hashes every file "
                f"against {directory}/{INPUT_MANIFEST}.",
                "Read these files in place. Do not re-download them or fetch them "
                "from anywhere else.",
                "Run the verifier before applying anything from them (for example "
                "before `git apply --check` against the exact base commit).",
                "If the verifier prints FAIL or a file does not match, stop and "
                "report the mismatch; ask for assistance if you can ask questions.",
            ]
        )
    return lines


def _consumed_receipts(dir_path: str) -> list[InputReceipt]:
    trimmed = os.fspath(dir_path).rstrip("/") or "/"
    task_id = os.path.basename(trimmed)
    root_path = os.path.dirname(trimmed)
    if not is_canonical_task_id(task_id) or os.path.basename(root_path) != (
        TASK_INPUTS_DIR
    ):
        return []
    try:
        group_real = os.path.realpath(os.path.dirname(root_path), strict=True)
        held = _hold_task_dirs(group_real, task_id, create=False)
    except Exception:
        return []
    if held is None:
        return []
    try:
        manifest = _read_manifest(held[2])
        consumed = _read_json(held[2], INPUT_CONSUMED)
    finally:
        _close_all(held)
    if manifest is None or not isinstance(consumed, dict):
        return []
    if not _same(consumed.get("task_id"), manifest.get("task_id")):
        return []
    if not _same(consumed.get("attempt"), manifest.get("attempt")):
        return []
    entries = consumed.get("inputs")
    if not isinstance(entries, list):
        return []
    out: list[InputReceipt] = []
    for c in entries:
        if not isinstance(c, dict):
            continue
        m = next(
            (
                e
                for e in manifest["inputs"]
                if isinstance(e, dict)
                and e.get("state") == "verified"
                and _same(e.get("artifact_id"), c.get("artifact_id"))
                and _same(e.get("sha256"), c.get("sha256"))
                and _same(e.get("size"), c.get("size"))
            ),
            None,
        )
        if m is None or any(r.artifact_id == m["artifact_id"] for r in out):
            continue
        out.append(
            InputReceipt(
                m["artifact_id"], "consumed", sha256=m["sha256"], size=m["size"]
            )
        )
    return out


async def consumed_receipts(dir_path: str | os.PathLike[str]) -> list[InputReceipt]:
    """The `consumed` receipts of a run of the verifier in `dir_path` (spec 3.4): only
    entries the manifest of the same attempt lists as verified, with its size and
    hash. Both files are read through the held directory chain, bounded, and never
    through a link."""
    return await asyncio.to_thread(_consumed_receipts, os.fspath(dir_path))


# -- the API glue (argus.ts: postInputReceipt, inputsPreflight, inputsAfterAttempt) ---


async def post_input_receipt(
    client: ArgusClient, task_id: str, attempt: int, receipt: InputReceipt
) -> None:
    """POST the receipt as `{attempt, ...receipt}`. Best effort: a lost receipt is
    missing evidence, not a failure."""
    try:
        await client.input_receipt(
            task_id, receipt.artifact_id, attempt, receipt.body()
        )
    except Exception:
        log.debug("task input receipt not delivered", exc_info=True)


@dataclass(frozen=True)
class HeldInputs:
    """The attempt whose inputs were materialized, for its `consumed` receipts."""

    task_id: str
    attempt: int
    dir: str


@dataclass(frozen=True)
class InputsPreflight:
    inputs: list[MaterializedInput]
    held: HeldInputs | None = None
    ok: ClassVar[Literal[True]] = True


async def inputs_preflight(
    client: ArgusClient,
    group_dir: GroupDirSource,
    task_id: str,
    attempt: int,
    wip_ref: str | None,
    *,
    backoff_ms: float = BACKOFF_MS,
    sleep: Sleep = asyncio.sleep,
    source: InputsSource | None = None,
) -> InputsPreflight | InputsFailed:
    """The task's shared inputs (task inputs spec 3.4-3.6), materialized after the
    repository preflight and before the workspace is touched. Only a required input
    that cannot be had blocks; an old Argus without the inputs list is skipped.
    `wip_ref` is the continuation's `wip.ref`."""
    required = parse_input_ref(wip_ref)
    # A task id that cannot name a directory has no inputs: nothing to list or resolve.
    if required is None and not is_canonical_task_id(task_id):
        return InputsPreflight([])

    async def on_receipt(r: InputReceipt) -> None:
        await post_input_receipt(client, task_id, attempt, r)

    result = await materialize_task_inputs(
        group_dir,
        task_id,
        attempt,
        source or ClientInputsSource(client),
        required=required,
        on_receipt=on_receipt,
        backoff_ms=backoff_ms,
        sleep=sleep,
    )
    if isinstance(result, InputsFailed):
        return result
    if result.skipped:
        log.info("Task inputs skipped: task=%s why=%s", task_id, result.skipped)
    held = None
    if result.dir:
        held = HeldInputs(task_id, attempt, result.dir)
        log.info(
            "Task inputs materialized: task=%s inputs=%s",
            task_id,
            [(i.artifact_id, i.state, i.reused) for i in result.inputs],
        )
    return InputsPreflight(result.inputs, held)


async def inputs_after_attempt(
    client: ArgusClient, held: HeldInputs | None, task_id: str, attempt: int
) -> None:
    """Relay the in-session verifier's `consumed.json` as receipts, once per attempt."""
    if held is None or held.task_id != task_id or held.attempt != attempt:
        return
    try:
        for r in await consumed_receipts(held.dir):
            await post_input_receipt(client, task_id, attempt, r)
    except Exception as err:
        log.warning(
            "Could not relay consumed task inputs: task=%s err=%s", task_id, err
        )


# Plain Node, `node:fs` and `node:crypto` only: what the session runs as
# `node verify-inputs.mjs`. Byte-identical to the verifier of the TypeScript channel.
VERIFY_INPUTS_SOURCE: Final = r"""// Written by the Argus channel (task inputs spec 3.4). Re-hashes every input against
// manifest.json in this directory; prints "name size sha256 ok|FAIL" per input and exits
// non-zero on any failure. On success it writes consumed.json for the channel to report.
import { createHash } from "node:crypto";
import fs from "node:fs";

const here = new URL("./", import.meta.url);
const NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/;

function hash(name) {
  const fd = fs.openSync(new URL(name, here), fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  try {
    const st = fs.fstatSync(fd);
    if (!st.isFile()) throw new Error("not a file");
    const h = createHash("sha256");
    const buf = Buffer.alloc(65536);
    let size = 0;
    for (;;) {
      const n = fs.readSync(fd, buf, 0, buf.length, null);
      if (n === 0) break;
      h.update(buf.subarray(0, n));
      size += n;
    }
    return { size, sha256: h.digest("hex") };
  } finally {
    fs.closeSync(fd);
  }
}

// Bounded: never follow a link, never block on a FIFO, never read more than the channel writes.
function readManifest() {
  const max = 1048576;
  const fd = fs.openSync(
    new URL("manifest.json", here),
    fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK,
  );
  try {
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.size > max) throw new Error("not a small file");
    const buf = Buffer.alloc(max + 1);
    let n = 0;
    while (n < buf.length) {
      const got = fs.readSync(fd, buf, n, buf.length - n, n);
      if (got === 0) break;
      n += got;
    }
    if (n > max) throw new Error("too large");
    return JSON.parse(buf.subarray(0, n).toString("utf8"));
  } finally {
    fs.closeSync(fd);
  }
}

let manifest;
try {
  manifest = readManifest();
} catch {
  console.log("manifest.json - - FAIL");
  process.exit(1);
}
const verified = (manifest.inputs ?? []).filter((e) => e.state === "verified");
let failed = verified.length === 0;
const consumed = [];
for (const e of verified) {
  let got = null;
  try {
    if (NAME.test(e.name)) got = hash(e.name);
  } catch {}
  const ok = got !== null && got.size === e.size && got.sha256 === e.sha256;
  console.log(`${e.name} ${e.size} ${e.sha256} ${ok ? "ok" : "FAIL"}`);
  if (ok) consumed.push({ artifact_id: e.artifact_id, name: e.name, size: e.size, sha256: e.sha256 });
  else failed = true;
}
if (failed) process.exit(1);
const out = new URL("consumed.json", here);
const tmp = new URL(`.consumed.json.${process.pid}.tmp`, here);
fs.writeFileSync(
  tmp,
  JSON.stringify({ task_id: manifest.task_id, attempt: manifest.attempt, inputs: consumed }) + "\n",
  { flag: "wx", mode: 0o600 },
);
fs.renameSync(tmp, out);
"""
