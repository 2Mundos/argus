"""Structured operational logging and context propagation (logging spec 3.1-3.6).

Standard library only plus `argus_core.redact`: one configuration path shared by
`apps/api` and `apps/worker`, UTC millisecond timestamps, `contextvars` binding,
formatter-level secret redaction, and lightweight phase spans.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import threading
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, TextIO

from argus_core.redact import redact

DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LOG_FORMAT = "text"
VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
VALID_LOG_FORMATS = ("text", "json")

CANONICAL_CONTEXT_KEYS = frozenset(
    {
        "req_id",
        "task_id",
        "attempt",
        "agent_id",
        "instance_id",
        "lease_id",
        "pool",
        "account_id",
        "provider",
        "loop",
        "tool",
    }
)

_MANAGED_LOGGERS = (
    "uvicorn",
    "uvicorn.access",
    "uvicorn.error",
    "argus",
    "argus_api",
    "argus_worker",
    "argus_core",
)

_NOISY_LOGGERS = (
    "httpx2",
    "aiosqlite",
    "urllib3",
    "watchfiles",
)

_RESERVED_JSON_KEYS = frozenset({"ts", "level", "logger", "msg", "exc"})
_NEEDS_QUOTE = re.compile(r'[\s="\'\r\n\t]')

_MAX_REDACTED_SECRETS = 256
_MIN_EXACT_SECRET_LEN = 8
_secrets_lock = threading.Lock()
_redacted_secrets: dict[str, int] = {}

_log_context: ContextVar[dict[str, str | int] | None] = ContextVar(
    "argus_log_context", default=None
)


def parse_log_level(raw: str | None, *, env_var: str = "ARGUS_LOG_LEVEL") -> str:
    """Parse and validate a log level setting. Empty/whitespace means default."""
    if raw is None or not raw.strip():
        return DEFAULT_LOG_LEVEL
    level = raw.strip().upper()
    if level not in VALID_LOG_LEVELS:
        allowed = ", ".join(VALID_LOG_LEVELS)
        raise ValueError(f"{env_var} must be one of {allowed} (got {raw!r})")
    return level


def parse_log_format(raw: str | None, *, env_var: str = "ARGUS_LOG_FORMAT") -> str:
    """Parse and validate a log format setting. Empty/whitespace means default."""
    if raw is None or not raw.strip():
        return DEFAULT_LOG_FORMAT
    fmt = raw.strip().lower()
    if fmt not in VALID_LOG_FORMATS:
        allowed = ", ".join(VALID_LOG_FORMATS)
        raise ValueError(f"{env_var} must be one of {allowed} (got {raw!r})")
    return fmt


def register_redacted_secret(value: str | None) -> None:
    """Register an exact secret value to mask in all formatted log output."""
    if not value or len(value) < _MIN_EXACT_SECRET_LEN:
        return
    with _secrets_lock:
        if value in _redacted_secrets:
            _redacted_secrets[value] += 1
            return
        if len(_redacted_secrets) >= _MAX_REDACTED_SECRETS:
            del _redacted_secrets[next(iter(_redacted_secrets))]
        _redacted_secrets[value] = 1


def unregister_redacted_secret(value: str | None) -> None:
    """Release one registration of an exact secret value."""
    if not value:
        return
    with _secrets_lock:
        count = _redacted_secrets.get(value)
        if count is None:
            return
        if count <= 1:
            del _redacted_secrets[value]
        else:
            _redacted_secrets[value] = count - 1


def clear_redacted_secrets() -> None:
    """Drop all registered exact secrets (for test teardown)."""
    with _secrets_lock:
        _redacted_secrets.clear()


def _snapshot_secrets() -> tuple[str, ...]:
    with _secrets_lock:
        return tuple(_redacted_secrets)


def get_log_context() -> dict[str, str | int]:
    """Return a copy of the correlation fields bound to the current task."""
    return dict(_log_context.get() or {})


def current_req_id() -> str | None:
    """Return the bound `req_id` if present, else None."""
    val = (_log_context.get() or {}).get("req_id")
    return val if isinstance(val, str) else None


@contextmanager
def log_context(**fields: str | int | None) -> Generator[None]:
    """Bind correlation fields for the current sync or async execution context."""
    updates = {k: v for k, v in fields.items() if v is not None}
    if not updates:
        yield
        return
    merged = {**(_log_context.get() or {}), **updates}
    token = _log_context.set(merged)
    try:
        yield
    finally:
        _log_context.reset(token)


def _format_utc_ms(created: float) -> str:
    dt = datetime.fromtimestamp(created, tz=UTC)
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{dt.microsecond // 1000:03d}Z"


def _escape_single_line(text: str) -> str:
    return text.replace("\r", "\\r").replace("\n", "\\n")


def _redact_scalar(value: Any, secrets: tuple[str, ...]) -> str | int | float | bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return redact(value, secrets)
    return redact(str(value), secrets)


def _record_fields(
    record: logging.LogRecord, secrets: tuple[str, ...]
) -> dict[str, str | int | float | bool]:
    merged: dict[str, Any] = dict(_log_context.get() or {})
    extra = getattr(record, "fields", None)
    if isinstance(extra, Mapping):
        for k, v in extra.items():
            if v is not None:
                merged[str(k)] = v
    return {k: _redact_scalar(v, secrets) for k, v in merged.items() if v is not None}


def _format_kv_value(value: str | int | float | bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if not value or _NEEDS_QUOTE.search(value):
        return json.dumps(value, ensure_ascii=False)
    return value


class TextFormatter(logging.Formatter):
    """Human-readable single-line key=value formatter with built-in redaction."""

    def format(self, record: logging.LogRecord) -> str:
        secrets = _snapshot_secrets()
        ts = _format_utc_ms(record.created)
        msg = _escape_single_line(redact(record.getMessage(), secrets))
        fields = _record_fields(record, secrets)
        if fields:
            kv = " ".join(f"{k}={_format_kv_value(v)}" for k, v in fields.items())
            line = f"{ts} {record.levelname} {record.name} {kv} | {msg}"
        else:
            line = f"{ts} {record.levelname} {record.name} | {msg}"
        if record.exc_info:
            exc_text = redact(self.formatException(record.exc_info), secrets)
            line = f"{line}\n{exc_text}"
        if record.stack_info:
            stack_text = redact(self.formatStack(record.stack_info), secrets)
            line = f"{line}\n{stack_text}"
        return line


class JsonFormatter(logging.Formatter):
    """Single-line JSONL formatter; redacts all strings before JSON encoding."""

    def format(self, record: logging.LogRecord) -> str:
        secrets = _snapshot_secrets()
        payload: dict[str, Any] = {
            "ts": _format_utc_ms(record.created),
            "level": record.levelname,
            "logger": record.name,
            **{
                key: value
                for key, value in _record_fields(record, secrets).items()
                if key not in _RESERVED_JSON_KEYS
            },
            "msg": redact(record.getMessage(), secrets),
        }
        exc_parts: list[str] = []
        if record.exc_info:
            exc_parts.append(redact(self.formatException(record.exc_info), secrets))
        if record.stack_info:
            exc_parts.append(redact(self.formatStack(record.stack_info), secrets))
        if exc_parts:
            payload["exc"] = "\n".join(exc_parts)
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


class _ArgusStreamHandler(logging.StreamHandler[TextIO]):
    """Marker subclass so `configure_logging` can replace its own handler cleanly."""


def configure_logging(
    level: str = DEFAULT_LOG_LEVEL,
    fmt: str = DEFAULT_LOG_FORMAT,
    *,
    stream: TextIO | None = None,
) -> logging.Handler:
    """Configure operational logging for the current process and return the handler.

    Installs one formatted stderr handler on the root logger, clears duplicate
    handlers on uvicorn and `argus*` loggers, and clamps noisy third-party
    libraries to WARNING unless `level == "DEBUG"`. Leaves non-exact
    `StreamHandler` subclasses (such as pytest's `LogCaptureHandler`) untouched.
    """
    parsed_level = parse_log_level(level)
    parsed_format = parse_log_format(fmt)
    numeric_level = getattr(logging, parsed_level)

    handler = _ArgusStreamHandler(stream if stream is not None else sys.stderr)
    handler.setLevel(numeric_level)
    handler.setFormatter(
        JsonFormatter() if parsed_format == "json" else TextFormatter()
    )

    root = logging.getLogger()
    for existing in list(root.handlers):
        if isinstance(existing, _ArgusStreamHandler) or (
            type(existing) is logging.StreamHandler
        ):
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(numeric_level)

    for name in _MANAGED_LOGGERS:
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.setLevel(logging.NOTSET)
        logger.propagate = True

    third_party_level = logging.NOTSET if parsed_level == "DEBUG" else logging.WARNING
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(third_party_level)

    return handler


class LogSpan:
    """Sync and async context manager emitting phase start/end records with timing."""

    def __init__(
        self,
        logger: logging.Logger,
        phase: str,
        **fields: Any,
    ) -> None:
        self._logger = logger
        self._phase = phase
        self._fields: dict[str, Any] = {
            k: v for k, v in fields.items() if v is not None
        }
        self._outcome: str | None = None
        self._started: float = 0.0

    def set_outcome(self, outcome: str) -> None:
        self._outcome = outcome

    def set(self, **fields: Any) -> None:
        for k, v in fields.items():
            if v is not None:
                self._fields[k] = v

    def _start(self) -> LogSpan:
        self._started = time.monotonic()
        self._logger.debug(
            "%s started",
            self._phase,
            extra={"fields": {"phase": self._phase, **self._fields}},
        )
        return self

    def _finish(self, exc_type: type[BaseException] | None) -> None:
        duration_ms = round((time.monotonic() - self._started) * 1000)
        if self._outcome is not None:
            outcome = self._outcome  # an explicit outcome wins over the exception
        elif exc_type is not None:
            outcome = (
                "cancelled" if issubclass(exc_type, asyncio.CancelledError) else "error"
            )
        else:
            outcome = "ok"
        level = (
            logging.WARNING if outcome in ("refused", "lost", "error") else logging.INFO
        )
        self._logger.log(
            level,
            "%s finished",
            self._phase,
            extra={
                "fields": {
                    "phase": self._phase,
                    "outcome": outcome,
                    "duration_ms": duration_ms,
                    **self._fields,
                }
            },
        )

    def __enter__(self) -> LogSpan:
        return self._start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._finish(exc_type)

    async def __aenter__(self) -> LogSpan:
        return self._start()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._finish(exc_type)


def log_span(logger: logging.Logger, phase: str, **fields: Any) -> LogSpan:
    """Measure one phase and emit start (DEBUG) and completion (INFO/WARNING) records."""
    return LogSpan(logger, phase, **fields)
