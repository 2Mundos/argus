"""Tests for API structured logging, request correlation, proxy logs, and worker env."""

from __future__ import annotations

import asyncio
import inspect
import logging
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from api_support import FakeClock
from argus_api.config import Settings
from argus_api.db import Database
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
    stats.observe(
        Observation(
            "l3",
            "codex",
            "connect",
            "chatgpt.com",
            502,
            8,
            from_upstream=False,
            proxy_error_code="upstream_unreachable",
            exception_type="ConnectionRefusedError",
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
        ("WARNING", 502, False),
    ]
    assert records[-1].getMessage() == "credential proxy upstream failure"
    assert _fields(records[-1])["proxy_error_code"] == "upstream_unreachable"
    assert _fields(records[-1])["exception_type"] == "ConnectionRefusedError"
    assert _fields(records[0])["lease_id"] == "l1"
    assert _fields(records[0])["latency_ms"] == 42


# -- Phase 2 ------------------------------------------------------------------


async def test_mcp_wrapper_binds_tool_and_task_id_and_logs_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from argus_api.mcp_tools._core import _logged
    from argus_core.logging import get_log_context

    seen: list[dict[str, str | int]] = []

    async def good(task_id: str, secret: str) -> str:
        seen.append(get_log_context())
        return "ok"

    async def bad(secret: str) -> str:
        raise RuntimeError("boom")

    caplog.set_level(logging.INFO, logger="argus_api.mcp_tools._core")
    wrapped_good: Any = _logged(good)
    wrapped_bad: Any = _logged(bad)
    assert await wrapped_good(task_id="t-1", secret="s3cret") == "ok"
    with pytest.raises(RuntimeError):
        await wrapped_bad(secret="s3cret")

    assert seen == [{"tool": "good", "task_id": "t-1"}]
    done, failed = [r for r in caplog.records if r.name.endswith("_core")]
    assert _fields(done)["outcome"] == "ok" and done.levelno == logging.INFO
    assert _fields(failed)["outcome"] == "error" and failed.levelno == logging.WARNING
    assert "s3cret" not in caplog.text
    # the wrapper keeps the signature the MCP SDK builds its schema from
    assert list(inspect.signature(_logged(good)).parameters) == ["task_id", "secret"]


async def test_error_handlers_log_status_code_and_path_without_input(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from argus_api.errors import ConflictError, ForbiddenError
    from argus_api.main import app, domain_error, invalid_transition, request_invalid
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/tasks",
            "query_string": b"token=leaky",
            "headers": [],
            "app": app,
        }
    )
    caplog.set_level(logging.INFO, logger="argus")
    await domain_error(request, ConflictError("busy", code="busy"))
    await domain_error(request, ForbiddenError("no"))
    await request_invalid(
        request,
        RequestValidationError(
            [{"type": "x", "loc": ("body",), "msg": "bad", "input": "leaky"}]
        ),
    )
    from argus_core.tasks import Action, InvalidTransitionError, TaskState

    await invalid_transition(
        request, InvalidTransitionError(TaskState.READY, Action.CLAIM)
    )

    rows = [
        (r.levelno, _fields(r)["status"], _fields(r)["code"]) for r in caplog.records
    ]
    assert rows[0] == (logging.INFO, 409, "busy")
    assert rows[1][0] == logging.WARNING and rows[1][1] == 403
    assert rows[2] == (logging.INFO, 422, "request_invalid")
    assert rows[3] == (logging.INFO, 409, "invalid_transition")
    assert all(_fields(r)["path"] == "/api/tasks" for r in caplog.records)
    assert "leaky" not in caplog.text


async def test_slow_sqlite_write_warns_with_timings_only(
    db: Database, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.WARNING, logger="argus_api.db.database")
    async with db.write() as tx:
        await tx.conn.execute("SELECT 1")
    assert not caplog.records  # a fast write stays quiet

    monkeypatch.setattr("argus_api.db.database._SLOW_WRITE_MS", 0)
    with log_context(req_id="r-1", loop="reaper"):
        async with db.write() as tx:
            await tx.conn.execute("SELECT 'sensitive-param'")
    (record,) = caplog.records
    assert set(_fields(record)) == {"wait_ms", "hold_ms"}
    assert "sensitive-param" not in caplog.text


async def test_claim_miss_reasons_counts_and_rate_limit(
    db: Database, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    from api_support import insert_agent
    from argus_api.tasks import claim as claim_mod
    from argus_api.tasks import service as tasks
    from argus_core.tasks import TaskCreate

    claim_mod._last_miss_info.clear()
    caplog.set_level(logging.DEBUG, logger="argus_api.tasks.claim")
    await insert_agent(db, "agent-a")

    async def attempt() -> object:
        async with db.write() as tx:
            return await tasks.claim(tx, "agent-a", [])

    assert await attempt() is None  # nothing ready
    assert _fields(caplog.records[-1])["reason"] == "no_match"
    assert caplog.records[-1].levelno == logging.DEBUG

    async with db.write() as tx:
        await tasks.create_task(tx, TaskCreate(project="demo", title="t"), "t")
        # a candidate the agent cannot take: quota wait skips it
    caplog.clear()
    claimed = await attempt()
    assert claimed is not None
    (done,) = [r for r in caplog.records if r.getMessage() == "task claimed"]
    assert _fields(done)["attempt"] == 1 and _fields(done)["agent_id"] == "agent-a"

    # rate limit: the first summary is INFO, a repeat inside 60 s is DEBUG
    async with db.write() as tx:
        claim_mod._log_miss(tx, "agent-a", "candidates_skipped", no_account=2)
        claim_mod._log_miss(tx, "agent-a", "candidates_skipped", no_account=2)
    first, second = caplog.records[-2:]
    assert (first.levelno, second.levelno) == (logging.INFO, logging.DEBUG)
    assert _fields(first)["no_account"] == 2
    clock.advance(61)
    async with db.write() as tx:
        claim_mod._log_miss(tx, "agent-a", "candidates_skipped")
    assert caplog.records[-1].levelno == logging.INFO


def test_mcp_tool_call_shares_one_req_id_with_its_rest_hop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from argus_api.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", "t" * 40)
    http_records: list[logging.LogRecord] = []
    req_ids: list[object] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            http_records.append(record)
            req_ids.append(current_req_id())

    http_log = logging.getLogger("argus_api.http")
    with TestClient(app) as client:
        # startup configures logging, so levels and handlers are set after it
        http_log.addHandler(Collect())
        http_log.setLevel(logging.DEBUG)
        caplog.set_level(logging.INFO, logger="argus_api.mcp_tools._core")
        res = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Host": "127.0.0.1",
                "Authorization": "Bearer " + "t" * 40,
                "X-Request-ID": "mcp-req-1",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_inbox", "arguments": {}},
            },
        )
    assert res.headers["x-request-id"] == "mcp-req-1"
    mcp = [r for r in caplog.records if r.getMessage() == "mcp tool finished"]
    assert mcp and _fields(mcp[0])["outcome"] == "ok"
    inner = [r for r in http_records if _fields(r).get("path") == "/api/inbox"]
    # one req_id end to end: the inner REST hop is the same request, at DEBUG
    assert inner and all(r.levelno == logging.DEBUG for r in inner)
    assert req_ids == ["mcp-req-1", "mcp-req-1"]
    http_log.handlers[:] = [h for h in http_log.handlers if not isinstance(h, Collect)]
    http_log.setLevel(logging.NOTSET)


async def test_after_commit_hooks_run_only_when_the_write_commits(db: Database) -> None:
    ran: list[str] = []
    async with db.write() as tx:
        tx.after_commit.append(lambda: ran.append("commit"))
        with pytest.raises(RuntimeError):
            async with tx.savepoint():
                tx.after_commit.append(lambda: ran.append("savepoint"))
                raise RuntimeError
    assert ran == ["commit"]
    with pytest.raises(RuntimeError):
        async with db.write() as tx:
            tx.after_commit.append(lambda: ran.append("rolled back"))
            raise RuntimeError
    assert ran == ["commit"]
