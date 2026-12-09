"""Shared pieces of the host-side relays.

Every relay reads an untrusted spool the task container writes (a file or a directory in
the group directory), checks each record against what the host itself knows (the claimed
task and attempt, the held accounts, the repository), rebuilds the body field by field and
posts it with the host's token. A relay never blocks the loop: `start()` runs `poll()` on
an interval in a background task, `drain()` flushes before the attempt ends and `stop()`
ends it. A restarted relay re-reads its spool from the top; the API deduplicates.
"""

import asyncio
import errno
import logging
import os
import re
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("argus_worker.relays")

# 409 codes meaning the claim is no longer ours (same set as api_client.CLAIM_LOST).
CLAIM_LOST = frozenset({"stale_attempt", "not_assignee", "not_claimed"})
# 4xx answers that a retry can still fix.
RETRYABLE_4XX = frozenset({408, 409, 425, 429})
BACKOFF_MIN_MS = 2000
BACKOFF_MAX_MS = 30_000
POLL_INTERVAL_S = 2.0

RUN_KEY_R1 = re.compile(r"^r1:[A-Za-z0-9._:-]{1,196}$")
RUN_KEY_HASHED = re.compile(r"^r1:[0-9a-f]{64}$")

Clock = Callable[[], float]


def wall_ms() -> float:
    return time.time() * 1000


def parse_instant_ms(text: str) -> float | None:
    """Epoch milliseconds of an ISO 8601 instant (naive means UTC), or None."""
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.timestamp() * 1000


def is_object(x: object) -> bool:
    return isinstance(x, dict)


def safe_int(x: object) -> int | None:
    """The value when it is a JSON integer (JS `Number.isSafeInteger` parity: 3.0 counts,
    a bool or a string does not), else None."""
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x if abs(x) <= 2**53 - 1 else None
    if isinstance(x, float) and x.is_integer() and abs(x) <= 2**53 - 1:
        return int(x)
    return None


def count(x: object) -> int | None:
    """A non-negative safe integer, else None."""
    n = safe_int(x)
    return n if n is not None and n >= 0 else None


def label(x: object, limit: int) -> str | None:
    return x[:limit] if isinstance(x, str) and x.strip() else None


def error_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", "")
    return code if isinstance(code, str) else ""


def is_permanent(status: int | None) -> bool:
    """A 4xx a retry cannot fix (403 not the holder, 404, 413, 422...)."""
    return status is not None and 400 <= status < 500 and status not in RETRYABLE_4XX


def is_claim_lost(status: int | None, code: str) -> bool:
    return status == 409 and code in CLAIM_LOST


def run_key_names_task(run_key: str, task_id: str) -> bool:
    """A run key names its task (the hashed form of a very long key cannot be checked)."""
    if RUN_KEY_HASHED.match(run_key):
        return True
    return run_key.split(":")[1] == re.sub(r"[^A-Za-z0-9._-]", "_", task_id)


def read_plain_file(path: Path, limit: int) -> bytes | None:
    """Up to `limit` bytes of a plain, singly linked regular file; None when missing.

    Raises `UnsafeFile` for a symlink, a hard link or anything that is not a regular
    file. Never blocks on a FIFO and never follows a link.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as err:
        if err.errno == errno.ELOOP:
            raise UnsafeFile("symlink") from err
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise UnsafeFile("hard link" if stat.S_ISREG(st.st_mode) else "not a file")
        return os.pread(fd, min(st.st_size, limit), 0)
    finally:
        os.close(fd)


class UnsafeFile(Exception):
    """The spool path is a link or not a plain file: the relay stops."""


def assert_real_dir(directory: Path) -> None:
    if not stat.S_ISDIR(os.lstat(directory).st_mode):
        raise NotADirectoryError("relay directory is not a plain directory")


def reset_relay_file(file: Path) -> None:
    """Replace whatever is at `file` with a new empty regular file, never following a
    link, so only the new attempt's records are relayed."""
    file.parent.mkdir(parents=True, exist_ok=True)
    assert_real_dir(file.parent)
    file.unlink(missing_ok=True)
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    os.close(fd)
    file.chmod(0o666)  # the container user appends to it


class Backoff:
    """Exponential back-off between 2 s and 30 s; `ready(now)` says when to try again."""

    def __init__(self) -> None:
        self.ms = 0.0
        self.not_before = 0.0

    def fail(self, now_ms: float) -> None:
        self.ms = min(max(self.ms * 2, BACKOFF_MIN_MS), BACKOFF_MAX_MS)
        self.not_before = now_ms + self.ms

    def ok(self) -> None:
        self.ms = 0.0

    def ready(self, now_ms: float) -> bool:
        return now_ms >= self.not_before


class PollingRelay:
    """Base of a relay: a busy-guarded poll, drop statistics and the background task."""

    name = "relay"
    drain_timeout_s = 10.0

    def __init__(self, task_id: str, now: Clock | None = None) -> None:
        self.task_id = task_id
        self.now: Clock = now or wall_ms
        self.stopped = False
        self._busy = False
        self._loop_task: asyncio.Task[None] | None = None
        self._posted = 0
        self._dropped: dict[str, int] = {}
        self.backoff = Backoff()

    # -- stats -----------------------------------------------------------------------

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "posted": self._posted,
            "dropped": sum(self._dropped.values()),
            "reasons": dict(self._dropped),
        }

    def _drop(self, why: str) -> None:
        self._dropped[why] = self._dropped.get(why, 0) + 1
        log.warning(
            "Argus %s record dropped (task %s): %s", self.name, self.task_id, why
        )

    @property
    def pending(self) -> int:
        return 0

    # -- the one cycle a subclass implements ------------------------------------------

    async def _cycle(self) -> None:
        raise NotImplementedError

    async def _poll(self) -> bool:
        """Run one cycle; False when one is already in flight. Never raises."""
        if self.stopped:
            return True
        if self._busy:
            return False
        self._busy = True
        try:
            await self._cycle()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.warning("%s relay failed (will retry): %s", self.name, str(err)[:200])
        finally:
            self._busy = False
        return True

    async def poll(self) -> None:
        await self._poll()

    def _idle(self) -> bool:
        return self.pending == 0

    async def drain(self, timeout_s: float | None = None) -> int:
        """Before the attempt ends: poll until nothing is left (waiting out a back-off),
        at most `timeout_s`. Returns the records left unposted."""
        deadline = time.monotonic() + (
            self.drain_timeout_s if timeout_s is None else timeout_s
        )
        while True:
            ran = await self._poll()
            if self.stopped or (ran and self._idle()) or time.monotonic() >= deadline:
                break
            wait_s = max(
                0.05,
                min(
                    (self.backoff.not_before - self.now()) / 1000,
                    deadline - time.monotonic(),
                ),
            )
            await asyncio.sleep(wait_s)
        return self.pending

    # -- lifecycle ---------------------------------------------------------------------

    def start(self, interval_s: float = POLL_INTERVAL_S) -> None:
        """Poll on an interval in a background task; the loop never waits for it."""
        if self._loop_task is None and not self.stopped:
            self._loop_task = asyncio.get_running_loop().create_task(
                self._run(interval_s), name=f"relay-{self.name}-{self.task_id}"
            )

    async def _run(self, interval_s: float) -> None:
        while not self.stopped:
            await self._poll()
            await asyncio.sleep(interval_s)

    async def stop(self) -> None:
        self.stopped = True
        task, self._loop_task = self._loop_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@dataclass(frozen=True)
class Refused:
    """A record that does not fit the host's own view, with a reason code."""

    why: str


@dataclass(frozen=True)
class HeldAccountIds:
    """The account ids this agent holds now (None: not leased)."""

    engine: str | None = None
    executor: str | None = None
