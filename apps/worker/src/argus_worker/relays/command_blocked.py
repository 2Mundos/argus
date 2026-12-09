"""Host-side relay of command guard denials (command guard spec 3).

The guard hook (`engines/command_guard.py`) only prints a deny decision, and holds no
network or state. Claude Code records that decision in the session transcript as a Bash
`tool_result` with `is_error` whose text is the fixed block message; the matching
`tool_use` holds the command. This relay tails the transcripts the attempt wrote and
posts each denial once to `POST /api/tasks/{id}/command-blocked` with the host's token.

The transcript is untrusted input (a command can print the block message): the rule is
taken from the closed table below, never from free text, and the server takes the reason
from its own table, redacts and cuts the command again, and caps the events an attempt
may record. A denial is informational and never changes the attempt.
"""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._common import (
    PollingRelay,
    error_code,
    error_status,
    is_claim_lost,
    is_permanent,
    log,
    parse_instant_ms,
)

# Rule id -> reason, as the hook prints it. Keep equal to `REASONS` in
# `engines/command_guard.py`.
COMMAND_GUARD_REASONS: dict[str, str] = {
    "commit_identity_env": "do not set the git author or committer identity through GIT_AUTHOR_* or GIT_COMMITTER_* variables; worker commits use the configured project identity",
    "commit_identity_config": "do not override the git author or committer identity with an identity config key (-c, --config-env or git config); worker commits use the configured project identity",
    "commit_author_flag": "do not pass --author to git commit; worker commits use the configured project identity",
    "hooks_path_override": "do not override core.hooksPath on the command line; worker commits use the workspace hook directory",
    "commit_no_verify": "do not skip the commit-msg hook with --no-verify or -n; the attribution rules must apply",
    "commit_coauthor_trailer": "a commit message must not contain a Co-Authored-By or other co-author attribution trailer (remove the trailer; git author and committer is enough)",
    "rm_root": "recursive deletion of /, ~, $HOME, /home/* or /root",
    "no_preserve_root": "--no-preserve-root disables the safety check of rm",
    "mkfs": "creating a filesystem destroys the data on the device",
    "dd_device": "writing to a block device overwrites a disk",
    "device_redirect": "redirecting output to a block device overwrites a disk",
    "fork_bomb": "a fork bomb exhausts the machine",
    "kubeconfig_secret": "the task's kubeconfig holds a credential: use it only through kubectl --kubeconfig, never print, copy or decode it",
}

PREFIX = "Blocked by Argus command guard: "
SUFFIX = ". Do not retry or work around this block."
# Claude Code (2.1.296, live probe) writes a hook denial into the transcript inside this.
HOOK_ERROR = ("<tool_use_error>PreToolUse:Bash hook error: ", "</tool_use_error>")
COMMAND_MAX = 16_000  # the server accepts this much and cuts to 200 after redacting
READ_MAX = 4 * 1024 * 1024  # per file per poll
PENDING_MAX = 500  # tool_use commands remembered
QUEUE_MAX = 50
TOOL_USE_ID_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-"
)

CommandBlockedBody = dict[str, Any]


def _valid_tool_use_id(value: str) -> bool:
    return 1 <= len(value) <= 200 and all(c in TOOL_USE_ID_CHARS for c in value)


def rule_of_block_text(text: str) -> str | None:
    """The rule id of a guard block message, bare or in Claude Code's hook-error
    wrapper."""
    start, end_tag = HOOK_ERROR
    if text.startswith(start) and text.endswith(end_tag):
        text = text[len(start) : len(text) - len(end_tag)]
    if not text.startswith(PREFIX):
        return None
    rest = text[len(PREFIX) :]
    end = rest.find(SUFFIX)
    if end < 0:
        return None
    # The reason ends the text, or is followed by " (<element>)" and an optional
    # "also present" clause; the rule is only ever the table entry the text starts with.
    tail = rest[:end]
    for rule, reason in COMMAND_GUARD_REASONS.items():
        if tail == reason or tail.startswith(f"{reason} ("):
            return rule
    return None


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        c["text"]
        for c in content
        if isinstance(c, dict)
        and c.get("type") == "text"
        and isinstance(c.get("text"), str)
    )


def read_transcript_line(
    line: str,
    commands: dict[str, str],
    task_attempt: int,
    since_ms: float,
) -> CommandBlockedBody | None:
    """Read one transcript line. A Bash `tool_use` is remembered in `commands` by its
    id; a guard-denied `tool_result` yields a body, once the command is known. Records
    older than `since_ms` (a resumed session's earlier turns) are ignored."""
    if "tool_use" not in line and "tool_result" not in line:
        return None
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict):
        return None
    message = rec.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), list):
        return None
    stamp = rec.get("timestamp")
    at = parse_instant_ms(stamp) if isinstance(stamp, str) else None
    if at is None or not at >= since_ms:
        return None
    for block in message["content"]:
        if not isinstance(block, dict):
            continue
        block_id = block.get("id")
        if block_id is None:
            block_id = block.get("tool_use_id")
        if not isinstance(block_id, str):
            continue
        tool_input = block.get("input")
        if (
            rec.get("type") == "assistant"
            and block.get("type") == "tool_use"
            and block.get("name") == "Bash"
            and isinstance(tool_input, dict)
            and isinstance(tool_input.get("command"), str)
        ):
            if len(commands) >= PENDING_MAX:
                del commands[next(iter(commands))]
            commands[block_id] = tool_input["command"][:COMMAND_MAX]
        elif (
            rec.get("type") == "user"
            and block.get("type") == "tool_result"
            and block.get("is_error") is True
            and _valid_tool_use_id(block_id)
        ):
            rule = rule_of_block_text(_result_text(block.get("content")))
            command = commands.get(block_id)
            if rule and command is not None:
                return {
                    "attempt": task_attempt,
                    "tool_use_id": block_id,
                    "rule": rule,
                    "command": command,
                }
    return None


@dataclass(frozen=True)
class TranscriptHit:
    id: str
    path: Path
    size: int
    mtime_ms: float


def transcripts(projects_dir: Path | str, since_ms: float = 0) -> list[TranscriptHit]:
    """The session transcripts under `<projects_dir>/<project>/<session id>.jsonl`."""
    found: list[TranscriptHit] = []
    try:
        projects = sorted(os.listdir(projects_dir))
    except OSError:
        return found
    for project in projects:
        try:
            files = sorted(
                f
                for f in os.listdir(Path(projects_dir) / project)
                if f.endswith(".jsonl")
            )
        except OSError:
            continue
        for name in files:
            path = Path(projects_dir) / project / name
            try:
                info = path.stat()
            except OSError:
                continue
            mtime_ms = info.st_mtime * 1000
            if path.is_file() and info.st_size > 0 and mtime_ms >= since_ms:
                found.append(
                    TranscriptHit(name[: -len(".jsonl")], path, info.st_size, mtime_ms)
                )
    return found


class CommandBlockedRelay(PollingRelay):
    """Tails the transcripts written since `since()` and posts each denial once.

    401 and a lost claim (409 `stale_attempt` / `not_assignee` / `not_claimed`) stop it;
    a 4xx that cannot succeed drops that denial; a network error, 429 or 5xx keeps it
    for the next poll. Only status and code are logged, never the command.
    """

    name = "command-blocked"

    def __init__(
        self,
        projects_dir: Callable[[], Awaitable[Path | str | None]],
        since: Callable[[], float],
        task_id: str,
        attempt: int,
        post: Callable[[CommandBlockedBody], Awaitable[object]],
    ) -> None:
        super().__init__(task_id)
        self.attempt = attempt
        self._projects_dir = projects_dir
        self._since = since
        self._post = post
        self._offsets: dict[Path, int] = {}
        self._commands: dict[str, str] = {}
        self._seen: set[str] = set()  # tool_use ids queued or posted
        self._queue: list[CommandBlockedBody] = []

    @property
    def pending(self) -> int:
        return len(self._queue)

    def _scan(self, file: TranscriptHit) -> None:
        start = self._offsets.get(file.path, 0)
        if file.size <= start:
            return
        with file.path.open("rb") as handle:
            handle.seek(start)
            chunk = handle.read(min(file.size - start, READ_MAX))
        end = chunk.rfind(b"\n") + 1  # only whole lines; the tail is read next poll
        if end == 0:
            return
        self._offsets[file.path] = start + end
        for line in chunk[:end].decode("utf-8", errors="replace").split("\n"):
            body = read_transcript_line(
                line, self._commands, self.attempt, self._since()
            )
            if (
                body
                and body["tool_use_id"] not in self._seen
                and len(self._queue) < QUEUE_MAX
            ):
                self._seen.add(body["tool_use_id"])
                self._queue.append(body)

    async def _flush(self) -> None:
        while self._queue and not self.stopped:
            body = self._queue[0]
            try:
                await self._post(body)
                self._queue.pop(0)
            except Exception as err:
                status, code = error_status(err), error_code(err)
                if status == 401 or is_claim_lost(status, code):
                    self.stopped = True
                    log.warning(
                        "Argus refuses command guard reports; relay stopped (%s, %s)",
                        self.task_id,
                        code,
                    )
                elif is_permanent(status):
                    self._queue.pop(0)  # 413 / 422: this denial can never be accepted
                    log.warning(
                        "Argus rejected a command guard report; dropped (%s, %s %s)",
                        self.task_id,
                        status,
                        code,
                    )
                else:
                    return  # retry on the next poll

    async def _cycle(self) -> None:
        directory = await self._projects_dir()
        if directory:
            hits = await asyncio.to_thread(transcripts, directory, self._since())
            for file in hits:
                await asyncio.to_thread(self._scan, file)
        await self._flush()
