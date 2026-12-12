"""Relay of the task live log (task live log spec 3.7 and 3.8) for the native worker.

One relay per source. `source="worker"` takes the readable lines of the engine's own
turns from the session (`sessions.livelog.LiveLines`); `source="delegate"` reads the
records `argus-delegate` appends to `argus-task-log.jsonl` in the group directory (the
container has no token) with the fenced reader, keeping only the current task and
attempt. Both post `POST /api/tasks/{id}/log` with the host's token.

Rules (spec 3.1, 3.7): at most one batch per `PACE_MS` per source, at most 200 lines and
`BATCH_MAX_BYTES` per batch. 429, 5xx and network errors keep the batch and back off
(2 s doubling to 30 s); a lost claim (409 stale_attempt, not_assignee, not_claimed) or
401 stops the relay; any other refusal drops that batch. Every line is redacted before
it is posted. A failure here never reaches the turn.

Keepalive: while an engine turn runs and has printed nothing for `KEEPALIVE_MS`, the
worker source posts `session alive, Ns since last output`, so the claim is not shown
quiet. It stops once the turn has been silent for `KEEPALIVE_MAX_SILENCE_MS`, and there
is none between turns, so a session that is really silent still goes quiet and stalls.
"""

import json
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from argus_core.redact import redact
from argus_worker.sessions.livelog import LiveLines

from ._common import (
    Clock,
    PollingRelay,
    error_code,
    error_status,
    is_claim_lost,
    is_permanent,
    log,
    safe_int,
)
from .fenced import FencedReader

# Where argus-delegate appends its batches; keep in step with engines/livelog.mjs.
TASK_LOG_RELAY_FILE = "argus-task-log.jsonl"
BATCH_MAX_LINES = 200
BATCH_MAX_BYTES = 60 * 1024  # the API refuses over 64 KiB
LINE_MAX_CHARS = 2000  # the API cuts longer lines anyway
BUFFER_MAX_LINES = 2000
PACE_MS = 1100  # the API takes one batch per second per task and source
KEEPALIVE_MS = 30_000
KEEPALIVE_MAX_SILENCE_MS = 10 * 60_000  # below the API's 20 min quiet threshold
DRAIN_TIMEOUT_S = 5.0
FENCED_LINE_MAX = 4 * 1024 * 1024  # a record of up to 200 long lines

Source = Literal["worker", "delegate"]
PostLog = Callable[[Source, list[str]], Awaitable[object]]


def _batch(lines: deque[str]) -> list[str]:
    out: list[str] = []
    size = 0
    for line in lines:
        n = len(line.encode()) + 1
        if out and (len(out) >= BATCH_MAX_LINES or size + n > BATCH_MAX_BYTES):
            break
        out.append(line)
        size += n
    return out


class LiveLogRelay(PollingRelay):
    drain_timeout_s = DRAIN_TIMEOUT_S

    def __init__(
        self,
        task_id: str,
        attempt: int,
        source: Source,
        post: PostLog,
        *,
        file: Path | str | None = None,
        feed: Callable[[], LiveLines | None] | None = None,
        secrets: tuple[str, ...] = (),
        now: Clock | None = None,
    ) -> None:
        super().__init__(task_id, now)
        self.name = f"live log ({source})"
        self.attempt = attempt
        self.source: Source = source
        self._post = post
        self._feed = feed
        self._secrets = tuple(s for s in secrets if s)
        self._reader = (
            FencedReader(file, max_line=FENCED_LINE_MAX) if file is not None else None
        )
        self._lines: deque[str] = deque()
        self._lost = 0
        self._turns = 0
        self._last_output = self.now()
        self._last_signal = self._last_output

    @property
    def pending(self) -> int:
        live = self._feed() if self._feed else None
        unread = self._reader.unread if self._reader else 0
        return len(self._lines) + (live.pending if live else 0) + unread

    def _add(self, lines: list[str]) -> None:
        for line in lines:
            line = redact(line, self._secrets)[:LINE_MAX_CHARS]
            if not line.strip():
                continue
            self._lines.append(line)
            if len(self._lines) > BUFFER_MAX_LINES:
                self._lines.popleft()
                self._lost += 1

    async def _read_delegate(self) -> None:
        assert self._reader is not None
        got = await self._reader.read()
        if self._reader.refused:
            self.stopped = True
            log.warning(
                "Live log relay file is not a plain file; relay stopped (%s, %s)",
                self.task_id,
                self._reader.refused,
            )
            return
        for _ in range(got.oversized):
            self._drop("line_too_long")
        for raw in got.lines:
            try:
                rec = json.loads(raw)
            except ValueError:
                self._drop("torn_line")
                continue
            if (
                not isinstance(rec, dict)
                or safe_int(rec.get("v")) != 1
                or rec.get("task_id") != self.task_id
                or safe_int(rec.get("attempt")) != self.attempt
                or not isinstance(rec.get("lines"), list)
            ):
                continue  # another task's, an older attempt's, or not a record
            self._add([x for x in rec["lines"] if isinstance(x, str)])

    def _read_session(self) -> None:
        live = self._feed() if self._feed else None
        if live is None:
            return
        now = self.now()
        if live.turns != self._turns:  # a new turn: its silence starts now
            self._turns = live.turns
            self._last_output = self._last_signal = now
        lines = live.take()
        if lines:
            self._last_output = self._last_signal = now
            self._add(lines)
            return
        silent = now - self._last_output
        if (
            live.running
            and not self._lines
            and now - self._last_signal >= KEEPALIVE_MS
            and silent < KEEPALIVE_MAX_SILENCE_MS
        ):
            self._last_signal = now
            self._add([f"session alive, {round(silent / 1000)}s since last output"])

    async def _post_one(self) -> None:
        """At most one batch per cycle: the pace is the API's rate limit."""
        if not self._lines or not self.backoff.ready(self.now()):
            return
        if self._lost:
            self._lines.appendleft(f"… {self._lost} lines dropped")
            self._lost = 0
        batch = _batch(self._lines)
        try:
            await self._post(self.source, batch)
        except Exception as err:
            status, code = error_status(err), error_code(err)
            if status == 401 or is_claim_lost(status, code):
                self.stopped = True
                self._lines.clear()
                log.warning(
                    "Argus refuses the live log (%s); relay stopped (%s)",
                    code or status,
                    self.task_id,
                )
            elif is_permanent(status) or status == 409:  # lease_expired, agent_*
                for _ in batch:
                    self._lines.popleft()
                self._drop(f"http_{status}")
            else:
                self.backoff.fail(self.now())
            return
        for _ in batch:
            self._lines.popleft()
        self._posted += 1
        self.backoff.ok()
        self.backoff.not_before = self.now() + PACE_MS

    async def _cycle(self) -> None:
        if self._reader is not None:
            await self._read_delegate()
        self._read_session()
        await self._post_one()
