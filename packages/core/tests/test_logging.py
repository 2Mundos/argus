"""Tests for shared operational logging (logging spec 3.1, 3.2, 3.5, 3.6)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from collections.abc import Generator

import pytest
from argus_core.logging import (
    JsonFormatter,
    TextFormatter,
    clear_redacted_secrets,
    configure_logging,
    current_req_id,
    get_log_context,
    log_context,
    log_span,
    parse_log_format,
    parse_log_level,
    register_redacted_secret,
    unregister_redacted_secret,
)

UTC_MS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


@pytest.fixture(autouse=True)
def _restore_logging() -> Generator[None]:
    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    orig_level = root.level
    managed_names = (
        "uvicorn",
        "uvicorn.access",
        "uvicorn.error",
        "argus",
        "argus_api",
        "argus_worker",
        "argus_core",
        "httpx2",
        "httpcore2",
        "aiosqlite",
        "urllib3",
        "watchfiles",
    )
    orig_states = {
        name: (
            list(logging.getLogger(name).handlers),
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in managed_names
    }
    try:
        yield
    finally:
        clear_redacted_secrets()
        root.handlers[:] = orig_handlers
        root.setLevel(orig_level)
        for name, (handlers, level, propagate) in orig_states.items():
            lg = logging.getLogger(name)
            lg.handlers[:] = handlers
            lg.setLevel(level)
            lg.propagate = propagate


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "INFO"),
        ("", "INFO"),
        ("   ", "INFO"),
        ("debug", "DEBUG"),
        (" Warning ", "WARNING"),
        ("ERROR", "ERROR"),
    ],
)
def test_parse_log_level_accepts_valid_and_defaults(
    raw: str | None, expected: str
) -> None:
    assert parse_log_level(raw) == expected


def test_parse_log_level_rejects_invalid_and_names_var() -> None:
    with pytest.raises(ValueError, match="ARGUS_LOG_LEVEL"):
        parse_log_level("TRACE")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "text"),
        ("", "text"),
        ("  ", "text"),
        ("TEXT", "text"),
        (" json ", "json"),
    ],
)
def test_parse_log_format_accepts_valid_and_defaults(
    raw: str | None, expected: str
) -> None:
    assert parse_log_format(raw) == expected


def test_parse_log_format_rejects_invalid_and_names_var() -> None:
    with pytest.raises(ValueError, match="ARGUS_LOG_FORMAT"):
        parse_log_format("yaml")


def test_text_formatter_includes_utc_ms_context_and_escapes_newlines() -> None:
    buf = io.StringIO()
    configure_logging("INFO", "text", stream=buf)
    logger = logging.getLogger("argus_api.tasks.service")

    with log_context(req_id="abc123def456", task_id="t-1", attempt=2, pool=None):
        logger.info("line one\nline two", extra={"fields": {"status": 201}})

    output = buf.getvalue().rstrip("\n")
    assert "\n" not in output
    ts_part = output.split(" ", 1)[0]
    assert UTC_MS_RE.match(ts_part)
    assert "INFO argus_api.tasks.service" in output
    assert "req_id=abc123def456 task_id=t-1 attempt=2 status=201" in output
    assert "pool=" not in output
    assert "| line one\\nline two" in output


def test_json_formatter_is_single_line_even_with_traceback() -> None:
    buf = io.StringIO()
    configure_logging("INFO", "json", stream=buf)
    logger = logging.getLogger("argus_api.test")

    with log_context(req_id="req-99", task_id="t-7"):
        try:
            raise RuntimeError("boom\nsecond line")
        except RuntimeError:
            logger.exception("failed step", extra={"fields": {"phase": "claim"}})

    lines = buf.getvalue().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert UTC_MS_RE.match(rec["ts"])
    assert rec["level"] == "ERROR"
    assert rec["logger"] == "argus_api.test"
    assert rec["req_id"] == "req-99"
    assert rec["task_id"] == "t-7"
    assert rec["phase"] == "claim"
    assert rec["msg"] == "failed step"
    assert "RuntimeError: boom" in rec["exc"]


def test_formatter_redacts_secrets_in_message_fields_traceback_and_pre_json() -> None:
    import sys

    canary = "argus_exact_canary_value_987654"
    register_redacted_secret(canary)

    # Check both JSON (redacted BEFORE json.dumps so quotes don't break regex)
    # and text formatters, including message, structured fields, and tracebacks.
    for formatter in (JsonFormatter(), TextFormatter()):
        try:
            raise ValueError(
                f"Authorization: Bearer tok_supervalue12345678 and {canary}"
            )
        except ValueError:
            exc_info = sys.exc_info()
            rec = logging.LogRecord(
                "argus_api.redact_test",
                logging.ERROR,
                "",
                0,
                'payload {"token": "nested_value_9999"} sk-1234567890abcdef1234',
                (),
                exc_info,
            )
            rec.fields = {
                "detail": f"https://user:pass12345@example.com {canary}",
            }
            raw = formatter.format(rec)
        assert canary not in raw
        assert "tok_supervalue12345678" not in raw
        assert "nested_value_9999" not in raw
        assert "sk-1234567890abcdef1234" not in raw
        assert "pass12345" not in raw
        assert "[redacted]" in raw

    # Ref-counted unregister: second registration keeps it masked until both release.
    register_redacted_secret(canary)
    unregister_redacted_secret(canary)
    formatter = TextFormatter()
    rec = logging.LogRecord("x", logging.INFO, "", 0, canary, (), None)
    assert canary not in formatter.format(rec)
    unregister_redacted_secret(canary)
    assert canary in formatter.format(rec)


async def test_log_context_isolated_across_concurrent_asyncio_tasks() -> None:
    gate = asyncio.Event()
    entered_a = asyncio.Event()
    entered_b = asyncio.Event()
    seen: dict[str, dict[str, str | int]] = {}

    async def worker(name: str, req_id: str, entered: asyncio.Event) -> None:
        with log_context(req_id=req_id, task_id=name):
            entered.set()
            await gate.wait()
            seen[name] = get_log_context()
            assert current_req_id() == req_id

    t1 = asyncio.create_task(worker("task-a", "req-a", entered_a))
    t2 = asyncio.create_task(worker("task-b", "req-b", entered_b))
    await asyncio.gather(entered_a.wait(), entered_b.wait())
    gate.set()
    await asyncio.gather(t1, t2)

    assert seen == {
        "task-a": {"req_id": "req-a", "task_id": "task-a"},
        "task-b": {"req_id": "req-b", "task_id": "task-b"},
    }
    assert get_log_context() == {}


def test_configure_logging_wires_uvicorn_clamps_noise_and_preserves_subclasses() -> (
    None
):
    class CustomCaptureHandler(logging.StreamHandler):
        pass

    capture = CustomCaptureHandler(io.StringIO())
    root = logging.getLogger()
    root.addHandler(capture)

    # Simulate uvicorn's default handler attachment on `uvicorn` and `uvicorn.access`.
    uvicorn_log = logging.getLogger("uvicorn")
    uvicorn_log.addHandler(logging.StreamHandler(io.StringIO()))
    uvicorn_log.propagate = False
    access_log = logging.getLogger("uvicorn.access")
    access_log.addHandler(logging.StreamHandler(io.StringIO()))
    access_log.propagate = False

    buf = io.StringIO()
    configure_logging("INFO", "text", stream=buf)

    assert capture in root.handlers
    assert uvicorn_log.handlers == []
    assert uvicorn_log.propagate is True
    assert access_log.handlers == []
    assert logging.getLogger("httpx2").level == logging.WARNING

    logging.getLogger("argus_api.example").info("api info visible")
    logging.getLogger("uvicorn.error").info("uvicorn info visible")
    logging.getLogger("httpx2").info("should be suppressed")

    out = buf.getvalue()
    assert "api info visible" in out
    assert "uvicorn info visible" in out
    assert "should be suppressed" not in out

    # At DEBUG, third-party clamp is lifted.
    configure_logging("DEBUG", "text", stream=buf)
    assert logging.getLogger("httpx2").level == logging.NOTSET


async def test_log_span_emits_outcomes_and_durations() -> None:
    buf = io.StringIO()
    configure_logging("DEBUG", "json", stream=buf)
    logger = logging.getLogger("argus_worker.loop")

    with log_span(logger, "preflight", provider="codex") as span:
        span.set_outcome("refused")

    with pytest.raises(RuntimeError):
        async with log_span(logger, "session_turn"):
            raise RuntimeError("crash")

    async def cancelled_span() -> None:
        async with log_span(logger, "wait"):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await cancelled_span()

    records = [json.loads(line) for line in buf.getvalue().splitlines()]
    finished = [r for r in records if r["msg"].endswith("finished")]
    assert [(r["phase"], r["outcome"], r["level"]) for r in finished] == [
        ("preflight", "refused", "WARNING"),
        ("session_turn", "error", "WARNING"),
        ("wait", "cancelled", "INFO"),
    ]
    assert all(
        isinstance(r["duration_ms"], int) and r["duration_ms"] >= 0 for r in finished
    )
    assert isinstance(JsonFormatter(), logging.Formatter)
