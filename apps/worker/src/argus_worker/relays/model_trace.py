"""Relay of model executions and selections (model observability spec 3.6).

Delegate records share the live-log relay file; the host reads only this task and
attempt, keeps delegate-layer rows (at most 20 of each), stamps the executor account it
holds itself and posts `POST /api/tasks/{id}/models`. The harness records are produced
by `EngineSession` directly (it owns the leases and engine turns) and queued here so a
failed post is retried and the last update is drained before the terminal report.
"""

import json
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from argus_core.model_trace import ModelTraceReport
from pydantic import ValidationError

from ._common import (
    Clock,
    HeldAccountIds,
    PollingRelay,
    error_code,
    error_status,
    is_claim_lost,
    is_permanent,
    log,
    safe_int,
)
from .fenced import FencedReader

FENCED_LINE_MAX = 4 * 1024 * 1024
PENDING_MAX = 200

PostModels = Callable[[ModelTraceReport], Awaitable[object]]


def _delegate_report(
    raw: object,
    task_id: str,
    attempt: int,
    account_id: str | None,
    generation: int | None,
) -> ModelTraceReport | None:
    if (
        not isinstance(raw, dict)
        or safe_int(raw.get("v")) != 1
        or raw.get("task_id") != task_id
        or safe_int(raw.get("attempt")) != attempt
    ):
        return None
    models = raw.get("models")
    if not isinstance(models, dict):
        return None
    executions = [
        dict(e)
        for e in models.get("executions", [])
        if isinstance(e, dict) and e.get("layer") == "delegate"
    ][:20]
    selections = [
        dict(s)
        for s in models.get("selections", [])
        if isinstance(s, dict) and s.get("layer") == "delegate"
    ][:20]
    if not executions and not selections:
        return None
    # A container cannot name another account: the host stamps the executor account
    # (or the engine account it falls back to) on every reported row.
    for execution in executions:
        execution["account_id"] = account_id
    for selection in selections:
        selection["to_account_id"] = account_id
    body: dict[str, Any] = {
        "attempt": attempt,
        "executions": executions,
        "selections": selections,
    }
    if generation is not None:
        body["execution_generation"] = generation
    try:
        return ModelTraceReport.model_validate(body)
    except ValidationError:
        return None


class ModelTraceRelay(PollingRelay):
    name = "model trace"

    def __init__(
        self,
        task_id: str,
        attempt: int,
        held: Callable[[], HeldAccountIds],
        post: PostModels,
        *,
        file: Path | str | None = None,
        generation: int | None = None,
        feed: Callable[[], Sequence[object]] | None = None,
        now: Clock | None = None,
    ) -> None:
        super().__init__(task_id, now)
        self.attempt = attempt
        self._held = held
        self._post = post
        self._generation = generation
        self._feed = feed
        self._fed = 0
        self._reader = (
            FencedReader(file, max_line=FENCED_LINE_MAX) if file is not None else None
        )
        self._pending: deque[ModelTraceReport] = deque()

    @property
    def pending(self) -> int:
        unread = self._reader.unread if self._reader else 0
        feed = max(0, len(self._feed()) - self._fed) if self._feed else 0
        return len(self._pending) + unread + feed

    def _queue(self, report: ModelTraceReport) -> None:
        if len(self._pending) >= PENDING_MAX:
            self._pending.popleft()
            self._drop("queue_full")
        self._pending.append(report)

    def _read_feed(self) -> None:
        if self._feed is None:
            return
        records = self._feed()
        while self._fed < len(records):
            raw = records[self._fed]
            self._fed += 1
            try:
                report = ModelTraceReport.model_validate(raw)
            except ValidationError:
                self._drop("invalid_model_report")
                continue
            self._queue(report)

    async def _read_delegate(self) -> None:
        if self._reader is None:
            return
        got = await self._reader.read()
        if self._reader.refused:
            self.stopped = True
            log.warning(
                "Model trace relay file is not a plain file; relay stopped (%s, %s)",
                self.task_id,
                self._reader.refused,
            )
            return
        for _ in range(got.oversized):
            self._drop("line_too_long")
        held = self._held()
        account = held.executor or held.engine
        for raw in got.lines:
            try:
                rec = json.loads(raw)
            except ValueError:
                self._drop("torn_line")
                continue
            report = _delegate_report(
                rec, self.task_id, self.attempt, account, self._generation
            )
            if report is not None:
                self._queue(report)

    async def _post_pending(self) -> None:
        while self._pending and self.backoff.ready(self.now()):
            report = self._pending[0]
            try:
                await self._post(report)
            except Exception as err:
                status, code = error_status(err), error_code(err)
                if status == 401 or is_claim_lost(status, code):
                    self.stopped = True
                    self._pending.clear()
                    log.warning(
                        "Argus refuses the model trace (%s); relay stopped (%s)",
                        code or status,
                        self.task_id,
                    )
                elif is_permanent(status) or status == 409:
                    self._pending.popleft()
                    self._drop(f"http_{status}")
                else:
                    self.backoff.fail(self.now())
                return
            self._pending.popleft()
            self._posted += 1
            self.backoff.ok()

    async def _cycle(self) -> None:
        self._read_feed()
        await self._read_delegate()
        await self._post_pending()
