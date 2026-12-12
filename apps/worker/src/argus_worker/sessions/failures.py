"""Failure derivation from engine output, ported from the NanoClaw channel.

Sources: `integrations/nanoclaw/overlays/claude-rate-limit.ts`,
`overlays/codex-usage-limit.ts` and `transcripts-derive.ts`, plus the delegate
auth-rejection tests in `packages/worker-tools/engines/argus-delegate.mjs`. The
recorded fixtures under `packages/worker-tools/fixtures/transcripts/` are the shared
expected values. Quota text is classified by `argus_core.quota`.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from argus_core.quota import (
    QuotaHit,
    auth_expired_output,
    classify_quota,
    sanitize_notice,
)

CLAUDE_LIMIT_LINE = re.compile(
    r"You(?:'|\u2019)ve hit your (session|usage|weekly) limit · resets .+"
)
CLAUDE_RATE_LIMITED = "Rate limit reached"
CLAUDE_AUTH_FAILED = "authentication_failed"
_CLAUDE_CLOCK = re.compile(
    r"· resets (\d{1,2})(?::(\d{2}))?\s*([ap])m \(UTC\)$", re.IGNORECASE
)

_NOTICE_PREFIX = re.compile(
    r"^(?:(?:codex |claude )?error:\s*|turn failed:\s*|reconnecting\.{3}\s*\d+/\d+:\s*)",
    re.IGNORECASE,
)
_STRUCTURED_QUOTA_CODES = frozenset(
    {
        "usagelimitexceeded",
        "usage_limit_exceeded",
        "usage_limit_reached",
        "insufficient_quota",
    }
)
_LIMIT_TEXT = re.compile(
    r"^(?:usage_limit_(?:reached|exceeded)|usagelimitexceeded|insufficient_quota"
    r"|you(?:'|\u2019)ve (?:hit|reached) your usage limit"
    r"|you have (?:hit|reached) your usage limit|you exceeded your current quota)\b",
    re.IGNORECASE,
)
_RESET_WORDS = re.compile(
    r"\btry again at ([^\n]{3,60}?)\s*(?:\.(?:\s|$)|$)", re.IGNORECASE
)
_RESETS_PAREN = re.compile(r"\(resets ([^()]{1,64})\)", re.IGNORECASE)
_NOTICE_MAX = 300


def json_objects(text: str) -> list[dict[str, Any]]:
    """Every JSON object in an engine's output: whole JSON (or array) first, else JSONL."""
    trimmed = text.strip()
    if not trimmed:
        return []
    try:
        whole = json.loads(trimmed)
        if isinstance(whole, dict):
            return [whole]
        if isinstance(whole, list):
            return [o for o in whole if isinstance(o, dict)]
    except ValueError:
        pass
    out: list[dict[str, Any]] = []
    for line in trimmed.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _last(events: list[dict[str, Any]], pred: Any) -> dict[str, Any] | None:
    return next((e for e in reversed(events) if pred(e)), None)


@dataclass(frozen=True)
class ClaudeOutcome:
    is_error: bool | None
    subtype: str | None
    terminal_reason: str | None
    result_text: str | None
    session_id: str | None
    rate_limit_error: str | None
    rate_limit_failure: dict[str, str] | None
    auth_expired_error: str | None
    auth_expired_failure: dict[str, str] | None


def claude_rate_limit_error(result: str | None, sdk_rate_limited: bool) -> str | None:
    line = (result or "").strip()
    if CLAUDE_LIMIT_LINE.fullmatch(line):
        return line
    return CLAUDE_RATE_LIMITED if sdk_rate_limited else None


def claude_rate_limit_failure(
    error: str | None, now: datetime
) -> dict[str, str] | None:
    if error == CLAUDE_RATE_LIMITED:
        return {"provider": "claude", "kind": "rate_limit"}
    if not error or not CLAUDE_LIMIT_LINE.fullmatch(error):
        return None
    failure = {"provider": "claude", "kind": "rate_limit"}
    resets_at = _utc_clock_reset(error, now)
    if resets_at:
        failure["resets_at"] = resets_at
    return failure


def _utc_clock_reset(line: str, now: datetime) -> str | None:
    """`resets 2am (UTC)`: the next such UTC time strictly after `now`."""
    clock = _CLAUDE_CLOCK.search(line)
    if not clock:
        return None
    hour12, minute = int(clock[1]), int(clock[2] or 0)
    if not 1 <= hour12 <= 12 or minute > 59:
        return None
    hour = hour12 % 12 + (12 if clock[3].lower() == "p" else 0)
    now = now.astimezone(UTC)
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at <= now:
        at += timedelta(days=1)
    return at.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def derive_claude(events: list[dict[str, Any]], now: datetime) -> ClaudeOutcome:
    def sdk_error(name: str) -> bool:
        return any(
            e.get("type") == "assistant" and e.get("error") == name for e in events
        )

    result = _last(events, lambda e: e.get("type") == "result")
    failed = bool(result and result.get("is_error") is True)
    auth_error = (
        CLAUDE_AUTH_FAILED if failed and sdk_error(CLAUDE_AUTH_FAILED) else None
    )
    rate_error = (
        claude_rate_limit_error((result or {}).get("result"), sdk_error("rate_limit"))
        if failed
        else None
    )
    init = _last(
        events, lambda e: e.get("type") == "system" and e.get("subtype") == "init"
    )
    text = (result or {}).get("result")
    return ClaudeOutcome(
        is_error=(result or {}).get("is_error"),
        subtype=(result or {}).get("subtype"),
        terminal_reason=(result or {}).get("terminal_reason"),
        result_text=text if isinstance(text, str) else None,
        session_id=(result or {}).get("session_id") or (init or {}).get("session_id"),
        rate_limit_error=rate_error,
        rate_limit_failure=claude_rate_limit_failure(rate_error, now),
        auth_expired_error=auth_error,
        auth_expired_failure=(
            {"provider": "claude", "kind": "auth_expired"} if auth_error else None
        ),
    )


def _one_line(text: str) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = re.sub(
        r"\b(?:bearer\s+|sk-|eyJ)[A-Za-z0-9._~+/=-]{8,}",
        "[redacted]",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"(https?://[^\s?#)]+)[?#][^\s)]*", r"\1", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def _unwrap_structured(body: str) -> tuple[str, bool]:
    if not body.startswith("{"):
        return body, False
    try:
        doc = json.loads(body)
    except ValueError:
        return body, False
    if not isinstance(doc, dict):
        return body, False
    fields = doc["error"] if isinstance(doc.get("error"), dict) else doc
    message = fields.get("message")
    message = message if isinstance(message, str) else None
    for key in ("codexErrorInfo", "code", "type"):
        value = fields.get(key)
        if isinstance(value, str) and value.lower() in _STRUCTURED_QUOTA_CODES:
            return (f"{value}: {message}" if message is not None else value), True
    return (message if message is not None else body), False


def codex_usage_limit_failure(error: str | None) -> dict[str, str] | None:
    if not error:
        return None
    stripped = _NOTICE_PREFIX.sub("", error).strip()
    unwrapped, structured = _unwrap_structured(stripped)
    candidate = _NOTICE_PREFIX.sub("", unwrapped).strip()
    if not structured and not _LIMIT_TEXT.match(candidate):
        return None
    flat = re.sub(r"[\r\n]+", " ", unwrapped or error).strip()
    hits = [
        m for m in (_RESETS_PAREN.search(flat), _RESET_WORDS.search(flat)) if m and m[1]
    ]
    capture = min(hits, key=lambda m: m.start())[1] if hits else None
    notice = _one_line(unwrapped or error)[:_NOTICE_MAX]
    failure = {"provider": "codex", "kind": "rate_limit"}
    if notice:
        failure["notice"] = notice
    if capture:
        failure["reset_text"] = _one_line(capture)
    return failure


@dataclass(frozen=True)
class CodexOutcome:
    thread_id: str | None
    turn_failed: bool
    error: str | None
    usage_limit_failure: dict[str, str] | None
    usage: dict[str, Any] | None
    last_message: str | None


def derive_codex(events: list[dict[str, Any]]) -> CodexOutcome:
    failed = _last(events, lambda e: e.get("type") == "turn.failed")
    completed = _last(
        events,
        lambda e: e.get("type") == "turn.completed" and e.get("usage") is not None,
    )
    error = ((failed or {}).get("error") or {}).get("message")
    started = _last(events, lambda e: e.get("type") == "thread.started")
    message = _last(
        events,
        lambda e: (
            e.get("type") == "item.completed"
            and (e.get("item") or {}).get("type") == "agent_message"
        ),
    )
    text = ((message or {}).get("item") or {}).get("text")
    return CodexOutcome(
        thread_id=(started or {}).get("thread_id"),
        turn_failed=failed is not None,
        error=error if isinstance(error, str) else None,
        usage_limit_failure=codex_usage_limit_failure(error),
        usage=(completed or {}).get("usage"),
        last_message=text if isinstance(text, str) else None,
    )


_FAIL_CMD_EXCERPT_MAX = 500
_FAIL_MESSAGE_EXCERPT_MAX = 500
_FAIL_REPORT_MAX = 2000


def _last_failed_command(events: list[dict[str, Any]]) -> str | None:
    """The last completed `command_execution` item with a non-zero exit, redacted."""
    for event in reversed(events):
        if event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "command_execution":
            continue
        code = item.get("exit_code")
        if not isinstance(code, int) or code == 0:
            continue
        cmd = item.get("command")
        label = cmd if isinstance(cmd, str) and cmd else "command"
        out = _one_line(str(item.get("aggregated_output") or ""))[
            :_FAIL_CMD_EXCERPT_MAX
        ]
        if out:
            return f"{_one_line(label)[:200]} (exit {code}): {out}"
        return f"{_one_line(label)[:200]} (exit {code})"
    return None


def codex_turn_failure_text(
    outcome: CodexOutcome,
    events: list[dict[str, Any]],
    *,
    stderr: str = "",
    exit_code: int = 1,
) -> str:
    """Bounded fail text: last assistant message, failing command output, then turn error."""
    parts: list[str] = []
    if outcome.last_message:
        msg = _one_line(outcome.last_message)[:_FAIL_MESSAGE_EXCERPT_MAX]
        if msg:
            parts.append(f"Last assistant message: {msg}")
    if cmd := _last_failed_command(events):
        parts.append(f"Failing command: {cmd}")
    base = outcome.error or _one_line(stderr) or f"codex exited with code {exit_code}"
    parts.append(_one_line(base)[:_NOTICE_MAX])
    return "; ".join(parts)[:_FAIL_REPORT_MAX]


def quota_hit(notice: str, provider: str, now: datetime) -> QuotaHit | None:
    """The shared classification of a failure notice (quota or expired login)."""
    return classify_quota(notice, provider, now)


def claude_quota(outcome: ClaudeOutcome, now: datetime) -> QuotaHit | None:
    """The quota hit of a failed Claude turn: the shared classifier on the provider's
    line first, else the structured `rate_limit` failure's own reset."""
    failure = outcome.rate_limit_failure
    if failure is None or outcome.rate_limit_error is None:
        return None
    hit = classify_quota(outcome.rate_limit_error, "anthropic", now)
    if hit is not None:
        return hit
    until = (
        datetime.fromisoformat(failure["resets_at"].replace("Z", "+00:00"))
        if "resets_at" in failure
        else None
    )
    return QuotaHit(
        reason=sanitize_notice(outcome.rate_limit_error),
        until=until,
        reset_status="stated" if until else "absent",
    )


def codex_quota(outcome: CodexOutcome, now: datetime) -> QuotaHit | None:
    failure = outcome.usage_limit_failure
    if failure is None:
        if not outcome.error:
            return None
        hit = classify_quota(outcome.error, "openai", now)
        if hit is not None:
            return hit
        if auth_expired_output(outcome.error) is not None:
            return QuotaHit(sanitize_notice(outcome.error), None, "auth_expired")
        return None
    notice = failure.get("notice") or outcome.error or "usage limit reached"
    hit = classify_quota(notice, "openai", now)
    if hit is not None:
        return hit
    return QuotaHit(
        reason=sanitize_notice(notice),
        until=None,
        reset_status="ambiguous" if failure.get("reset_text") else "absent",
        reset_text=failure.get("reset_text"),
    )


_AGY_LINE_AUTH = (
    re.compile(
        r"^error:\s*Eligibility check failed:\s*UNAUTHENTICATED\s*\(code 401\)", re.I
    ),
    re.compile(
        r"^error:.*\bError (?:401|403)\b.*(?:API key not valid|UNAUTHENTICATED|PERMISSION_DENIED)",
        re.I,
    ),
)
_AGY_RESULT_AUTH = (
    re.compile(
        r"(?:Eligibility check failed:\s*)?UNAUTHENTICATED\s*\(code 401\)", re.I
    ),
    re.compile(
        r"\bError (?:401|403)\b.*(?:API key not valid|UNAUTHENTICATED|PERMISSION_DENIED)",
        re.I,
    ),
)
_AGY_AUTH_MESSAGE = re.compile(
    r"^⚠\uFE0F?\s*(?:\[[^\]]*\]\s*)?UNAUTHENTICATED\b"
    r"[\s\S]*?(?:invalid authentication credentials|Expected OAuth 2 access token)"
)
STRUCTURED_AGY_AUTH_REASON = (
    "Antigravity (agy) rejected the Google credential and the refreshed one"
)


def is_agy_auth_message(message: object) -> bool:
    """Whether an `agy` final response text is actually its short 401 warning."""
    if not isinstance(message, str):
        return False
    text = message.strip()
    return len(text) <= 800 and bool(_AGY_AUTH_MESSAGE.search(text))


_AGY_QUOTA_MESSAGE = re.compile(r"^individual quota reached(?:[.!]|$)", re.I)
_UNDELIVERED_OPEN = re.compile(r"^\s*<undelivered_(?:text|message)\b[^>]*>", re.I)
_UNDELIVERED_CLOSE = re.compile(r"</undelivered_(?:text|message)>\s*$", re.I)


def agy_quota_notice(message: object) -> str | None:
    """The notice when an `agy` response text is wholly its short single-line quota
    notice ("Individual quota reached. ... Resets in 74h28m41s."), else None. Like
    `is_agy_auth_message` the whole message must be the notice, so a model talking
    about quotas never matches."""
    if not isinstance(message, str) or len(message.strip()) > 600:
        return None
    text = _UNDELIVERED_CLOSE.sub("", _UNDELIVERED_OPEN.sub("", message.strip()))
    text = text.strip()
    if "\n" in text or not _AGY_QUOTA_MESSAGE.search(text):
        return None
    return text


def agy_stream_quota_notice(events: list[dict]) -> str | None:
    """The quota notice an `agy` stream emitted as an `agent_response` step."""
    for event in events:
        step = event.get("step_update")
        if not isinstance(step, dict) or step.get("step_type") != "agent_response":
            continue
        notice = agy_quota_notice(step.get("text_delta"))
        if notice is not None:
            return notice
    return None


def _agy_error_line(line: str) -> bool:
    try:
        err = json.loads(line.removeprefix("AGY_ERROR:").strip())
    except ValueError:
        return False
    return isinstance(err, dict) and (
        err.get("status") == "UNAUTHENTICATED" or err.get("error_code") in (401, 403)
    )


def agy_auth_rejected(text: str) -> bool:
    """Did Antigravity reject its credential? Structured `AGY_ERROR` lines,
    `result.error` lines, or a short `UNAUTHENTICATED` response notice only; free
    text never counts (`agyAuthRejected`)."""
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("AGY_ERROR:"):
            if _agy_error_line(line):
                return True
            continue
        if any(p.search(line) for p in _AGY_LINE_AUTH):
            return True
        if line.startswith("{"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            result = ev.get("result") if isinstance(ev, dict) else None
            if (
                isinstance(ev, dict)
                and ev.get("event") == "result"
                and isinstance(result, dict)
            ):
                if result.get("status") == "SUCCESS" and is_agy_auth_message(
                    result.get("response")
                ):
                    return True
                msg = result.get("error") if result.get("status") == "ERROR" else ""
                if isinstance(msg, str) and any(
                    p.search(msg) for p in _AGY_RESULT_AUTH
                ):
                    return True
    return False


MUSE_AUTH_REJECTED = (
    "authentication failed: your API key from META_API_KEY was rejected"
)


def muse_auth_rejected(output: str) -> bool:
    return MUSE_AUTH_REJECTED in output


_HTTP_AUTH = re.compile(
    r"\b(?:401|403)\b.{0,80}\b(?:unauthori[sz]ed|forbidden)\b"
    r"|\b(?:not logged in|authentication required|proxy_credential_expired|proxy_credential_unavailable)\b",
    re.I,
)


def auth_rejected_text(text: str) -> bool:
    """An engine's own output says the provider refused the credential (401/403, not
    logged in, an expired login). Only for text the CLI wrote, never the model's."""
    return auth_expired_output(text) is not None or bool(_HTTP_AUTH.search(text))
