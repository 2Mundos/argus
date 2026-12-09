"""Host side of `argus-task attach` (task helpers spec 3.10).

The worker holds no Argus credential. `argus-task attach` (in the session container)
copies the file into a spool directory in the agent group's directory, appends a request
line to a file there, and waits for a receipt. This relay reads those requests for the
claimed task and attempt, hands the spooled bytes to `store` (the channel's upload with
the host's token), and appends a durable receipt. The host never opens a path the worker
names, only `<spool>/<nonce>`, and never trusts the worker's size or hash: it hashes what
it read.

Every file here is untrusted input in a directory the container can write: plain files
only, no links, and the receipt is rebuilt field by field from host-held values.
"""

import asyncio
import errno
import hashlib
import json
import os
import re
import shutil
import stat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._common import Clock, PollingRelay, assert_real_dir, log, safe_int

# Bridge files in the group directory; keep in step with argus-task.mjs.
ATTACH_REQUESTS_FILE = "argus-task-attach.jsonl"
ATTACH_RECEIPTS_FILE = "argus-task-attach-receipts.jsonl"
ATTACH_STATUS_FILE = "argus-task-attach-status.json"
ATTACH_SPOOL_DIR = "argus-task-attach-spool"
ATTACH_PROTOCOL = 1
ATTACH_CAPABILITY = "artifact-attach"
# Below the API's artifact_max_bytes (100 MiB): the host holds the bytes to upload.
ATTACH_MAX_BYTES = 25 * 1024 * 1024
# The roles the API accepts (ArtifactRole in artifacts/service.py).
ATTACH_ROLES = ("report", "delegate_report", "policy_snapshot", "qa_receipt", "other")
MAX_REQUESTS = 50  # per attempt
READ_MAX = 256 * 1024  # of the request file per poll
LINE_MAX = 4096
HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class AttachRequest:
    request_id: str
    nonce: str
    name: str
    role: str | None
    bytes: int
    sha256: str


@dataclass(frozen=True)
class Refusal:
    code: str
    message: str
    retryable: bool = False


@dataclass(frozen=True)
class Parsed:
    """A request that can be served (`request`), or the ids and the reason it cannot."""

    request: AttachRequest | None = None
    ids: dict[str, str] | None = None
    refusal: Refusal | None = None


# What the channel recorded for a request: {"ok": True, artifact_id, name, role, bytes,
# sha256, duplicate, renamed} or {"ok": False, code, message, retryable}.
AttachStored = dict[str, Any]
Store = Callable[[dict[str, Any]], Awaitable[AttachStored]]


def parse_attach_request(
    raw: str, task_id: str, attempt: int, max_bytes: int = ATTACH_MAX_BYTES
) -> Parsed | None:
    """The request a line carries, or the reason it cannot be served. `ids` is whatever
    of `request_id` / `nonce` is well formed, so a refusal can still be correlated."""
    try:
        rec = json.loads(raw)
    except ValueError:
        return None  # torn or foreign
    if not isinstance(rec, dict) or rec.get("type") != "attach":
        return None
    ids: dict[str, str] = {}
    request_id, nonce = rec.get("request_id"), rec.get("nonce")
    if isinstance(request_id, str) and HEX32.match(request_id):
        ids["request_id"] = request_id
    if isinstance(nonce, str) and HEX32.match(nonce):
        ids["nonce"] = nonce
    if "request_id" not in ids or "nonce" not in ids:
        return None  # nothing to correlate a receipt with

    def bad(code: str, message: str) -> Parsed:
        return Parsed(ids=ids, refusal=Refusal(code, message))

    if safe_int(rec.get("v")) != ATTACH_PROTOCOL:
        return bad("unsupported_protocol", "unknown attach protocol")
    if rec.get("task_id") != task_id:
        return bad("wrong_task", "the request names a task this channel is not running")
    if safe_int(rec.get("attempt")) != attempt:
        return bad(
            "stale_attempt", "the request is for an attempt that is not the active one"
        )
    name = rec.get("name")
    if not isinstance(name, str) or not name or len(name) > 255:
        return bad("invalid_request", "name must be a string of 1 to 255 characters")
    role = rec.get("role")
    if role is not None and (not isinstance(role, str) or role not in ATTACH_ROLES):
        return bad("invalid_request", f"role must be one of {', '.join(ATTACH_ROLES)}")
    size = safe_int(rec.get("bytes"))
    if size is None or size < 1:
        return bad(
            "invalid_request",
            "bytes must be a positive integer (an empty file is not attached)",
        )
    if size > max_bytes:
        return bad("too_large", f"the file is larger than the {max_bytes} byte limit")
    digest = rec.get("sha256")
    if not isinstance(digest, str) or not HEX64.match(digest):
        return bad("invalid_request", "sha256 must be 64 lowercase hex characters")
    return Parsed(
        request=AttachRequest(ids["request_id"], ids["nonce"], name, role, size, digest)
    )


def reset_attach_spool(directory: Path | str) -> Path:
    """Create the spool directory empty (anything the last attempt left is removed)."""
    directory = Path(directory)
    assert_real_dir(directory)
    spool = directory / ATTACH_SPOOL_DIR
    if spool.is_symlink() or spool.is_file():
        spool.unlink()  # removes a link itself, never its target
    else:
        shutil.rmtree(spool, ignore_errors=True)
    spool.mkdir(mode=0o777)
    spool.chmod(0o777)  # the container user writes here
    return spool


def _read_spooled(spool: Path, req: AttachRequest) -> bytes | Refusal:
    """The spooled bytes for `nonce`, or why they cannot be used. Plain file only."""
    unsafe = Refusal("unsafe_spool", "the spooled copy is not a plain file")
    try:
        fd = os.open(spool / req.nonce, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as err:
        if err.errno == errno.ENOENT:
            return Refusal("spool_missing", "the spooled copy of the file is missing")
        return unsafe
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return unsafe
        if st.st_size != req.bytes:
            return Refusal(
                "integrity_mismatch", "the spooled size differs from the request"
            )
        data = os.pread(fd, st.st_size, 0)
        if len(data) != st.st_size:
            return Refusal("integrity_mismatch", "the spooled copy was cut short")
        if hashlib.sha256(data).hexdigest() != req.sha256:
            return Refusal(
                "integrity_mismatch", "the spooled bytes do not match sha256"
            )
        return data
    finally:
        os.close(fd)


def _iso(ms: float) -> str:
    at = datetime.fromtimestamp(ms / 1000, UTC)
    return at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z"


class AttachRelay(PollingRelay):
    """Serves attach requests for the claimed task and attempt. `store` records the
    artifact (and maps the API's errors to a refusal); `active` says whether the claim
    is still the one in flight, so a late request never reaches the next one."""

    name = "attach"

    def __init__(
        self,
        directory: Path | str,
        task_id: str,
        attempt: int,
        active: Callable[[], bool],
        store: Store,
        max_bytes: int = ATTACH_MAX_BYTES,
        now: Clock | None = None,
    ) -> None:
        super().__init__(task_id, now)
        self.dir = Path(directory)
        self.attempt = attempt
        self._active = active
        self._store = store
        self.max_bytes = max_bytes
        self.requests_file = self.dir / ATTACH_REQUESTS_FILE
        self.receipts_file = self.dir / ATTACH_RECEIPTS_FILE
        self.status_file = self.dir / ATTACH_STATUS_FILE
        self.spool = self.dir / ATTACH_SPOOL_DIR
        self._offset = 0
        self._served = 0

    # -- receipts ------------------------------------------------------------------

    def _write_receipt(
        self, ids: dict[str, str], stored: AttachStored | None, refusal: Refusal | None
    ) -> None:
        rec: dict[str, Any] = {
            "v": ATTACH_PROTOCOL,
            "type": "receipt",
            "request_id": ids.get("request_id"),
            "nonce": ids.get("nonce"),
            "task_id": self.task_id,
            "attempt": self.attempt,
            "at": _iso(self.now()),
        }
        if stored is not None:
            rec.update(
                ok=True,
                artifact_id=stored["artifact_id"],
                name=stored["name"],
                role=stored["role"],
                bytes=stored["bytes"],
                sha256=stored["sha256"],
                duplicate=stored["duplicate"],
                renamed=stored["renamed"],
            )
        elif refusal is not None:
            rec.update(
                ok=False,
                error={
                    "code": refusal.code,
                    "message": refusal.message[:300],
                    "retryable": refusal.retryable,
                },
            )
        assert_real_dir(self.dir)
        fd = os.open(
            self.receipts_file,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
            0o666,
        )
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError("receipts file is not a plain file")
            os.write(fd, f"{json.dumps(rec)}\n".encode())
        finally:
            os.close(fd)

    # -- serving -------------------------------------------------------------------

    async def _serve(self, raw: str) -> None:
        parsed = parse_attach_request(raw, self.task_id, self.attempt, self.max_bytes)
        if parsed is None:
            return
        if parsed.request is None:
            await asyncio.to_thread(
                self._write_receipt, parsed.ids or {}, None, parsed.refusal
            )
            return
        request = parsed.request
        ids = {"request_id": request.request_id, "nonce": request.nonce}

        async def fail(refusal: Refusal) -> None:
            log.warning(
                "Attach request refused (task %s): %s", self.task_id, refusal.code
            )
            await asyncio.to_thread(self._write_receipt, ids, None, refusal)

        if not self._active():
            return await fail(
                Refusal("no_active_attempt", "the attempt is no longer active")
            )
        if self._served >= MAX_REQUESTS:
            return await fail(
                Refusal(
                    "too_many", f"at most {MAX_REQUESTS} attach requests per attempt"
                )
            )
        self._served += 1
        spooled = await asyncio.to_thread(_read_spooled, self.spool, request)
        (self.spool / request.nonce).unlink(missing_ok=True)
        if isinstance(spooled, Refusal):
            return await fail(spooled)
        try:
            stored = await self._store(
                {
                    "request_id": request.request_id,
                    "nonce": request.nonce,
                    "name": request.name,
                    "role": request.role,
                    "bytes": request.bytes,
                    "sha256": request.sha256,
                    "data": spooled,
                }
            )
        except Exception as err:
            log.warning(
                "Attach upload failed (task %s): %s", self.task_id, str(err)[:200]
            )
            stored = {
                "ok": False,
                "code": "upload_failed",
                "message": "the upload failed; retry",
                "retryable": True,
            }
        if not stored.get("ok"):
            retryable = bool(stored.get("retryable"))
            if retryable:
                self._served -= 1  # a retryable failure does not use up the allowance
            return await fail(
                Refusal(
                    str(stored.get("code") or "upload_failed"),
                    str(stored.get("message") or ""),
                    retryable,
                )
            )
        await asyncio.to_thread(self._write_receipt, ids, stored, None)

    def _stop_unsafe(self) -> list[str]:
        self.stopped = True
        log.warning(
            "Attach request file is not a plain file; relay stopped (%s)", self.task_id
        )
        return []

    def _new_lines(self) -> list[str]:
        """Complete new lines of the request file, from the offset."""
        try:
            fd = os.open(
                self.requests_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            )
        except FileNotFoundError:
            return []
        except OSError:
            return self._stop_unsafe()
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return self._stop_unsafe()
            if st.st_size < self._offset:
                self._offset = 0  # truncated by the worker: read what is there
            want = min(st.st_size - self._offset, READ_MAX)
            if want <= 0:
                return []
            buf = os.pread(fd, want, self._offset)
        finally:
            os.close(fd)
        end = buf.rfind(b"\n")
        if end == -1:
            if len(buf) >= LINE_MAX * 4:
                self._offset += len(buf)  # a runaway line: skip it
            return []
        self._offset += end + 1
        text = buf[:end].decode("utf-8", errors="replace")
        return [ln for ln in text.split("\n") if ln.strip() and len(ln) <= LINE_MAX]

    async def _step(self) -> int:
        lines = await asyncio.to_thread(self._new_lines)
        for line in lines:
            if self.stopped:
                break
            await self._serve(line)
        return len(lines)

    async def _cycle(self) -> None:
        await self._step()

    # -- lifecycle -----------------------------------------------------------------

    def open(self) -> None:
        """Tell the worker that attaching is on offer for this attempt (atomic
        replace)."""
        temp = Path(f"{self.status_file}.{os.getpid()}.tmp")
        temp.unlink(missing_ok=True)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        try:
            os.write(
                fd,
                (
                    json.dumps(
                        {
                            "v": ATTACH_PROTOCOL,
                            "capability": ATTACH_CAPABILITY,
                            "task_id": self.task_id,
                            "attempt": self.attempt,
                            "max_bytes": self.max_bytes,
                            "roles": list(ATTACH_ROLES),
                        }
                    )
                    + "\n"
                ).encode(),
            )
        finally:
            os.close(fd)
        os.replace(temp, self.status_file)

    @property
    def pending(self) -> int:
        return 0

    async def drain(self, timeout_s: float | None = None) -> int:
        """Before the attempt's result is built: serve what the worker already wrote."""
        for _ in range(5):
            if not await self._guarded_step():
                break
        return 0

    async def _guarded_step(self) -> int:
        if self.stopped or self._busy:
            return 0
        self._busy = True
        try:
            return await self._step()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.warning("Attach relay failed (will retry): %s", str(err)[:200])
            return 0
        finally:
            self._busy = False

    async def stop(self) -> None:
        """Stop serving and withdraw the offer, so a late `attach` fails as
        unsupported."""
        await super().stop()
        self.status_file.unlink(missing_ok=True)


__all__ = [
    "ATTACH_CAPABILITY",
    "ATTACH_MAX_BYTES",
    "ATTACH_PROTOCOL",
    "ATTACH_RECEIPTS_FILE",
    "ATTACH_REQUESTS_FILE",
    "ATTACH_ROLES",
    "ATTACH_SPOOL_DIR",
    "ATTACH_STATUS_FILE",
    "AttachRelay",
    "AttachRequest",
    "Refusal",
    "parse_attach_request",
    "reset_attach_spool",
]
