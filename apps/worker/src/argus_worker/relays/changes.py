"""Relay of task changes (task changes spec 3.2).

`argus-delegate` writes a diff snapshot of the task workspace, computed in the session
container, to a file in the group directory. This relay reads it and puts it to
`PUT /api/tasks/{id}/changes` with the host's token. The host never runs git over the
workspace: the worker controls its `.git`, and git reads run commands from it.

The file is untrusted input: it must be a plain file, it must name the claimed task and
attempt, and the body is rebuilt field by field. The server validates and redacts again.
"""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ._common import (
    BACKOFF_MAX_MS,
    BACKOFF_MIN_MS,
    Clock,
    PollingRelay,
    UnsafeFile,
    assert_real_dir,
    count,
    error_code,
    error_status,
    is_claim_lost,
    is_permanent,
    log,
    read_plain_file,
    safe_int,
)

# Where `argus-delegate` writes the snapshot; keep in step with engines/changes.mjs.
CHANGES_RELAY_FILE = "argus-task-changes.json"
READ_MAX = 1024 * 1024
MIN_GAP_MS = 10_000  # the host puts at most one snapshot per 10 s
DRAIN_GAP_MS = 5_000  # the server takes one per 5 s
DRAIN_S = 6.0

ChangesBody = dict[str, Any]


def _items(x: object, limit: int) -> list[Any]:
    return x[:limit] if isinstance(x, list) else []


def _is_str(x: object) -> bool:
    return isinstance(x, str)


def changes_body(text: str, task_id: str, attempt: int) -> ChangesBody | None:
    """The body for the claimed task, rebuilt from the file's record; None when it does
    not fit."""
    try:
        rec = json.loads(text)
    except ValueError:
        return None  # empty (just reset) or torn
    if (
        not isinstance(rec, dict)
        or safe_int(rec.get("v")) != 1
        or rec.get("task_id") != task_id
        or safe_int(rec.get("attempt")) != attempt
    ):
        return None
    if not (
        _is_str(rec.get("at"))
        and _is_str(rec.get("branch"))
        and _is_str(rec.get("patch"))
    ):
        return None
    raw_base = rec.get("base")
    base = (
        {"ref": raw_base["ref"], "sha": raw_base["sha"]}
        if isinstance(raw_base, dict)
        and _is_str(raw_base.get("ref"))
        and _is_str(raw_base.get("sha"))
        else None
    )
    truncated = rec.get("truncated")
    if not isinstance(truncated, dict):
        truncated = {}
    return {
        "attempt": attempt,
        "at": rec["at"],
        "branch": rec["branch"],
        "base": base,
        "head": rec["head"] if _is_str(rec.get("head")) else None,
        "commits": [
            {"sha": c["sha"], "subject": c["subject"]}
            for c in _items(rec.get("commits"), 50)
            if isinstance(c, dict)
            and _is_str(c.get("sha"))
            and _is_str(c.get("subject"))
        ],
        "files": [
            {
                "path": f["path"],
                "status": f["status"],
                "added": count(f.get("added")),
                "deleted": count(f.get("deleted")),
                "binary": f.get("binary") is True,
            }
            for f in _items(rec.get("files"), 500)
            if isinstance(f, dict)
            and _is_str(f.get("path"))
            and _is_str(f.get("status"))
        ],
        "untracked": [
            {"path": u["path"], "bytes": count(u.get("bytes")) or 0}
            for u in _items(rec.get("untracked"), 200)
            if isinstance(u, dict) and _is_str(u.get("path"))
        ],
        "patch": rec["patch"],
        "truncated": {
            "files": truncated.get("files") is True,
            "patch": truncated.get("patch") is True,
        },
    }


class ChangesRelay(PollingRelay):
    """Puts the newest snapshot for the claimed task, at most once per 10 s.

    409 `stale_attempt` / `not_assignee` / `not_claimed` and 401 stop it for good; 429, a
    network error or a 5xx back off and retry the same snapshot; any other refusal drops
    that snapshot. Only status and code are logged, never a header or the diff.
    """

    name = "changes"

    def __init__(
        self,
        file: Path | str,
        task_id: str,
        attempt: int,
        put: Callable[[ChangesBody], Awaitable[object]],
        now: Clock | None = None,
    ) -> None:
        super().__init__(task_id, now)
        self.file = Path(file)
        self.attempt = attempt
        self._put = put
        self._last_at: str | None = None  # of the last snapshot put or dropped
        self._last_put_at = float("-inf")

    def _unsafe(self, why: str) -> None:
        self.stopped = True
        log.warning(
            "Task changes file is not a plain file; relay stopped (%s, %s)",
            self.task_id,
            why,
        )

    def _read_body(self) -> ChangesBody | None:
        assert_real_dir(self.file.parent)
        try:
            data = read_plain_file(self.file, READ_MAX + 1)
        except UnsafeFile as err:
            self._unsafe(str(err))
            return None
        if not data or len(data) > READ_MAX:
            return None
        return changes_body(
            data.decode("utf-8", errors="replace"), self.task_id, self.attempt
        )

    async def _step(self, gap_ms: float) -> str:
        """ "put", "none" (nothing new) or "wait" (new, but not yet allowed)."""
        body = await asyncio.to_thread(self._read_body)
        if self.stopped or body is None or body["at"] == self._last_at:
            return "none"
        if self.now() < max(self.backoff.not_before, self._last_put_at + gap_ms):
            return "wait"
        try:
            await self._put(body)
        except Exception as err:
            status, code = error_status(err), error_code(err)
            if status == 401 or is_claim_lost(status, code):
                self.stopped = True
                log.warning(
                    "Argus refuses the task changes; relay stopped (%s, %s)",
                    self.task_id,
                    code,
                )
            elif is_permanent(status):
                self._last_at = body[
                    "at"
                ]  # 413 / 422: this snapshot can never be accepted
                log.warning(
                    "Argus rejected a task changes snapshot; dropped (%s, %s %s)",
                    self.task_id,
                    status,
                    code,
                )
            else:
                self.backoff.ms = min(
                    max(self.backoff.ms * 2, BACKOFF_MIN_MS), BACKOFF_MAX_MS
                )
                self.backoff.not_before = self.now() + self.backoff.ms
            return "wait"
        self._last_at = body["at"]
        self._last_put_at = self.now()
        self.backoff.ok()
        self._posted += 1
        return "put"

    async def _guarded(self, gap_ms: float) -> str:
        if self.stopped:
            return "none"
        if self._busy:
            return "wait"
        self._busy = True
        try:
            return await self._step(gap_ms)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.warning("Task changes relay failed (will retry): %s", str(err)[:200])
            return "wait"
        finally:
            self._busy = False

    async def _cycle(self) -> None:  # the base class poll is replaced below
        await self._step(MIN_GAP_MS)

    async def poll(self) -> None:
        """Put the newest snapshot if it is new and 10 s have passed. Never raises."""
        await self._guarded(MIN_GAP_MS)

    async def drain(self, timeout_s: float | None = None) -> int:
        """The attempt's last snapshot, before it ends: put it as soon as the server's
        5 s pace allows, within `timeout_s`. Never raises."""
        deadline = time.monotonic() + (DRAIN_S if timeout_s is None else timeout_s)
        while time.monotonic() < deadline:
            if await self._guarded(DRAIN_GAP_MS) != "wait":
                return 0
            await asyncio.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        return 1

    async def _run(self, interval_s: float) -> None:
        while not self.stopped:
            await self.poll()
            await asyncio.sleep(interval_s)
