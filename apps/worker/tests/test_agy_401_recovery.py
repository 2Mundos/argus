"""Agy 401 recovery (harness and delegated executor) and Cursor API key fail-closed tests."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from argus_core.execution_chains import (
    ExecutionSelection,
    PairedAlternative,
    ResolvedSelector,
    Selector,
    SingleAlternative,
)
from argus_core.tasks import ClaimedTask
from argus_worker.api_client import ArgusClient, ArgusError
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.loop import Worker
from argus_worker.relays.usage import USAGE_RELAY_FILE
from argus_worker.runner import ContainerRunner
from argus_worker.sessions.base import Session, SessionContext
from argus_worker.sessions.engine import (
    GOOGLE_REFRESH_BACKOFF_S,
    GOOGLE_REFRESH_MAX_RETRIES,
    EngineSession,
)
from argus_worker.sessions.exec import Exec, ExecResult
from argus_worker.sessions.failures import STRUCTURED_AGY_AUTH_REASON
from argus_worker.sessions.paired import (
    NativeSessionFactory,
)
from worker_support import (
    AGENT_TOKEN,
    BOOTSTRAP,
    FakeArgus,
    StubDocker,
    err,
    lease_json,
    make_settings,
    task_json,
)

CLAIM = "POST /tasks/claim"
COMPLETE = "POST /tasks/{id}/complete"
FAIL = "POST /tasks/{id}/fail"
EXECUTION = "POST /tasks/{id}/execution"
REFRESH_ENGINE = "POST /accounts/acct-engine/credential/refresh"
REFRESH_EXECUTOR = "POST /accounts/acct-executor/credential/refresh"
AUTH_REJECTED_ENGINE = "POST /accounts/acct-engine/auth-rejected"
AUTH_REJECTED_EXECUTOR = "POST /accounts/acct-executor/auth-rejected"

CONNECT = "http://agent-1:connect-secret-pw@172.17.0.1:10256"
NOW = datetime(2026, 12, 9, 18, 0, 0, tzinfo=UTC)

AGY_SILENT_401 = json.dumps(
    {
        "event": "result",
        "result": {
            "status": "SUCCESS",
            "response": (
                "⚠ UNAUTHENTICATED: Expected OAuth 2 access token, "
                "login cookie or other valid authentication credential."
            ),
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }
)
AGY_ERR_401 = 'AGY_ERROR: {"status":"UNAUTHENTICATED","error_code":401}'
AGY_OK = json.dumps(
    {
        "event": "result",
        "result": {
            "status": "SUCCESS",
            "response": "Recovered and finished.",
            "usage": {
                "model": "gemini-3.1-pro",
                "input_tokens": 12,
                "output_tokens": 4,
            },
        },
    }
)


def _google_lease(
    role: str = "engine",
    kind: str = "subscription",
    token: str | None = None,
) -> dict[str, Any]:
    return lease_json(role, provider="google", connect_url=CONNECT) | {
        "kind": kind,
        "proxy": {
            "token": token or f"pt-{role}-1",
            "connect_url": CONNECT,
            "connect_password": "connect-secret-pw",
        },
    }


def _execution_json(
    *,
    harness_adapter: str = "agy",
    harness_provider: str = "google",
    harness_model: str = "gemini-3.1-pro",
    executor: tuple[str, str, str] | None = None,
) -> dict[str, Any]:
    def selector(adapter: str, provider: str, model: str) -> Selector:
        return Selector.model_validate(
            {
                "adapter": adapter,
                "provider": provider,
                "model": {"source": "explicit", "id": model},
            }
        )

    h_sel = selector(harness_adapter, harness_provider, harness_model)
    e_sel = selector(*executor) if executor is not None else None
    alt: SingleAlternative | PairedAlternative = (
        PairedAlternative(
            id="alt-1", mode="paired", runtime="worker", harness=h_sel, executor=e_sel
        )
        if e_sel is not None
        else SingleAlternative(
            id="alt-1", mode="single", runtime="worker", harness=h_sel
        )
    )
    return ExecutionSelection(
        source="global",
        revision="rev-1",
        difficulty="standard",
        index=0,
        generation=1,
        alternative=alt,
        harness=ResolvedSelector(
            selector=h_sel,
            account_id="acct-engine",
            model=harness_model,
            lease_id="lease-engine",
        ),
        executor=(
            ResolvedSelector(
                selector=e_sel,
                account_id="acct-executor",
                model=executor[2],
                lease_id="lease-executor",
            )
            if e_sel is not None and executor is not None
            else None
        ),
    ).model_dump(mode="json")


class _ScriptedExec:
    """In-memory container Exec returning scripted ExecResult answers per CLI call."""

    def __init__(self, results: Sequence[ExecResult]) -> None:
        self._results = list(results)
        self.calls: list[tuple[tuple[str, ...], dict[str, str], str | None]] = []
        self.files: dict[str, tuple[str, str]] = {}
        self.opaque: set[str] = set()

    def allow(self, values: Any) -> None:
        self.opaque |= set(values)

    async def write_file(self, path: str, content: str, mode: str = "600") -> None:
        self.files[path] = (content, mode)

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
        cwd: str | None = None,
    ) -> ExecResult:
        _ = cwd
        self.calls.append((tuple(argv), dict(env or {}), stdin))
        if not self._results:
            return ExecResult(1, "", "unexpected extra exec")
        return self._results.pop(0)


class _ExecSessionFactory(NativeSessionFactory):
    """NativeSessionFactory subclass wiring EngineSession to a scripted Exec and zero sleep."""

    def __init__(self, exec_: Exec, sleeps: list[float]) -> None:
        super().__init__()
        self._exec = exec_
        self._sleeps = sleeps

    def _sleep(self, seconds: float) -> Any:
        async def _noop() -> None:
            self._sleeps.append(seconds)

        return _noop()

    def create(self, task: ClaimedTask) -> Session:
        session = super().create(task)
        assert isinstance(session, EngineSession)
        session._sleep = self._sleep
        orig_attach = session.attach

        def _attach(ctx: SessionContext) -> None:
            orig_attach(
                SessionContext(
                    exec=self._exec,
                    leases=ctx.leases,
                    workdir=ctx.workdir,
                    proxy=ctx.proxy,
                    reporter=ctx.reporter,
                    engines_dir=ctx.engines_dir,
                    now=lambda: NOW,
                )
            )

        session.attach = _attach  # type: ignore[method-assign] — test wrapper swaps Exec cleanly
        return session


def _run_worker(
    fake: FakeArgus,
    factory: Any,
    *,
    hooks: NativeAttemptHooks | None = None,
) -> Worker:
    docker = StubDocker()
    settings = make_settings()
    client = ArgusClient(settings.api_url, transport=fake.transport())
    runner = ContainerRunner(
        docker, settings.instance_id, forbidden_values=[BOOTSTRAP, AGENT_TOKEN]
    )
    worker = Worker(settings, client, factory, runner, hooks=hooks)
    fake.on_idle = worker.request_stop
    return worker


async def test_refresh_credential_refuses_raw_credential_and_missing_proxy() -> None:
    for bad in (
        {"credential": {"token": "not-a-real-value"}},
        {"proxy": None},
    ):
        fake = FakeArgus()
        fake.on(REFRESH_ENGINE, _google_lease() | bad)
        client = ArgusClient("http://argus.test", transport=fake.transport())
        with pytest.raises(ArgusError) as exc_info:
            await client.refresh_credential(
                "acct-engine",
                task_id="t1",
                attempt=1,
                role="engine",
                force=True,
            )
        assert exc_info.value.status == 409
        assert exc_info.value.code == "lease_not_proxied"
        assert "not-a-real-value" not in str(exc_info.value)


async def test_agy_harness_first_401_refreshes_once_and_retries_without_auth_rejected() -> (
    None
):
    fake = FakeArgus()
    fake.on(CLAIM, task_json(engine_lease=_google_lease()))
    fake.on(REFRESH_ENGINE, _google_lease(token="pt-refreshed-2"))

    scripted = _ScriptedExec(
        [
            ExecResult(0, AGY_SILENT_401, ""),
            ExecResult(0, AGY_OK, ""),
        ]
    )
    sleeps: list[float] = []
    factory = _ExecSessionFactory(scripted, sleeps)
    await _run_worker(fake, factory).run()

    assert AUTH_REJECTED_ENGINE not in fake.seen()
    assert fake.bodies(REFRESH_ENGINE) == [
        {"task_id": "t1", "attempt": 1, "role": "engine", "force": True}
    ]
    assert len(scripted.calls) == 2
    assert COMPLETE in fake.seen()
    assert "Recovered and finished." in fake.bodies(COMPLETE)[0]["result"]["summary"]
    assert "connect-secret-pw" not in str(fake.calls)
    assert "pt-refreshed-2" not in str(fake.calls)


async def test_agy_harness_second_401_fails_classified_and_advances_execution() -> None:
    fake = FakeArgus()
    fake.on(
        CLAIM,
        task_json(
            engine_lease=_google_lease(),
            execution=_execution_json(),
        ),
    )
    fake.on(REFRESH_ENGINE, _google_lease(token="pt-refreshed-2"))

    scripted = _ScriptedExec(
        [
            ExecResult(0, AGY_SILENT_401, ""),
            ExecResult(1, AGY_ERR_401, ""),
        ]
    )
    sleeps: list[float] = []
    factory = _ExecSessionFactory(scripted, sleeps)
    await _run_worker(fake, factory).run()

    assert AUTH_REJECTED_ENGINE not in fake.seen()
    assert len(fake.bodies(REFRESH_ENGINE)) == 1
    assert len(scripted.calls) == 2
    reports = fake.bodies(EXECUTION)
    assert len(reports) == 1
    assert reports[0]["action"] == "advance"
    assert reports[0]["stopped"] is True
    assert reports[0]["failed_role"] == "harness"
    assert reports[0]["reason"] == "provider_protocol"
    assert STRUCTURED_AGY_AUTH_REASON in reports[0]["detail"]


async def test_agy_harness_409_refresh_rejected_fails_with_auth_expired_failover() -> (
    None
):
    fake = FakeArgus()
    fake.on(
        CLAIM,
        task_json(
            engine_lease=_google_lease(),
            execution=_execution_json(),
        ),
    )
    fake.on(
        REFRESH_ENGINE,
        err(409, "credential_refresh_rejected", "OAuth refresh token revoked"),
    )

    scripted = _ScriptedExec([ExecResult(0, AGY_SILENT_401, "")])
    sleeps: list[float] = []
    factory = _ExecSessionFactory(scripted, sleeps)
    await _run_worker(fake, factory).run()

    assert AUTH_REJECTED_ENGINE not in fake.seen()
    assert len(scripted.calls) == 1
    reports = fake.bodies(EXECUTION)
    assert len(reports) == 1
    assert reports[0]["action"] == "advance"
    assert reports[0]["failed_role"] == "harness"
    assert reports[0]["reason"] == "auth_expired"


async def test_agy_harness_503_retries_with_backoff_then_recovers_or_fails() -> None:
    fake_ok = FakeArgus()
    fake_ok.on(CLAIM, task_json(engine_lease=_google_lease()))
    fake_ok.on(
        REFRESH_ENGINE,
        err(503, "credential_refresh_unavailable", "busy"),
        err(503, "credential_refresh_unavailable", "still busy"),
        _google_lease(token="pt-refreshed-3"),
    )
    scripted_ok = _ScriptedExec(
        [
            ExecResult(1, "401 proxy_credential_expired", ""),
            ExecResult(0, AGY_OK, ""),
        ]
    )
    sleeps_ok: list[float] = []
    await _run_worker(fake_ok, _ExecSessionFactory(scripted_ok, sleeps_ok)).run()

    assert sleeps_ok == [GOOGLE_REFRESH_BACKOFF_S, GOOGLE_REFRESH_BACKOFF_S * 2]
    assert len(fake_ok.bodies(REFRESH_ENGINE)) == 3
    assert COMPLETE in fake_ok.seen()
    assert AUTH_REJECTED_ENGINE not in fake_ok.seen()

    fake_fail = FakeArgus()
    fake_fail.on(
        CLAIM,
        task_json(engine_lease=_google_lease(), execution=_execution_json()),
    )
    fake_fail.on(
        REFRESH_ENGINE,
        *(
            [err(503, "credential_refresh_unavailable", "down")]
            * (GOOGLE_REFRESH_MAX_RETRIES + 1)
        ),
    )
    scripted_fail = _ScriptedExec([ExecResult(0, AGY_SILENT_401, "")])
    sleeps_fail: list[float] = []
    await _run_worker(fake_fail, _ExecSessionFactory(scripted_fail, sleeps_fail)).run()

    assert AUTH_REJECTED_ENGINE not in fake_fail.seen()
    assert len(fake_fail.bodies(REFRESH_ENGINE)) == GOOGLE_REFRESH_MAX_RETRIES + 1
    assert len(sleeps_fail) == GOOGLE_REFRESH_MAX_RETRIES
    reports = fake_fail.bodies(EXECUTION)
    assert reports[0]["reason"] == "provider_protocol"


async def test_agy_delegated_executor_first_401_refreshes_rearms_and_second_fails(
    tmp_path: Path,
) -> None:
    group_dir = tmp_path / "group"
    workspaces = tmp_path / "ws"
    group_dir.mkdir()
    workspaces.mkdir()

    fake = FakeArgus()
    fake.on(
        CLAIM,
        task_json(
            command_guard_enabled=False,
            engine_lease=lease_json(
                "engine", provider="anthropic", connect_url=CONNECT
            ),
            executor_lease=_google_lease("executor"),
            execution=_execution_json(
                harness_adapter="claude",
                harness_provider="anthropic",
                harness_model="claude-sonnet-5-5",
                executor=("agy", "google", "gemini-3.1-pro"),
            ),
        ),
    )
    fake.on(REFRESH_EXECUTOR, _google_lease("executor", token="pt-exec-refreshed"))

    auth_line = json.dumps(
        {
            "v": 1,
            "kind": "auth_rejected",
            "task_id": "t1",
            "attempt": 1,
            "role": "executor",
            "account_id": "acct-executor",
        }
    )

    turn = 0

    class _Executor401Exec(_ScriptedExec):
        async def run(
            self,
            argv: Sequence[str],
            *,
            env: dict[str, str] | None = None,
            stdin: str | None = None,
            cwd: str | None = None,
        ) -> ExecResult:
            nonlocal turn
            turn += 1
            res = await super().run(argv, env=env, stdin=stdin, cwd=cwd)
            if turn == 1:
                (group_dir / USAGE_RELAY_FILE).write_text(
                    auth_line + "\n", encoding="utf-8"
                )
            elif turn == 2:
                # 2nd executor 401 after rearm: should advance execution chain, never auth_rejected.
                with (group_dir / USAGE_RELAY_FILE).open("a", encoding="utf-8") as fh:
                    fh.write(auth_line + "\n")
            return res

    scripted = _Executor401Exec(
        [
            ExecResult(
                0, json.dumps({"result": "delegate failed on 1st 401"}) + "\n", ""
            ),
            ExecResult(
                0, json.dumps({"result": "delegate failed on 2nd 401"}) + "\n", ""
            ),
        ]
    )
    sleeps: list[float] = []
    factory = _ExecSessionFactory(scripted, sleeps)

    settings = make_settings()
    client = ArgusClient(settings.api_url, transport=fake.transport())
    hooks = NativeAttemptHooks(
        client,
        group_dir=str(group_dir),
        runtime_providers=["anthropic"],
        sleep=factory._sleep,
        relay_interval_s=0.01,
    )
    worker = Worker(
        settings,
        client,
        factory,
        ContainerRunner(
            StubDocker(),
            settings.instance_id,
            forbidden_values=[BOOTSTRAP, AGENT_TOKEN],
        ),
        hooks=hooks,
    )
    fake.on_idle = worker.request_stop
    await worker.run()

    assert AUTH_REJECTED_EXECUTOR not in fake.seen()
    assert fake.bodies(REFRESH_EXECUTOR) == [
        {"task_id": "t1", "attempt": 1, "role": "executor", "force": True}
    ]
    assert len(scripted.calls) == 2
    assert COMPLETE not in fake.seen()
    reports = fake.bodies(EXECUTION)
    assert len(reports) == 1
    assert reports[0]["action"] == "advance"
    assert reports[0]["failed_role"] == "executor"
    assert reports[0]["reason"] == "provider_protocol"


async def test_cursor_api_key_lease_fails_closed_with_failover_and_no_exchange() -> (
    None
):
    fake = FakeArgus()
    fake.on(
        CLAIM,
        task_json(
            engine_lease=lease_json(
                "engine", provider="anthropic", connect_url=CONNECT
            ),
            executor_lease=lease_json(
                "executor", provider="cursor", connect_url=CONNECT
            )
            | {"kind": "api_key"},
            execution=_execution_json(
                harness_adapter="claude",
                harness_provider="anthropic",
                harness_model="claude-sonnet-5-5",
                executor=("agent", "cursor", "composer-2.5"),
            ),
        ),
    )

    scripted = _ScriptedExec([])
    factory = _ExecSessionFactory(scripted, [])
    await _run_worker(fake, factory).run()

    assert scripted.calls == []
    assert not any("exchange_user_api_key" in str(c) for c in fake.calls)
    reports = fake.bodies(EXECUTION)
    assert len(reports) == 1
    assert reports[0]["action"] == "advance"
    assert reports[0]["failed_role"] == "executor"
    assert reports[0]["reason"] == "provider_unavailable"
    assert "proxy_credential_unavailable" in reports[0]["detail"]
