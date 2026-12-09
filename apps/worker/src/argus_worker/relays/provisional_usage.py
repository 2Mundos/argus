"""Relay of provisional executor usage (task cost spec 3.8, account usage spec 3.9).

The delegate container holds no Argus token. While a Claude executor runs,
`argus-delegate` appends the run's cumulative usage so far, one JSON line per new
revision, to a file in the group directory. This relay reads it with the fenced reader,
checks every record against what the host itself knows (the claimed task and attempt, the
executor account it leased, the run) and posts `POST /api/accounts/{id}/usage/provisional`
with the host's token.

The file is untrusted input: the body is rebuilt field by field and a record that does not
fit is dropped with a reason code. Only the newest revision of each run is posted; the API
ignores a revision it already has, so a replay costs nothing.
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._common import (
    RUN_KEY_R1,
    Clock,
    HeldAccountIds,
    PollingRelay,
    Refused,
    count,
    error_code,
    error_status,
    is_claim_lost,
    is_permanent,
    label,
    log,
    run_key_names_task,
    safe_int,
)
from .fenced import FencedReader

# Where the delegate appends provisional usage; keep in step with engines/usage.mjs.
PROVISIONAL_RELAY_FILE = "argus-usage-provisional.jsonl"
RUNS_MAX = 50

ProvisionalBody = dict[str, Any]


@dataclass(frozen=True)
class CheckedProvisional:
    account_id: str
    body: ProvisionalBody


def check_provisional_record(
    raw: object, task_id: str, attempt: int, held: HeldAccountIds
) -> CheckedProvisional | Refused:
    """One record from the container against the host's own view. The account must be the
    one this host leased for the executor (or the engine's, when the executor has none)."""
    if (
        not isinstance(raw, dict)
        or safe_int(raw.get("v")) != 1
        or raw.get("kind") != "usage_provisional"
    ):
        return Refused("not_provisional")
    if raw.get("task_id") != task_id or safe_int(raw.get("attempt")) != attempt:
        return Refused("other_task")
    account_id = held.executor or held.engine
    if not account_id:
        return Refused("no_account_held")
    if raw.get("account_id") != account_id:
        return Refused("account_mismatch")
    run_key = raw.get("run_key")
    if not isinstance(run_key, str) or not RUN_KEY_R1.match(run_key):
        return Refused("bad_run_key")
    if not run_key_names_task(run_key, task_id):
        return Refused("run_mismatch")
    revision = count(raw.get("revision"))
    if revision is None or revision < 1:
        return Refused("bad_revision")
    input_tokens = count(raw.get("input_tokens"))
    output_tokens = count(raw.get("output_tokens"))
    cached = count(raw.get("cached_input_tokens"))
    if input_tokens is None or output_tokens is None or cached is None:
        return Refused("bad_figures")
    return CheckedProvisional(
        account_id,
        {
            "task_id": task_id,
            "attempt": attempt,
            "run_key": run_key,
            "revision": revision,
            "model": label(raw.get("model"), 100),
            "engine": label(raw.get("engine"), 50),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": cached,
        },
    )


class ProvisionalUsageRelay(PollingRelay):
    """Reads the delegate's provisional usage file and posts the newest revision of each run.

    Network errors, 408/409/425/429 and 5xx keep it and back off. A lost claim (409
    stale_attempt, not_assignee, not_claimed) or 401 stops the relay; any other refusal
    drops that revision (a newer one is still posted).
    """

    name = "provisional usage"

    def __init__(
        self,
        file: Path | str,
        task_id: str,
        attempt: int,
        held: Callable[[], HeldAccountIds],
        post: Callable[[str, ProvisionalBody], Awaitable[object]],
        now: Clock | None = None,
    ) -> None:
        super().__init__(task_id, now)
        self.attempt = attempt
        self._held = held
        self._post = post
        self._reader = FencedReader(file)
        # run_key -> newest unposted revision; _posted_rev holds the newest the API took.
        self._pending: dict[str, CheckedProvisional] = {}
        self._posted_rev: dict[str, int] = {}

    @property
    def pending(self) -> int:
        return len(self._pending)

    def _idle(self) -> bool:
        return not self._pending and self._reader.unread == 0

    async def _read_new(self) -> None:
        got = await self._reader.read()
        if self._reader.refused:
            self.stopped = True
            log.warning(
                "Provisional usage file is not a plain file; relay stopped (%s, %s)",
                self.task_id,
                self._reader.refused,
            )
            return
        for _ in range(got.oversized):
            self._drop("line_too_long")
        for line in got.lines:
            try:
                rec = json.loads(line)
            except ValueError:
                self._drop("torn_line")
                continue
            checked = check_provisional_record(
                rec, self.task_id, self.attempt, self._held()
            )
            if isinstance(checked, Refused):
                if checked.why != "other_task":
                    self._drop(checked.why)
                continue
            key = checked.body["run_key"]
            queued = self._pending.get(key)
            newest = max(
                self._posted_rev.get(key, 0), queued.body["revision"] if queued else 0
            )
            if checked.body["revision"] <= newest:
                continue
            if (
                key not in self._pending
                and key not in self._posted_rev
                and len(self._posted_rev) + len(self._pending) >= RUNS_MAX
            ):
                self._drop("too_many_runs")
                continue
            self._pending[key] = checked

    async def _post_pending(self) -> None:
        while self._pending and self.backoff.ready(self.now()):
            key, item = next(iter(self._pending.items()))
            try:
                await self._post(item.account_id, item.body)
            except Exception as err:
                status, code = error_status(err), error_code(err)
                if status == 401:
                    self.stopped = True
                    return
                if is_claim_lost(status, code):
                    self.stopped = True
                    self._pending.clear()
                    log.warning(
                        "Argus refuses provisional usage (claim lost); relay stopped (%s, %s)",
                        self.task_id,
                        code,
                    )
                    return
                if is_permanent(status):
                    if self._pending.get(key) is item:
                        del self._pending[key]
                    self._drop(f"http_{status}")
                    continue
                self.backoff.fail(self.now())
                return
            # A newer revision read while this one was in flight stays pending.
            if self._pending.get(key) is item:
                del self._pending[key]
            self._posted_rev[key] = item.body["revision"]
            self._posted += 1
            self.backoff.ok()

    async def _cycle(self) -> None:
        await self._read_new()
        await self._post_pending()
