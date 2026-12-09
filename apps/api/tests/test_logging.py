"""Tests for API structured logging, request correlation, proxy logs, and worker env."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx2 as httpx
import pytest
from argus_api.config import Settings
from argus_api.proxy.server import Observation, ProxyStats
from argus_api.request_logging import RequestLoggingMiddleware
from argus_core.logging import current_req_id, log_context
from starlette.types import Receive, Scope, Send


def _fields(record: logging.LogRecord) -> dict[str, object]:
    fields = getattr(record, "fields", None)
    assert isinstance(fields, dict)
    return fields


def test_settings_validates_log_level_and_format(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_LOG_LEVEL", "debug")
    monkeypatch.setenv("ARGUS_LOG_FORMAT", "JSON")
    settings = Settings.from_env()
    assert settings.log_level == "DEBUG"
    assert settings.log_format == "json"

    monkeypatch.setenv("ARGUS_LOG_LEVEL", "VERBOSE")
    with pytest.raises(ValueError, match="ARGUS_LOG_LEVEL"):
        Settings.from_env()

    monkeypatch.setenv("ARGUS_LOG_LEVEL", "INFO")
    monkeypatch.setenv("ARGUS_LOG_FORMAT", "xml")
    with pytest.raises(ValueError, match="ARGUS_LOG_FORMAT"):
        Settings.from_env()


async def test_request_middleware_mints_validates_echoes_and_filters_levels(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen_req_ids: list[str | None] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen_req_ids.append(current_req_id())
        path = scope["path"]
        status = 200
        if path == "/api/tasks/claim":
            status = 204
        elif path == "/api/tasks":
            scope["state"]["caller_kind"] = "admin"
            status = 201
        elif path == "/api/auth-fail":
            status = 401
        elif path == "/api/boom":
            status = 500
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    app = RequestLoggingMiddleware(inner)
    caplog.set_level(logging.DEBUG, logger="argus_api.http")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://argus"
    ) as client:
        # 1. Valid incoming X-Request-ID is preserved; GET 200 logs at DEBUG;
        # query string is never logged in `path`.
        r1 = await client.get(
            "/healthz?token=secret12345", headers={"X-Request-ID": "caller-req-1"}
        )
        assert r1.headers["x-request-id"] == "caller-req-1"

        # 2. Invalid incoming X-Request-ID is replaced with a fresh minted ID.
        r2 = await client.post(
            "/api/tasks", headers={"X-Request-ID": "bad id with spaces"}
        )
        assert r2.headers["x-request-id"] != "bad id with spaces"
        assert len(r2.headers["x-request-id"]) == 12

        # 3. Idle claim 204 and heartbeat 200 log at DEBUG (no poll flood).
        r3 = await client.post("/api/tasks/claim")
        assert r3.status_code == 204
        assert r3.headers["x-request-id"]

        r4 = await client.post("/api/agents/agent-1/heartbeat")
        assert r4.status_code == 200

        # 4. 401 logs WARNING; 500 logs ERROR.
        await client.get("/api/auth-fail")
        await client.get("/api/boom")

        # 5. In-process ASGI subrequest reuses an already-bound req_id and logs DEBUG.
        with log_context(req_id="outer-mcp-id"):
            r5 = await client.post("/api/tasks")
            assert r5.headers["x-request-id"] == "outer-mcp-id"

    assert seen_req_ids[0] == "caller-req-1"
    assert seen_req_ids[-1] == "outer-mcp-id"

    http_records = [r for r in caplog.records if r.name == "argus_api.http"]
    by_call = [
        (
            r.levelname,
            _fields(r)["method"],
            _fields(r)["path"],
            _fields(r)["status"],
            _fields(r)["caller"],
        )
        for r in http_records
    ]
    assert by_call == [
        ("DEBUG", "GET", "/healthz", 200, "anonymous"),
        ("INFO", "POST", "/api/tasks", 201, "admin"),
        ("DEBUG", "POST", "/api/tasks/claim", 204, "anonymous"),
        ("DEBUG", "POST", "/api/agents/agent-1/heartbeat", 200, "anonymous"),
        ("WARNING", "GET", "/api/auth-fail", 401, "anonymous"),
        ("ERROR", "GET", "/api/boom", 500, "anonymous"),
        ("DEBUG", "POST", "/api/tasks", 201, "admin"),
    ]
    assert all("secret12345" not in r.getMessage() for r in http_records)


async def test_request_middleware_does_not_buffer_streaming_responses() -> None:
    chunk1_delivered = asyncio.Event()
    allow_chunk2 = asyncio.Event()
    received_chunks: list[bytes] = []

    async def sse_app(scope: Scope, receive: Receive, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {"type": "http.response.body", "body": b"data: one\n\n", "more_body": True}
        )
        await allow_chunk2.wait()
        await send(
            {"type": "http.response.body", "body": b"data: two\n\n", "more_body": False}
        )

    app = RequestLoggingMiddleware(sse_app)
    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/events",
        "headers": [],
        "query_string": b"",
    }

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.body":
            body = message.get("body", b"")
            assert isinstance(body, bytes)
            received_chunks.append(body)
            if body == b"data: one\n\n":
                chunk1_delivered.set()

    task = asyncio.create_task(app(scope, receive, send))
    await chunk1_delivered.wait()
    assert received_chunks == [b"data: one\n\n"]
    allow_chunk2.set()
    await task
    assert received_chunks == [b"data: one\n\n", b"data: two\n\n"]


def test_proxy_stats_observe_logs_structured_fields_and_levels(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stats = ProxyStats()
    caplog.set_level(logging.DEBUG, logger="argus_api.proxy.server")

    stats.observe(Observation("l1", "claude", "reverse", "api.anthropic.com", 200, 42))
    stats.observe(Observation("l1", "claude", "reverse", "api.anthropic.com", 429, 15))
    stats.observe(
        Observation(
            "l2", "codex", "connect", "api.openai.com", 403, 3, from_upstream=False
        )
    )

    records = [r for r in caplog.records if r.name == "argus_api.proxy.server"]
    assert [
        (r.levelname, _fields(r)["status_code"], _fields(r)["from_upstream"])
        for r in records
    ] == [
        ("INFO", 200, True),
        ("WARNING", 429, True),
        ("WARNING", 403, False),
    ]
    assert _fields(records[0])["lease_id"] == "l1"
    assert _fields(records[0])["latency_ms"] == 42
