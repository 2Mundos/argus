"""Relay of token usage (account usage spec 3.8, 3.9).

The task container holds no Argus token. `argus-delegate` (executor role) and the harness
hook (engine role) append usage records to a file in the group directory, which the
container mounts. This relay reads that file, checks every record against what the host
itself knows (the claimed task and attempt, and the accounts the agent really holds), and
posts `POST /api/accounts/{id}/usage` with the host's token.

The file is untrusted input: records name a task, attempt, role and account, but the
account that is billed is always the one this host leased for that role, and the body is
rebuilt field by field. A record that does not fit is dropped with a reason code.
"""

import asyncio
import errno
import json
import os
import re
import stat
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._common import (
    Clock,
    HeldAccountIds,
    PollingRelay,
    Refused,
    assert_real_dir,
    count,
    error_status,
    is_permanent,
    label,
    log,
    safe_int,
)

# Where the container appends usage records; keep in step with engines/usage.mjs.
USAGE_RELAY_FILE = "argus-usage.jsonl"
READ_MAX = 1024 * 1024  # per poll
PENDING_MAX = 500
DRAIN_S = 10.0
RUN_KEY = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
REASON = re.compile(r"^[a-z0-9_]{1,60}$")
ROLES = ("engine", "executor")

UsageBody = dict[str, Any]


@dataclass(frozen=True)
class CheckedUsage:
    account_id: str
    body: UsageBody


def _money(x: object) -> tuple[bool, float | int | None]:
    """(valid, value): a missing figure is None, never a zero."""
    if x is None:
        return True, None
    if (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and x == x
        and abs(x) != float("inf")
        and x >= 0
    ):
        return True, x
    return False, None


def _figure(x: object) -> tuple[bool, int | None]:
    if x is None:
        return True, None
    n = count(x)
    return (n is not None), n


def check_usage_record(
    raw: object, task_id: str, attempt: int, held: HeldAccountIds
) -> CheckedUsage | Refused:
    """One record from the container against the host's own view.

    The account a record names must be the one held for its role; an executor without a
    lease of its own runs on the engine's account (the same lease, never a second one).
    """
    if (
        not isinstance(raw, dict)
        or safe_int(raw.get("v")) != 1
        or raw.get("kind") != "usage"
    ):
        return Refused("not_usage")
    if raw.get("task_id") != task_id or safe_int(raw.get("attempt")) != attempt:
        return Refused("other_task")
    role = raw.get("role")
    if role not in ROLES:
        return Refused("bad_role")
    account_id = (held.executor or held.engine) if role == "executor" else held.engine
    if not account_id:
        return Refused("no_account_held")
    if raw.get("account_id") != account_id:
        return Refused("account_mismatch")
    p = raw.get("payload")
    if not isinstance(p, dict) or p.get("task_id") != task_id:
        return Refused("bad_payload")
    run_key = p.get("run_key")
    if not isinstance(run_key, str) or not RUN_KEY.match(run_key):
        return Refused("bad_run_key")
    ok_in, input_tokens = _figure(p.get("input_tokens"))
    ok_out, output_tokens = _figure(p.get("output_tokens"))
    ok_cached, cached = _figure(p.get("cached_input_tokens"))
    ok_cost, cost = _money(p.get("cost_usd"))
    if not (ok_in and ok_out and ok_cached and ok_cost):
        return Refused("bad_figures")
    figures = [input_tokens, output_tokens, cached, cost]
    measurement = p.get("measurement")
    body: UsageBody = {
        "task_id": task_id,
        "attempt": attempt,
        "model": label(p.get("model"), 100),
        "engine": label(p.get("engine"), 50),
        "role": role,
        "measurement": "not_reported" if measurement == "not_reported" else "measured",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cached,
        "cost_usd": cost,
        "run_key": run_key,
    }
    if measurement not in ("measured", "not_reported"):
        return Refused("bad_measurement")
    if body["measurement"] == "not_reported":
        # The API rejects figures on an unmeasured run; a missing figure is never a zero.
        if any(f is not None for f in figures):
            return Refused("unmeasured_with_figures")
        reason = p.get("reason")
        body["reason"] = (
            reason if isinstance(reason, str) and REASON.match(reason) else "unknown"
        )
    elif all(f is None for f in figures):
        return Refused("measured_without_figures")
    return CheckedUsage(account_id, body)


def check_auth_rejected_record(
    raw: object, task_id: str, attempt: int, held: HeldAccountIds
) -> str | Refused:
    """The executor account id a `{kind: "auth_rejected"}` record names, or why not.

    A delegated CLI said its credential was rejected. Only the executor lease this host
    holds can be named; the record carries no text, so the host reports a fixed reason and
    never free text from the container.
    """
    if (
        not isinstance(raw, dict)
        or safe_int(raw.get("v")) != 1
        or raw.get("kind") != "auth_rejected"
    ):
        return Refused("not_auth_rejected")
    if raw.get("task_id") != task_id or safe_int(raw.get("attempt")) != attempt:
        return Refused("other_task")
    if raw.get("role") != "executor":
        return Refused("bad_role")
    if not held.executor:
        return Refused("no_account_held")
    if raw.get("account_id") != held.executor:
        return Refused("account_mismatch")
    return held.executor


def read_spool_chunk(
    path: Path, offset: int, limit: int
) -> tuple[bytes, int, int, bool] | None:
    """(bytes, new offset, file size, restarted) of a plain file from `offset`; a file
    that shrank is read again from the top. None when missing. Raises `OSError(ELOOP)` for
    a symlink and `ValueError` for a hard link or a file that is not a plain one."""
    assert_real_dir(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("not a plain file")
        restarted = st.st_size < offset
        if restarted:
            offset = 0
        chunk = b""
        if st.st_size > offset:
            chunk = os.pread(fd, min(st.st_size - offset, limit), offset)
        return chunk, offset + len(chunk), st.st_size, restarted
    finally:
        os.close(fd)


class UsageRelay(PollingRelay):
    """Reads the container's usage file and posts each valid record once.

    Transient failures (network, 5xx, 429, 409 conflicts) keep the record and back off; a
    permanent refusal (403/404/422/...) drops it, as does 401 (the channel stops anyway).
    The API deduplicates on `run_key`, so a record posted twice (a retry after a lost
    response) adds no row.
    """

    name = "usage"

    def __init__(
        self,
        file: Path | str,
        task_id: str,
        attempt: int,
        held: Callable[[], HeldAccountIds],
        post: Callable[[str, UsageBody], Awaitable[object]],
        *,
        auth_rejected: Callable[[str], Awaitable[object]] | None = None,
        on_engine_model: Callable[[str | None, str], None] | None = None,
        feed: Callable[[], Sequence[object]] | None = None,
        now: Clock | None = None,
    ) -> None:
        super().__init__(task_id, now)
        self.file = Path(file)
        self.attempt = attempt
        self._held = held
        self._post = post
        self._auth_rejected = auth_rejected
        self._on_engine_model = on_engine_model
        # Host-side records of a native worker's engine turns (append-only list). They
        # take the same checks and the same queue as the spool lines.
        self._feed = feed
        self._fed = 0
        self._offset = 0
        self._tail = b""
        self._file_size = 0
        self._pending: deque[CheckedUsage] = deque()
        self._seen: set[str] = (
            set()
        )  # run_keys read in this relay: a rewrite does not repost
        self._rejected: set[str] = set()  # accounts already reported (or queued)
        self._reject_pending: deque[str] = deque()

    @property
    def pending(self) -> int:
        return len(self._pending)

    def rearm_auth_rejected(self, account_id: str) -> None:
        """Allow a subsequent `auth_rejected` record for `account_id` after a forced refresh."""
        self._rejected.discard(account_id)

    def _idle(self) -> bool:
        return (
            not self._pending
            and not self._reject_pending
            and self._file_size <= self._offset
            and (self._feed is None or self._fed >= len(self._feed()))
        )

    def _read_feed(self) -> None:
        if self._feed is None:
            return
        records = self._feed()
        while self._fed < len(records):
            rec = records[self._fed]
            self._fed += 1
            # The host stamped the account the turn ran on; a later lease switch must
            # not turn it into a mismatch, so the engine account is taken from the record.
            held = self._held()
            acct = rec.get("account_id") if isinstance(rec, dict) else None
            self._take_record(
                rec,
                HeldAccountIds(
                    engine=acct if isinstance(acct, str) else held.engine,
                    executor=held.executor,
                ),
            )

    async def _read_new(self) -> None:
        self._read_feed()
        try:
            got = await asyncio.to_thread(
                read_spool_chunk, self.file, self._offset, READ_MAX
            )
        except OSError as err:
            if err.errno == errno.ELOOP:
                self.stopped = True
                log.warning(
                    "Usage relay file is a symlink; relay stopped (%s)", self.task_id
                )
                return
            raise
        except ValueError:
            self.stopped = True
            log.warning(
                "Usage relay file is not a plain file; relay stopped (%s)", self.task_id
            )
            return
        if got is None:
            return
        chunk, self._offset, self._file_size, restarted = got
        if restarted:
            self._tail = b""  # replaced or truncated: seen run_keys are not reposted
        *lines, tail = (self._tail + chunk).split(b"\n")
        self._tail = b"" if len(tail) > READ_MAX else tail  # an unfinished record waits
        for line in lines:
            if line.strip():
                self._take(line)

    def _take(self, line: bytes) -> None:
        try:
            rec = json.loads(line)
        except ValueError:
            return  # a torn line
        self._take_record(rec, self._held())

    def _take_record(self, rec: object, held: HeldAccountIds) -> None:
        if isinstance(rec, dict) and rec.get("kind") == "auth_rejected":
            auth = check_auth_rejected_record(rec, self.task_id, self.attempt, held)
            if isinstance(auth, Refused):
                if auth.why != "other_task":
                    self._drop(auth.why)
            elif self._auth_rejected and auth not in self._rejected:
                self._rejected.add(auth)
                self._reject_pending.append(auth)
            return
        checked = check_usage_record(rec, self.task_id, self.attempt, held)
        if isinstance(checked, Refused):
            if checked.why != "other_task":
                self._drop(checked.why)
            return
        run_key = checked.body["run_key"]
        if run_key in self._seen:
            return
        self._seen.add(run_key)
        if (
            checked.body["role"] == "engine"
            and checked.body["model"]
            and self._on_engine_model
        ):
            self._on_engine_model(checked.body["engine"], checked.body["model"])
        if len(self._pending) >= PENDING_MAX:
            self._pending.popleft()
        self._pending.append(checked)

    async def _post_rejections(self) -> None:
        while self._reject_pending and self._auth_rejected:
            try:
                await self._auth_rejected(self._reject_pending[0])
                self._reject_pending.popleft()
            except Exception as err:
                status = error_status(err)
                # Not the holder any more, or a refusal: retrying cannot help.
                if status is not None and 400 <= status < 500 and status != 429:
                    self._reject_pending.popleft()
                    self._drop(f"auth_rejected_http_{status}")
                    continue
                return  # transient: the next poll tries again

    async def _post_pending(self) -> None:
        while self._pending and self.backoff.ready(self.now()):
            item = self._pending[0]
            try:
                await self._post(item.account_id, item.body)
            except Exception as err:
                status = error_status(err)
                if status == 401:
                    self.stopped = True
                    return
                if is_permanent(status):  # 403 not the holder, 404, 422
                    self._pending.popleft()
                    self._drop(f"http_{status}")
                    continue
                self.backoff.fail(self.now())
                return
            self._pending.popleft()
            self._posted += 1
            self.backoff.ok()

    async def _cycle(self) -> None:
        await self._read_new()
        await self._post_rejections()
        await self._post_pending()
