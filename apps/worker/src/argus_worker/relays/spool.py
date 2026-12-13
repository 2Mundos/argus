"""Host side of the file-bridge helpers: `argus-task attach` and `argus-task knowledge
write` (task helpers spec 3.10 and 3.11).

The worker holds no Argus credential. The helper (in the session container) copies its
payload into a spool directory in the agent group's directory, appends a request line to a
file there, and waits for a receipt. A relay reads those requests for the claimed task and
attempt, hands the spooled bytes to `store` (the host's call with its own credentials), and
appends a durable receipt. The host never opens a path the worker names, only
`<spool>/<nonce>`, and never trusts the worker's size or hash: it hashes what it read.

Every file here is untrusted input in a directory the container can write: plain files
only, no links, and the receipt is rebuilt field by field from host-held values. A bridge
differs only in its file names, its request fields and its receipt fields (`Bridge`);
this module is the rest.
"""

import asyncio
import dataclasses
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

READ_MAX = 256 * 1024  # of the request file per poll
HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Bridge:
    """What one helper's bridge is called and how it is bounded."""

    label: str  # for log lines
    request_type: str  # the `type` of a request record
    capability: str
    requests_file: str
    receipts_file: str
    status_file: str
    spool_dir: str
    protocol: int = 1
    max_requests: int = 50  # per attempt
    line_max: int = 4096
    empty_message: str = "bytes must be a positive integer"


@dataclass(frozen=True)
class SpoolRequest:
    """The fields every bridge request carries."""

    request_id: str
    nonce: str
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

    request: Any | None = None
    ids: dict[str, str] | None = None
    refusal: Refusal | None = None


# What the host recorded for a request: {"ok": True, ...fields the receipt carries} or
# {"ok": False, code, message, retryable}.
Stored = dict[str, Any]
Store = Callable[[dict[str, Any]], Awaitable[Stored]]
# The kind-specific fields of a request: the request, or why it cannot be served.
Build = Callable[[dict[str, Any], SpoolRequest], Any | Refusal]


def parse_request(
    raw: str,
    bridge: Bridge,
    task_id: str,
    attempt: int,
    max_bytes: int,
    build: Build,
) -> Parsed | None:
    """The request a line carries, or the reason it cannot be served. `ids` is whatever
    of `request_id` / `nonce` is well formed, so a refusal can still be correlated."""
    try:
        rec = json.loads(raw)
    except ValueError:
        return None  # torn or foreign
    if not isinstance(rec, dict) or rec.get("type") != bridge.request_type:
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

    if safe_int(rec.get("v")) != bridge.protocol:
        return bad("unsupported_protocol", f"unknown {bridge.request_type} protocol")
    if rec.get("task_id") != task_id:
        return bad("wrong_task", "the request names a task this channel is not running")
    if safe_int(rec.get("attempt")) != attempt:
        return bad(
            "stale_attempt", "the request is for an attempt that is not the active one"
        )
    size = safe_int(rec.get("bytes"))
    if size is None or size < 1:
        return bad("invalid_request", bridge.empty_message)
    if size > max_bytes:
        return bad("too_large", f"the file is larger than the {max_bytes} byte limit")
    digest = rec.get("sha256")
    if not isinstance(digest, str) or not HEX64.match(digest):
        return bad("invalid_request", "sha256 must be 64 lowercase hex characters")
    built = build(rec, SpoolRequest(ids["request_id"], ids["nonce"], size, digest))
    if isinstance(built, Refusal):
        return Parsed(ids=ids, refusal=built)
    return Parsed(request=built)


def reset_spool(directory: Path | str, spool_dir: str) -> Path:
    """Create the spool directory empty (anything the last attempt left is removed)."""
    directory = Path(directory)
    assert_real_dir(directory)
    spool = directory / spool_dir
    if spool.is_symlink() or spool.is_file():
        spool.unlink()  # removes a link itself, never its target
    else:
        shutil.rmtree(spool, ignore_errors=True)
    spool.mkdir(mode=0o777)
    spool.chmod(0o777)  # the container user writes here
    return spool


def _read_spooled(spool: Path, req: SpoolRequest) -> bytes | Refusal:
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


class SpoolRelay(PollingRelay):
    """Serves one bridge's requests for the claimed task and attempt. `store` records
    the result (and maps the API's errors to a refusal); `active` says whether the claim
    is still the one in flight, so a late request never reaches the next one. A subclass
    says how a request is parsed, what the offer carries and what the receipt copies."""

    bridge: Bridge

    def __init__(
        self,
        directory: Path | str,
        task_id: str,
        attempt: int,
        active: Callable[[], bool],
        store: Store,
        max_bytes: int,
        now: Clock | None = None,
    ) -> None:
        super().__init__(task_id, now)
        self.dir = Path(directory)
        self.attempt = attempt
        self._active = active
        self._store = store
        self.max_bytes = max_bytes
        self.requests_file = self.dir / self.bridge.requests_file
        self.receipts_file = self.dir / self.bridge.receipts_file
        self.status_file = self.dir / self.bridge.status_file
        self.spool = self.dir / self.bridge.spool_dir
        self._offset = 0
        self._served = 0

    # -- what a bridge fills in ------------------------------------------------------

    def _build(self, rec: dict[str, Any], base: SpoolRequest) -> Any | Refusal:
        raise NotImplementedError

    def _receipt_fields(self, stored: Stored) -> dict[str, Any]:
        raise NotImplementedError

    def _offer(self) -> dict[str, Any]:
        return {}

    def parse(self, raw: str) -> Parsed | None:
        return parse_request(
            raw,
            self.bridge,
            self.task_id,
            self.attempt,
            self.max_bytes,
            self._build,
        )

    # -- receipts ------------------------------------------------------------------

    def _write_receipt(
        self, ids: dict[str, str], stored: Stored | None, refusal: Refusal | None
    ) -> None:
        rec: dict[str, Any] = {
            "v": self.bridge.protocol,
            "type": "receipt",
            "request_id": ids.get("request_id"),
            "nonce": ids.get("nonce"),
            "task_id": self.task_id,
            "attempt": self.attempt,
            "at": _iso(self.now()),
        }
        if stored is not None:
            rec.update(ok=True, **self._receipt_fields(stored))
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

    def _admit_request(self, request: Any) -> Refusal | None:
        del request
        if self._served >= self.bridge.max_requests:
            return Refusal(
                "too_many",
                f"at most {self.bridge.max_requests} {self.bridge.request_type}"
                " requests per attempt",
            )
        self._served += 1
        return None

    def _refund_request(self, request: Any) -> None:
        del request
        self._served -= 1

    async def _serve(self, raw: str) -> None:
        label = self.bridge.label
        parsed = self.parse(raw)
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
                "%s request refused (task %s): %s", label, self.task_id, refusal.code
            )
            await asyncio.to_thread(self._write_receipt, ids, None, refusal)

        if not self._active():
            return await fail(
                Refusal("no_active_attempt", "the attempt is no longer active")
            )
        if refusal := self._admit_request(request):
            return await fail(refusal)
        spooled = await asyncio.to_thread(_read_spooled, self.spool, request)
        (self.spool / request.nonce).unlink(missing_ok=True)
        if isinstance(spooled, Refusal):
            return await fail(spooled)
        try:
            stored = await self._store({**dataclasses.asdict(request), "data": spooled})
        except Exception as err:
            log.warning(
                "%s store failed (task %s): %s", label, self.task_id, str(err)[:200]
            )
            stored = {
                "ok": False,
                "code": "upload_failed",
                "message": "the request failed; retry",
                "retryable": True,
            }
        if not stored.get("ok"):
            retryable = bool(stored.get("retryable"))
            if retryable:
                self._refund_request(
                    request
                )  # a retryable failure does not use up the allowance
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
            "%s request file is not a plain file; relay stopped (%s)",
            self.bridge.label,
            self.task_id,
        )
        return []

    def _new_lines(self) -> list[str]:
        """Complete new lines of the request file, from the offset."""
        line_max = self.bridge.line_max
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
            if len(buf) >= line_max * 4:
                self._offset += len(buf)  # a runaway line: skip it
            return []
        self._offset += end + 1
        text = buf[:end].decode("utf-8", errors="replace")
        return [ln for ln in text.split("\n") if ln.strip() and len(ln) <= line_max]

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
        """Tell the worker that this bridge is on offer for this attempt (atomic
        replace)."""
        temp = Path(f"{self.status_file}.{os.getpid()}.tmp")
        temp.unlink(missing_ok=True)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        try:
            offer = {
                "v": self.bridge.protocol,
                "capability": self.bridge.capability,
                "task_id": self.task_id,
                "attempt": self.attempt,
                "max_bytes": self.max_bytes,
                **self._offer(),
            }
            os.write(fd, (json.dumps(offer) + "\n").encode())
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
            log.warning(
                "%s relay failed (will retry): %s", self.bridge.label, str(err)[:200]
            )
            return 0
        finally:
            self._busy = False

    async def stop(self) -> None:
        """Stop serving and withdraw the offer, so a late request fails as
        unsupported."""
        await super().stop()
        self.status_file.unlink(missing_ok=True)
