"""Host side of the argus-task file channel (task helpers spec 3.4).

The helper runs in the agent container without an Argus token. It and the host share
`<task workspace>/.git/argus/`: the host writes `interrupt` while a steer waits for the
turn to end, so a blocking `argus-task wait` returns; the helper writes `waiting.json` while it
waits, and the host turns it into a `waiting` progress milestone.

The workspace belongs to the container, so everything in it is untrusted. The host walks
from its own group directory to `.git/argus` one component at a time, opening each as a
directory without following symlinks (each open is relative to the handle of the one
before it), and then works only through the last handle, so a worker that swaps a
directory for a symlink mid-way cannot redirect a read or write. It never opens a FIFO or
device, reads at most a few KiB, and rebuilds the milestone field by field.
"""

import asyncio
import json
import os
import re
import stat
from collections.abc import Awaitable, Callable
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ..workspace.checkout import TASK_WORKSPACES_DIR, task_workspace_path
from ._common import (
    Clock,
    PollingRelay,
    error_code,
    error_status,
    is_claim_lost,
    log,
    parse_instant_ms,
)
from .git_bridge import GIT_BRIDGE_DIR_NAME

READ_MAX = 4096
STALE_MS = 15 * 60_000  # a wait call is capped well below this (spec 3.3)
REPOST_MS = 5 * 60_000  # keeps a long wait out of the quiet flag (20 min)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_FAILED = 20
OUTCOME_STATES = ("failure", "success", "skipped", "unknown")

_REF = re.compile(r"[\x20-\x7e]{1,200}")
_CONTEXT = re.compile(r"[\x20-\x7e]{1,100}")
_SHA = re.compile(r"[0-9a-f]{7,64}", re.IGNORECASE)


@dataclass(frozen=True)
class Outcome:
    """How a finished ci wait ended: the overall state and the failed contexts."""

    state: Literal["failure", "success", "skipped", "unknown"]
    failed: tuple[str, ...] = ()


@dataclass(frozen=True)
class Waiting:
    """A pending wait, or (with `outcome`) a finished one the host turns into one last
    milestone."""

    on: Literal["ci", "review"]
    ref: str
    since: str
    sha: str | None = None
    outcome: Outcome | None = None


def _iso(ms: float) -> str:
    return (
        datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{int(ms) % 1000:03d}Z"
    )


@contextmanager
def _open_dirs(group_dir: str, task_id: str, create: bool):
    """Yield the fd of `<group>/task-workspaces/<task>/.git/argus`, opened one component at a
    time without following a link; raises OSError (or ValueError for a bad id) otherwise."""
    fds: list[int] = []
    try:
        task_workspace_path(group_dir, task_id)  # validates the id
        fds.append(os.open(group_dir, os.O_RDONLY | os.O_DIRECTORY))
        for name in (TASK_WORKSPACES_DIR, task_id, ".git", "argus"):
            if name == "argus" and create:
                with suppress(FileExistsError):
                    os.mkdir(name, dir_fd=fds[-1])
            fds.append(os.open(name, DIR_FLAGS, dir_fd=fds[-1]))
        yield fds[-1]
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _mark_steer(group_dir: str, task_id: str, now: datetime) -> bool:
    try:
        with _open_dirs(group_dir, task_id, True) as dir_fd:
            temp = f".interrupt.{os.getpid()}.{int(now.timestamp() * 1000)}"
            try:
                fd = os.open(
                    temp,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o644,
                    dir_fd=dir_fd,
                )
                try:
                    stamp = _iso(now.timestamp() * 1000)
                    os.write(
                        fd,
                        f"{json.dumps({'reason': 'steer', 'at': stamp}, separators=(',', ':'))}\n".encode(),
                    )
                finally:
                    os.close(fd)
                # Replaces a symlink, never follows it.
                os.rename(temp, "interrupt", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except OSError:
                with suppress(OSError):
                    os.unlink(temp, dir_fd=dir_fd)
                return False
            return True
    except (OSError, ValueError):
        return False


async def mark_steer(group_dir: str, task_id: str, now: datetime) -> bool:
    """Tell any running wait that a steer arrived. Best effort: a failure only delays the
    steer."""
    return await asyncio.to_thread(_mark_steer, group_dir, task_id, now)


def _parse_outcome(raw: object) -> Outcome | None:
    if not isinstance(raw, dict):
        return None
    state, failed = raw.get("state"), raw.get("failed")
    if (
        state not in OUTCOME_STATES
        or not isinstance(failed, list)
        or len(failed) > MAX_FAILED
    ):
        return None
    if not all(isinstance(c, str) and _CONTEXT.fullmatch(c) for c in failed):
        return None
    return Outcome(state, tuple(failed))


def parse_waiting(raw: object, now_ms: float) -> Waiting | None:
    """Validate what the helper wrote; None for anything that is not exactly a waiting
    record."""
    if not isinstance(raw, dict):
        return None
    on, ref, since = raw.get("on"), raw.get("ref"), raw.get("since")
    sha, outcome = raw.get("sha"), raw.get("outcome")
    if on not in ("ci", "review"):
        return None
    if not isinstance(ref, str) or not _REF.fullmatch(ref):
        return None
    if not isinstance(since, str) or len(since) > 40:
        return None
    at = parse_instant_ms(since)
    if at is None or at > now_ms + 60_000:
        return None
    base = Waiting(on, ref, _iso(at))
    if "sha" not in raw:
        return base if "outcome" not in raw else None
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return None
    with_sha = replace(base, sha=sha.lower())
    if "outcome" not in raw:
        return with_sha
    parsed = _parse_outcome(outcome) if on == "ci" else None
    return replace(with_sha, outcome=parsed) if parsed else None


@contextmanager
def _open_bridge_dir(group_dir: str, task_id: str):
    """Yield the fd of `<group>/argus-task-git-bridge`, opened without following a link.
    Used as a fallback when `<workdir>/.git` is mounted read-only inside Codex bwrap."""
    fds: list[int] = []
    try:
        task_workspace_path(group_dir, task_id)  # validates the id
        fds.append(os.open(group_dir, os.O_RDONLY | os.O_DIRECTORY))
        fds.append(os.open(GIT_BRIDGE_DIR_NAME, DIR_FLAGS, dir_fd=fds[-1]))
        yield fds[-1]
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _read_waiting_from_fd(
    dir_fd: int, now_ms: float, not_before_ms: float
) -> Waiting | None:
    try:
        # O_NONBLOCK: a FIFO opens at once and is refused below, not hung on.
        fd = os.open(
            "waiting.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=dir_fd,
        )
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        mtime_ms = st.st_mtime * 1000
        if (
            not stat.S_ISREG(st.st_mode)
            or now_ms - mtime_ms > STALE_MS
            or mtime_ms < not_before_ms
        ):
            return None
        data = os.pread(fd, READ_MAX, 0)
        return parse_waiting(json.loads(data.decode("utf-8", errors="replace")), now_ms)
    except ValueError:
        return None
    finally:
        os.close(fd)


def _read_waiting(
    group_dir: str, task_id: str, now_ms: float, not_before_ms: float
) -> Waiting | None:
    try:
        with _open_dirs(group_dir, task_id, False) as dir_fd:
            found = _read_waiting_from_fd(dir_fd, now_ms, not_before_ms)
            if found is not None:
                return found
    except (OSError, ValueError):
        pass
    try:
        with _open_bridge_dir(group_dir, task_id) as dir_fd:
            return _read_waiting_from_fd(dir_fd, now_ms, not_before_ms)
    except (OSError, ValueError):
        return None


async def read_waiting(
    group_dir: str, task_id: str, now_ms: float, not_before_ms: float = 0
) -> Waiting | None:
    """The waiting record, or None when there is none, it is stale, it is not valid, or it
    was last written before `not_before_ms` (the attempt's start): a record from an earlier
    attempt in the same workspace is never relayed as this attempt's progress."""
    return await asyncio.to_thread(
        _read_waiting, group_dir, task_id, now_ms, not_before_ms
    )


def waiting_message(w: Waiting) -> str:
    at = f" at {w.sha[:7]}" if w.on == "ci" and w.sha else ""
    return f"Waiting on {'CI' if w.on == 'ci' else 'review'} for {w.ref}{at}"


def waiting_milestone(w: Waiting) -> dict[str, Any]:
    """The progress post for a record. A pending wait is `waiting`; a finished one is the
    single `ci_failed` / `ci_passed` milestone that replaces it (the API has no kind for
    "inconclusive", so `unknown` is not a pass). The failed contexts travel in the message:
    milestone data is a closed set (progress milestones spec 3.1) and carries only the sha."""
    outcome, sha = w.outcome, w.sha
    if outcome is None or sha is None:
        return {
            "kind": "waiting",
            "message": waiting_message(w),
            "data": {"on": w.on, "ref": w.ref, "since": w.since},
        }
    at = sha[:7]
    failed = f": {', '.join(outcome.failed)}" if outcome.failed else ""
    message = {
        "failure": f"CI failed at {at}{failed}",
        "success": f"CI passed at {at}",
        "skipped": f"CI skipped at {at}",
        "unknown": f"CI inconclusive at {at}: unknown",
    }[outcome.state]
    passed = outcome.state in ("success", "skipped")
    return {
        "kind": "ci_passed" if passed else "ci_failed",
        "message": message,
        "data": {"sha": sha[:40]},
    }


@dataclass
class WaitingRelay:
    """Decides when a waiting record becomes a milestone post: when it differs from the last
    one posted, and again every few minutes while it lasts. Call `posted` after a successful
    post.

    An outcome is posted once; only a pending wait is repeated to stay out of the quiet
    flag. A failure is posted again only when its failed set grows: a fail-fast wait reports
    the first failures, and a later call on the same commit that sees more of them updates
    the milestone.
    """

    _key: str | None = field(default=None, init=False)
    _at: float = field(default=0.0, init=False)
    _failed: set[str] = field(default_factory=set, init=False)

    @staticmethod
    def _key_of(w: Waiting) -> str:
        if w.outcome:
            return f"{w.on}|{w.ref}|{w.sha}|{w.outcome.state}"
        return f"{w.on}|{w.ref}|{w.since}|{w.sha or ''}"

    def due(self, w: Waiting | None, now_ms: float) -> bool:
        if w is None:
            self.reset()
            return False
        if self._key is None or self._key != self._key_of(w):
            return True
        if not w.outcome:
            return now_ms - self._at >= REPOST_MS
        return any(c not in self._failed for c in w.outcome.failed)

    def posted(self, w: Waiting, now_ms: float) -> None:
        key = self._key_of(w)
        seen = set(self._failed) if self._key == key else set()
        if w.outcome:
            seen.update(w.outcome.failed)
        self._key, self._at, self._failed = key, now_ms, seen

    def reset(self) -> None:
        self._key = None
        self._failed = set()


class TaskSignalsRelay(PollingRelay):
    """Turns the helper's waiting record into `waiting` / `ci_*` progress milestones.

    `claimed_at_ms` is the attempt's start: an older record is the previous attempt's wait.
    A failed post is retried on the next poll; 401 or a lost claim stops the relay.

    It also keeps the `interrupt` marker fresh while `steer_pending` says the session holds
    a steer its agent has not read: the helper ignores a marker older than its own start, so
    a single write would miss a wait that starts later in the same turn.
    """

    name = "task signals"

    def __init__(
        self,
        group_dir: Path | str,
        task_id: str,
        attempt: int,
        claimed_at_ms: float,
        post: Callable[[dict[str, Any]], Awaitable[object]],
        now: Clock | None = None,
        steer_pending: Callable[[], bool] = lambda: False,
    ) -> None:
        super().__init__(task_id, now)
        self._steer_pending = steer_pending
        self.group_dir = str(group_dir)
        self.attempt = attempt
        self.claimed_at_ms = claimed_at_ms
        self._post = post
        self._gate = WaitingRelay()

    async def _cycle(self) -> None:
        now = self.now()
        if self._steer_pending():
            at = datetime.fromtimestamp(now / 1000, UTC)
            await mark_steer(self.group_dir, self.task_id, at)
        waiting = await read_waiting(
            self.group_dir, self.task_id, now, self.claimed_at_ms
        )
        if waiting is None:
            self._gate.reset()
            return
        if not self._gate.due(waiting, now):
            return
        try:
            await self._post({"attempt": self.attempt, **waiting_milestone(waiting)})
        except Exception as err:
            status = error_status(err)
            if status == 401 or is_claim_lost(status, error_code(err)):
                self.stopped = True
            log.warning(
                "Argus waiting milestone failed (will retry): %s", str(err)[:200]
            )
            return
        self._gate.posted(waiting, now)
        self._posted += 1
