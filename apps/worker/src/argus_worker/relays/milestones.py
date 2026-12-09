"""Relay of structured progress milestones (progress milestones spec 3.3).

The delegate container holds no Argus token. `argus-delegate` appends one JSON line per
milestone to a file in the group directory; this relay reads it with the fenced reader,
checks every record against what the host itself knows (the claimed task and attempt, the
run, the closed kinds and their data shapes, the task's repository), and posts
`POST /api/tasks/{id}/progress` with the host's token.

The file is untrusted input: the body is rebuilt field by field, the message is the host's
own, and a record that does not fit is dropped with a reason code. The same milestone
(task, attempt, kind, data) is posted once, whichever emitter produced it.
"""

import json
import re
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._common import (
    RUN_KEY_R1,
    Clock,
    PollingRelay,
    Refused,
    error_code,
    error_status,
    is_claim_lost,
    is_permanent,
    log,
    run_key_names_task,
    safe_int,
)
from .fenced import FencedReader
from .pr_urls import pull_requests_of

# Where the delegate appends milestones; keep in step with engines/milestones.mjs.
MILESTONE_RELAY_FILE = "argus-milestones.jsonl"
PENDING_MAX = 200
SEEN_MAX = 2000
SHA = re.compile(r"^[0-9a-f]{40}$")
TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Anything shaped like a token or a URL with credentials is never posted.
CREDENTIAL = re.compile(
    r"(?:bearer\s+\S|argus_[A-Za-z0-9]{8}|gh[pousr]_[A-Za-z0-9]{8}|github_pat_"
    r"|sk-[A-Za-z0-9]{8}|://[^/\s]*@)",
    re.IGNORECASE,
)
# waiting and waiting_input are the worker's own words (argus-task, the Claude denials),
# never relayed.
KINDS = (
    "commit_created",
    "pr_opened",
    "ci_running",
    "ci_passed",
    "ci_failed",
    "gate_failed",
    "looping",
)

MilestoneBody = dict[str, Any]


@dataclass(frozen=True)
class CheckedMilestone:
    body: MilestoneBody
    key: str


def _short(sha: object) -> str:
    return str(sha)[:7]


def describe_milestone(kind: str, d: dict[str, Any]) -> str:
    """The readable line that goes with a milestone; keep in step with engines/milestones.mjs."""
    match kind:
        case "commit_created":
            return f"Commit {_short(d['sha'])} created on {d['branch']}"
        case "pr_opened":
            return f"Pull request #{d['number']} opened"
        case "ci_running":
            return f"CI running for {_short(d['sha'])}"
        case "ci_passed":
            return f"CI passed for {_short(d['sha'])}"
        case "ci_failed":
            return f"CI failed for {_short(d['sha'])}"
        case "gate_failed":
            return f"Gate failed: {d['gate']}"
        case _:
            return f"Looping on {d['tool']}: {d['count']} identical calls in a row"


def _exactly(d: dict[str, Any], keys: list[str]) -> bool:
    return len(d) == len(keys) and all(k in d for k in keys)


def _plain_text(x: object, limit: int) -> bool:
    return isinstance(x, str) and 0 < len(x) <= limit and not CONTROL.search(x)


def check_milestone_record(
    raw: object, task_id: str, attempt: int, repository: str | None
) -> CheckedMilestone | Refused:
    """One record from the container against the host's own view. `repository` is the
    task's repository URL: a pull request must belong to it (host, owner and name, any
    casing)."""
    if not isinstance(raw, dict) or safe_int(raw.get("v")) != 1:
        return Refused("not_milestone")
    if raw.get("task_id") != task_id or safe_int(raw.get("attempt")) != attempt:
        return Refused("other_task")
    run_key = raw.get("run_key")
    if not isinstance(run_key, str) or not RUN_KEY_R1.match(run_key):
        return Refused("bad_run_key")
    if not run_key_names_task(run_key, task_id):
        return Refused("run_mismatch")
    kind = raw.get("kind")
    if kind not in KINDS:
        return Refused("bad_kind")
    d = raw.get("data")
    if not isinstance(d, dict):
        return Refused("bad_data")
    data: dict[str, Any]
    if kind == "commit_created":
        if not _exactly(d, ["branch", "sha"]):
            return Refused("bad_data")
        branch, sha = d["branch"], d["sha"]
        if not _plain_text(branch, 250):
            return Refused("bad_data")
        if not isinstance(sha, str) or not SHA.match(sha):
            return Refused("bad_sha")
        data = {"branch": branch, "sha": sha}
    elif kind in ("ci_running", "ci_passed", "ci_failed"):
        if not _exactly(d, ["sha"]):
            return Refused("bad_data")
        if not isinstance(d["sha"], str) or not SHA.match(d["sha"]):
            return Refused("bad_sha")
        data = {"sha": d["sha"]}
    elif kind == "gate_failed":
        if not _exactly(d, ["gate"]) or not _plain_text(d["gate"], 200):
            return Refused("bad_data")
        data = {"gate": d["gate"]}
    elif kind == "looping":
        tool, n = d.get("tool"), safe_int(d.get("count"))
        if (
            not _exactly(d, ["tool", "count"])
            or not isinstance(tool, str)
            or not TOOL_NAME.match(tool)
        ):
            return Refused("bad_data")
        if n is None or n < 1:
            return Refused("bad_data")
        data = {"tool": tool, "count": n}
    else:  # pr_opened
        url, number = d.get("url"), safe_int(d.get("number"))
        if (
            not _exactly(d, ["number", "url"])
            or not isinstance(url, str)
            or len(url) > 500
        ):
            return Refused("bad_data")
        if number is None or number < 1:
            return Refused("bad_data")
        prs = pull_requests_of(repository, url)
        if not prs or prs[0]["number"] != number or prs[0]["url"] != url:
            return Refused("foreign_repository")
        data = {"number": number, "url": url}
    message = describe_milestone(kind, data)
    if CREDENTIAL.search(message) or CREDENTIAL.search(
        json.dumps(data, ensure_ascii=False)
    ):
        return Refused("credential_like")
    return CheckedMilestone(
        {"attempt": attempt, "message": message, "kind": kind, "data": data},
        json.dumps([task_id, attempt, kind, sorted(data.items())]),
    )


class MilestoneRelay(PollingRelay):
    """Reads the container's milestone file and posts each valid record once.

    Network errors, 408/425/429 (the API takes one note per kind per 10 s) and 5xx keep
    the record and back off. A lost claim (409 stale_attempt, not_assignee, not_claimed)
    or 401 stops the relay; any other refusal drops that record.
    """

    name = "milestone"

    def __init__(
        self,
        file: Path | str,
        task_id: str,
        attempt: int,
        repository: str | None,
        post: Callable[[MilestoneBody], Awaitable[object]],
        *,
        already_posted: Callable[[MilestoneBody], bool] | None = None,
        on_posted: Callable[[MilestoneBody], None] | None = None,
        now: Clock | None = None,
    ) -> None:
        super().__init__(task_id, now)
        self.attempt = attempt
        self.repository = repository
        self._post = post
        self._already_posted = already_posted
        self._on_posted = on_posted
        self._reader = FencedReader(file)
        self._pending: deque[CheckedMilestone] = deque()
        self._seen: dict[
            str, None
        ] = {}  # insertion-ordered; the oldest leaves at SEEN_MAX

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
                "Milestone relay file is not a plain file; relay stopped (%s, %s)",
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
            checked = check_milestone_record(
                rec, self.task_id, self.attempt, self.repository
            )
            if isinstance(checked, Refused):
                if checked.why != "other_task":
                    self._drop(checked.why)
                continue
            if checked.key in self._seen:
                continue
            self._seen[checked.key] = None
            if len(self._seen) > SEEN_MAX:
                del self._seen[next(iter(self._seen))]
            if len(self._pending) >= PENDING_MAX:
                self._pending.popleft()
            self._pending.append(checked)

    async def _post_pending(self) -> None:
        while self._pending and self.backoff.ready(self.now()):
            item = self._pending[0]
            if self._already_posted and self._already_posted(item.body):
                self._pending.popleft()
                continue
            try:
                await self._post(item.body)
            except Exception as err:
                status, code = error_status(err), error_code(err)
                if status == 401:
                    self.stopped = True
                    return
                if is_claim_lost(status, code):
                    self.stopped = True
                    self._pending.clear()
                    log.warning(
                        "Argus refuses milestones (claim lost); relay stopped (%s, %s)",
                        self.task_id,
                        code,
                    )
                    return
                if is_permanent(status):
                    self._pending.popleft()
                    self._drop(f"http_{status}")
                    continue
                self.backoff.fail(self.now())
                return
            self._pending.popleft()
            if self._on_posted:
                self._on_posted(item.body)
            self._posted += 1
            self.backoff.ok()

    async def _cycle(self) -> None:
        await self._read_new()
        await self._post_pending()
