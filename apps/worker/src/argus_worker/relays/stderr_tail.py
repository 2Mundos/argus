"""The session stderr tail (worker-lifecycle.spec.md 3.12.1): the redacted last bytes of a
session container's merged stdout+stderr, stored as the attempt-level `stderr-tail`
artifact. Every cap here counts UTF-8 bytes and cuts at a code-point boundary.
"""

import asyncio
import contextlib
import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_core.quota import classify_quota, reset_of, sanitize_notice
from argus_core.tasks import STDERR_TAIL_ARTIFACT

from ._common import parse_instant_ms, safe_int

STDERR_TAIL_MAX_BYTES = 16 * 1024  # the in-memory tail, and the artifact
STDERR_TAIL_INLINE_BYTES = (
    2 * 1024
)  # a task error with a tail excerpt, pointer included
STDERR_TAIL_REDACTION_VERSION = (
    "1"  # bump when redact_session_tail changes what it scrubs
)
STDERR_TAIL_POINTER = f" (full tail: artifact {STDERR_TAIL_ARTIFACT})"
SESSION_LOG_TAIL_LINES = 200  # `docker logs --tail`: lines read per container

# ASCII word boundaries, as the credential patterns expect: a secret right after a
# non-ASCII letter is still a secret.
_USERINFO = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s/?#@]*@", re.IGNORECASE | re.ASCII)
_PROXY = re.compile(
    r"\b((?:https?|all|no)_proxy\s*[=:]\s*)\S+", re.IGNORECASE | re.ASCII
)
_TOKEN = re.compile(
    r"\b(?:bearer\s+|sk-|eyJ|ghp_|github_pat_)[A-Za-z0-9._~+/=-]{8,}",
    re.IGNORECASE | re.ASCII,
)
_ASSIGNED = re.compile(
    r"""((?:token|secret|password|passwd|pwd|api[_-]?key)["']?\s*[:=]\s*["']?)[^\s"',;]+""",
    re.IGNORECASE | re.ASCII,
)
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def redact_session_tail(text: str) -> str:
    """Best-effort credential scrub for fail-error log excerpts (stall visibility)."""
    # A URL's userinfo (OneCLI's session proxy URL carries its agent token) and proxy variables.
    text = _USERINFO.sub(r"\g<1>[redacted]@", text)
    text = _PROXY.sub(r"\g<1>[redacted]", text)
    text = _TOKEN.sub("[redacted]", text)
    return _ASSIGNED.sub(r"\g<1>[redacted]", text)


def _encode(text: str) -> bytes:
    # A lone surrogate is encoded as U+FFFD, as the TypeScript worker's encoder does.
    return _LONE_SURROGATE.sub("�", text).encode("utf-8")


def _is_continuation(b: int) -> bool:
    return (b & 0xC0) == 0x80


def utf8_bytes(text: str) -> int:
    return len(_encode(text))


@dataclass(frozen=True)
class BoundedTail:
    text: str
    bytes: int
    truncated: bool


def bound_tail(text: str, max_bytes: int) -> BoundedTail:
    """The last at most `max_bytes` UTF-8 bytes of `text`, starting at a code point:
    leading continuation bytes of a cut character are dropped, so the result is valid."""
    buf = _encode(text)
    if len(buf) <= max_bytes:
        return BoundedTail(buf.decode("utf-8"), len(buf), False)
    start = len(buf) - max(0, max_bytes)
    while start < len(buf) and _is_continuation(buf[start]):
        start += 1
    return BoundedTail(buf[start:].decode("utf-8"), len(buf) - start, True)


def bound_head(text: str, max_bytes: int) -> str:
    """The first at most `max_bytes` UTF-8 bytes of `text`, ending before a cut character."""
    buf = _encode(text)
    if len(buf) <= max_bytes:
        return buf.decode("utf-8")
    end = max(0, max_bytes)
    while end > 0 and _is_continuation(buf[end]):
        end -= 1
    return buf[:end].decode("utf-8")


def inline_excerpt(
    head: str, tail: str, suffix: str, max_bytes: int = STDERR_TAIL_INLINE_BYTES
) -> str:
    """`head` + the end of `tail` + `suffix`, within `max_bytes` in total (the tail gives way)."""
    budget = max_bytes - utf8_bytes(head) - utf8_bytes(suffix)
    if budget <= 0:
        return bound_head(head, max_bytes)
    return f"{head}{bound_tail(tail, budget).text}{suffix}"


@dataclass
class SessionEvidence:
    """What the runtime read of a session container, which may already be gone."""

    exit_code: int | None
    log_tail: str = ""
    """Redacted, then capped to STDERR_TAIL_MAX_BYTES."""
    truncated: bool = False
    """Bytes were cut from the front of the redacted text."""
    complete: bool = False
    """See SessionTail.complete; False means not known to be complete."""
    oom_killed: bool | None = None
    """`State.OOMKilled` from `docker inspect`; None when not read. Never from the logs."""
    container: str | None = None
    """The inspected container's name (without the leading "/"); None when not read."""


def is_oom_kill(evidence: SessionEvidence, container: str) -> bool:
    """True only for the kernel OOM kill of `container` (failure classes 3.2.1)."""
    return (
        evidence.oom_killed is True
        and evidence.exit_code == 137
        and evidence.container == container
    )


@dataclass(frozen=True)
class SessionTail:
    """The tail as stored in the `stderr-tail` artifact."""

    text: str
    bytes: int
    truncated: bool
    complete: bool
    """True only when the tail holds everything the container wrote: `docker logs` was read
    without error, returned fewer lines than its `--tail` limit (so nothing older was left
    out), and the byte cap cut nothing. False whenever that is not known."""


def session_tail(evidence: SessionEvidence) -> SessionTail:
    """Redact (again: a tail from a hook may not be) and cap; never trusts a hook's cap."""
    bounded = bound_tail(redact_session_tail(evidence.log_tail), STDERR_TAIL_MAX_BYTES)
    truncated = bounded.truncated or evidence.truncated
    return SessionTail(
        bounded.text, bounded.bytes, truncated, evidence.complete and not truncated
    )


def stderr_tail_media_type(tail: SessionTail) -> str:
    """The artifact's media type: its metadata ride as media-type parameters."""
    return (
        f"text/plain; charset=utf-8; truncated={str(tail.truncated).lower()}"
        f"; complete={str(tail.complete).lower()}; bytes={tail.bytes}"
        f"; redaction_version={STDERR_TAIL_REDACTION_VERSION}"
    )


DockerRun = Callable[[list[str]], Awaitable[tuple[str, str]]]
"""Runs the container CLI and returns (stdout, stderr), raising when it fails (`docker
logs` replays the container's stderr on stderr)."""


async def read_session_evidence(
    run: DockerRun, container_id: str, lines: int = SESSION_LOG_TAIL_LINES
) -> SessionEvidence:
    """Exit code and redacted, capped merged stdout+stderr tail of a container."""
    exit_code: int | None = None
    oom_killed: bool | None = None
    container: str | None = None
    with contextlib.suppress(Exception):  # the container may already be removed
        out, _ = await run(
            [
                "inspect",
                "--format",
                "{{.State.ExitCode}}|{{.State.Running}}|{{.State.OOMKilled}}|{{.Name}}",
                container_id,
            ]
        )
        code, running, oom, name = [*out.strip().split("|"), "", "", "", ""][:4]
        if running != "true" and code != "":
            m = re.match(r"\s*([+-]?\d+)", code)
            exit_code = int(m.group(1)) if m else None
        if oom in ("true", "false"):
            oom_killed = oom == "true"
        if name:
            container = name.removeprefix("/")
    try:
        stdout, stderr = await run(["logs", "--tail", str(lines), container_id])
    except Exception:
        return SessionEvidence(
            exit_code, "", False, False, oom_killed=oom_killed, container=container
        )
    # Docker's --tail counts lines across both streams; the stream order is lost.
    merged = "\n".join(s for s in (stdout.rstrip(), stderr.rstrip()) if s)
    read = len(merged.split("\n")) if merged else 0
    # Redaction first: a secret cut by the cap would no longer match its pattern.
    tail = bound_tail(redact_session_tail(merged), STDERR_TAIL_MAX_BYTES)
    return SessionEvidence(
        exit_code,
        tail.text,
        tail.truncated,
        not tail.truncated and read < lines,
        oom_killed=oom_killed,
        container=container,
    )


@dataclass(frozen=True)
class ApiErrorFact:
    """The newest provider API error a Claude session recorded: structured fields only."""

    status: int
    type: str | None
    """The provider's error type token (e.g. `authentication_error`), when it names one."""


TRANSCRIPT_TAIL_BYTES = 64 * 1024  # read from the end of each transcript
_ERROR_TYPE = re.compile(r"[a-z][a-z_]{0,39}")


def _api_error_record(line: str, since_ms: float) -> tuple[float, ApiErrorFact] | None:
    if '"api_error"' not in line:
        return None
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if (
        not isinstance(rec, dict)
        or rec.get("type") != "system"
        or rec.get("subtype") != "api_error"
    ):
        return None
    stamp = rec.get("timestamp")
    at = parse_instant_ms(stamp) if isinstance(stamp, str) else None
    error = rec.get("error")
    error = error if isinstance(error, dict) else {}
    status = safe_int(error.get("status"))
    if at is None or at < since_ms or status is None:
        return None
    err_type: str | None = None
    message = error.get("message")
    if isinstance(message, str):
        try:
            inner = json.loads(message[max(message.find("{"), 0) :])
            t = inner.get("error", {}).get("type")
            if isinstance(t, str) and _ERROR_TYPE.fullmatch(t):
                err_type = t
        except (ValueError, AttributeError):
            pass
    return at, ApiErrorFact(status, err_type)


def _last_claude_api_error(projects_dir: Path, since_ms: float) -> ApiErrorFact | None:
    best: tuple[float, ApiErrorFact] | None = None
    try:
        projects = os.listdir(projects_dir)
    except OSError:
        return None
    for project in projects:
        directory = projects_dir / project
        try:
            files = [f for f in os.listdir(directory) if f.endswith(".jsonl")]
        except OSError:
            continue
        for name in files:
            try:
                full = directory / name
                info = full.stat()
                if info.st_mtime * 1000 < since_ms:
                    continue
                start = max(0, info.st_size - TRANSCRIPT_TAIL_BYTES)
                with full.open("rb") as f:
                    f.seek(start)
                    data = f.read(info.st_size - start)
            except OSError:
                continue
            for line in data.decode("utf-8", errors="replace").split("\n"):
                found = _api_error_record(line, since_ms)
                if found and (best is None or found[0] > best[0]):
                    best = found
    return best[1] if best else None


async def last_claude_api_error(
    projects_dir: Path | str, since_ms: float
) -> ApiErrorFact | None:
    """The newest `api_error` that a Claude transcript under `projects_dir` recorded at or
    after `since_ms`, or None. Only the HTTP status and the error type token are taken,
    never the message text, so no prompt or credential can leak."""
    return await asyncio.to_thread(_last_claude_api_error, Path(projects_dir), since_ms)


def describe_api_error(fact: ApiErrorFact) -> str:
    """One line for a reply or task error: `Claude API error 401 (authentication_error)`."""
    return f"Claude API error {fact.status}{f' ({fact.type})' if fact.type else ''}"


_LOG_LINE_LEAD = re.compile(r"^(?:\[[^\]]*\]\s*|\d{4}-\d\d-\d\d[T ]\S+\s+)+")
_NOTICE_PREFIX = re.compile(
    r"^(?:(?:codex |claude )?error:\s*|turn failed:\s*|reconnecting\.{3}\s*\d+\/\d+:\s*)",
    re.IGNORECASE,
)
_CODEX_AUTH_LINE = re.compile(
    r"^(?:unexpected status 401\b|workspace routing discovery unauthorized \(401\))",
    re.IGNORECASE,
)
_CODEX_AUTH_REJECTED = re.compile(
    r"could not parse your authentication token"
    r"|\bunauthorized_unknown\b"
    r"|workspace routing discovery unauthorized \(401\)",
    re.IGNORECASE,
)
_CODEX_ENVELOPE = re.compile(r'^\{\s*"error"\s*:|"codexErrorInfo"')
_AGY_QUOTA_LINE = re.compile(r"^individual quota reached(?:[.!]|$)", re.IGNORECASE)
_UNDELIVERED = re.compile(r"^<undelivered_(?:text|message)\b[^>]*>\s*", re.IGNORECASE)
_ANTHROPIC_LIMIT = re.compile(
    r"""Rate limit \[[^\]\n]*\](?: \(resets ([^)\n]+)\))?"""
    r"""|You(?:'|\u2019)ve hit your (?:session|usage|weekly) limit · (resets [^\n"]+)""",
    re.IGNORECASE,
)


def _iso_utc(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _quota_failure(
    code: str,
    reason: str,
    *,
    until: datetime | None = None,
    reset_status: str = "absent",
    reset_text: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "kind": "exhausted",
        "code": code,
        "reason": reason,
        "source": "log",
        "resetStatus": reset_status,
    }
    if until is not None:
        out["until"] = _iso_utc(until)
    if reset_text:
        out["resetText"] = reset_text
    return out


def describe_log_tail(log_tail: str, lines: int = 3, limit: int = 300) -> str | None:
    """The final non-empty lines of the redacted agent log, sanitized and bounded."""
    last = " | ".join(
        [line.strip() for line in log_tail.split("\n") if line.strip()][-lines:]
    )
    return sanitize_notice(last, limit) or None


def classify_log_tail(
    log_tail: str,
    account_provider: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Port of NanoClaw `classifyLogTail`: match only the held provider's own limit
    or auth-rejection line in the session log tail."""
    if account_provider == "openai":
        for line in reversed(log_tail.split("\n")):
            text = _LOG_LINE_LEAD.sub("", line.strip())
            envelope = text.startswith("{") and bool(_CODEX_ENVELOPE.search(text))
            if (
                not envelope
                and not _NOTICE_PREFIX.search(text)
                and not _CODEX_AUTH_LINE.search(text)
            ):
                continue
            hit = classify_quota(text, "openai", now)
            if hit is not None:
                return _quota_failure(
                    hit.code,
                    hit.reason,
                    until=hit.until,
                    reset_status=hit.reset_status,
                    reset_text=hit.reset_text,
                )
            if _CODEX_AUTH_REJECTED.search(text):
                return {
                    "kind": "auth_rejected",
                    "reason": sanitize_notice(text),
                    "source": "log",
                }
        return None
    if account_provider == "google":
        for line in reversed(log_tail.split("\n")):
            text = _UNDELIVERED.sub("", _LOG_LINE_LEAD.sub("", line.strip()))
            if not _AGY_QUOTA_LINE.search(text):
                continue
            hit = classify_quota(text, "google", now)
            if hit is not None:
                return _quota_failure(
                    hit.code,
                    hit.reason,
                    until=hit.until,
                    reset_status=hit.reset_status,
                    reset_text=hit.reset_text,
                )
        return None
    if account_provider != "anthropic":
        return None
    hits = list(_ANTHROPIC_LIMIT.finditer(log_tail))
    if not hits:
        return None
    last = hits[-1]
    raw_reset = last.group(2) or last.group(1)
    if raw_reset:
        body = raw_reset if last.group(2) else f"resets {raw_reset}"
        until, _, _ = reset_of(body, now)
        if until is not None:
            iso = _iso_utc(until)
            return _quota_failure(
                "quota_exhausted",
                f"Rate limit reached (resets {iso})",
                until=until,
                reset_status="stated",
            )
    return _quota_failure("quota_exhausted", "Rate limit reached")


def classify_generic_failure_tail(
    failure: dict[str, Any],
    tail_text: str,
    account_provider: str | None = None,
    api_error: ApiErrorFact | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Port of NanoClaw `classifyGenericFailureTail`: refine a placeholder failure with
    a provider limit line in the last 2 KiB, else the API error or last log lines."""
    quota = classify_log_tail(
        bound_tail(tail_text, STDERR_TAIL_INLINE_BYTES).text,
        account_provider,
        now,
    )
    if quota is not None:
        return quota
    cause = (
        describe_api_error(api_error)
        if api_error is not None
        else describe_log_tail(tail_text)
    )
    if not cause:
        return failure
    label = "api" if api_error is not None else "log"
    return {
        **failure,
        "reason": f"{failure['reason']} ({label}: {cause})"[:1000],
    }
