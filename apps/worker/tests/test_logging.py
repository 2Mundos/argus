"""Tests for worker logging configuration, X-Request-ID, and secret redaction."""

from __future__ import annotations

import logging
from collections.abc import Generator

import httpx2 as httpx
import pytest
from argus_core.logging import TextFormatter, clear_redacted_secrets
from argus_worker import cli
from argus_worker.api_client import ArgusClient, ArgusError
from argus_worker.config import ConfigError, WorkerSettings


@pytest.fixture(autouse=True)
def _restore_logging() -> Generator[None]:
    root = logging.getLogger()
    orig_handlers = list(root.handlers)
    orig_level = root.level
    try:
        yield
    finally:
        clear_redacted_secrets()
        root.handlers[:] = orig_handlers
        root.setLevel(orig_level)


def _base_env() -> dict[str, str]:
    return {
        "ARGUS_URL": "http://argus.test",
        "ARGUS_BOOTSTRAP_TOKEN": "boot_secret_token_123456",
        "ARGUS_WORKSPACES_ROOT": "/srv/workspaces",
        "ARGUS_AGENT_IMAGE": "argus-worker-agent:dev",
    }


def test_worker_settings_parses_and_validates_log_env() -> None:
    s = WorkerSettings.from_env(
        {**_base_env(), "ARGUS_LOG_LEVEL": "warning", "ARGUS_LOG_FORMAT": "JSON"}
    )
    assert s.log_level == "WARNING"
    assert s.log_format == "json"

    with pytest.raises(ConfigError, match="ARGUS_LOG_LEVEL"):
        WorkerSettings.from_env({**_base_env(), "ARGUS_LOG_LEVEL": "NOISY"})

    with pytest.raises(ConfigError, match="ARGUS_LOG_FORMAT"):
        WorkerSettings.from_env({**_base_env(), "ARGUS_LOG_FORMAT": "csv"})


async def test_argus_client_mints_fresh_request_ids_and_redacts_tokens() -> None:
    seen_ids: list[str | None] = []
    agent_token = "agent_bearer_secret_99887766"

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ids.append(request.headers.get("x-request-id"))
        if request.url.path.endswith("/register"):
            return httpx.Response(
                201,
                json={
                    "agent": {"id": "a-1"},
                    "token": agent_token,
                    "heartbeat_interval_s": 30,
                },
            )
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=b"ok")
        return httpx.Response(
            409, json={"detail": {"code": "stale_attempt", "message": "gone"}}
        )

    client = ArgusClient("http://argus.test", transport=httpx.MockTransport(handler))
    await client.register("boot_secret_token_123456", "w-1", [])

    # Registered agent token is redacted by the shared formatter.
    formatter = TextFormatter()
    rec = logging.LogRecord("w", logging.INFO, "", 0, f"leaked {agent_token}", (), None)
    assert agent_token not in formatter.format(rec)

    with pytest.raises(ArgusError) as err_info:
        await client.leave()
    assert err_info.value.request_id == seen_ids[1]
    assert err_info.value.request_id is not None
    assert err_info.value.request_id in str(err_info.value)

    async with client.input_content("art-1") as res:
        assert res.status_code == 200

    # Every outbound call (including retries / streaming) gets a distinct X-Request-ID.
    assert len(seen_ids) == 3
    assert all(req_id is not None and len(req_id) == 12 for req_id in seen_ids)
    assert len(set(seen_ids)) == 3

    await client.aclose()
    # Unregistered on close.
    assert agent_token in formatter.format(rec)


def test_worker_cli_verbose_overrides_level_and_invalid_env_exits_2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for k, v in _base_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("ARGUS_LOG_LEVEL", "BAD")
    assert cli.main([]) == 2

    monkeypatch.setenv("ARGUS_LOG_LEVEL", "ERROR")
    monkeypatch.setenv("ARGUS_LOG_FORMAT", "json")
    configured: list[tuple[str, str]] = []

    def fake_configure(level: str, fmt: str) -> None:
        configured.append((level, fmt))

    async def fake_serve(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(cli, "configure_logging", fake_configure)
    monkeypatch.setattr(cli, "serve", fake_serve)

    assert cli.main(["-v"]) == 0
    assert configured == [("DEBUG", "json")]


async def test_attempt_spans_carry_identity_and_attempt_context() -> None:
    from argus_core.logging import get_log_context
    from argus_core.tasks import TaskResult
    from argus_worker.sessions.base import Directive, ScriptedSession
    from worker_support import FakeArgus, make_worker, task_json

    seen: list[tuple[str, dict[str, str | int]]] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            fields = getattr(record, "fields", {})
            seen.append((fields.get("phase", record.getMessage()), get_log_context()))

    fake = FakeArgus()
    fake.on("POST /tasks/claim", task_json())
    worker, _, _ = make_worker(
        fake,
        [ScriptedSession([Directive("complete", result=TaskResult(summary="ok"))])],
    )
    log = logging.getLogger("argus_worker")
    handler = Collect()
    log.addHandler(handler)
    orig_level = log.level
    log.setLevel(logging.DEBUG)
    try:
        await worker.run()
    finally:
        log.removeHandler(handler)
        log.setLevel(orig_level)

    phases = [p for p, _ in seen]
    ordered = [
        "task claimed",
        "leases",
        "container_start",
        "session_turn",
        "report",
        "teardown",
    ]
    assert [p for p in phases if p in ordered and p != "task claimed"][:1] == ["leases"]
    assert phases.index("leases") < phases.index("container_start")
    assert phases.index("container_start") < phases.index("session_turn")
    assert (
        phases.index("session_turn") < phases.index("report") < phases.index("teardown")
    )
    for phase, ctx in seen:
        if phase in ordered:
            assert ctx["agent_id"] and ctx["instance_id"]
            assert ctx["attempt"] == 1 and ctx["task_id"]
