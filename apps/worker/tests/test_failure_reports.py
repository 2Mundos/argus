"""What the native worker reports when a session ends without its own result
(failure-classes spec 3.2, 3.2.1): the confirmed exit, its evidence and its reason."""

import asyncio
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_core.quota import auth_expired_output
from argus_core.tasks import ClaimedTask
from argus_worker.api_client import ArgusClient
from argus_worker.loop import SESSION_GONE_LIMIT_S, SESSION_GONE_S, Attempt, Worker
from argus_worker.runner import ContainerRunner
from argus_worker.sessions.base import (
    Call,
    Directive,
    ScriptedFactory,
    ScriptedSession,
    SessionContext,
    Step,
    Wait,
)
from argus_worker.sessions.claude import ClaudeEngine
from argus_worker.sessions.codex import CodexEngine
from argus_worker.sessions.engine import Engine, EngineSession
from argus_worker.sessions.exec import DockerExec, ExecResult
from argus_worker.sessions.failures import MUSE_AUTH_REJECTED
from argus_worker.sessions.muse import MuseEngine
from test_native_task import LeaseLocally
from worker_support import (
    FakeArgus,
    StubDocker,
    end_claim,
    free_port,
    lease_json,
    make_settings,
    make_worker,
    task_json,
)

CLAIM = "POST /tasks/claim"
FAIL = "POST /tasks/{id}/fail"
ASK = "POST /tasks/{id}/ask"
HEARTBEAT = "POST /agents/me/heartbeat"
CONTAINER = "argus-inst-1-t1-1"
ADMIN_TOKEN = "failure-reports-admin-" + "n" * 32
FIXTURES = Path(__file__).resolve().parents[3] / "packages/worker-tools/fixtures"


class Watched:
    """A worker whose watch over the ended session runs on a fake clock: every pause
    advances it and sends the heartbeat that falls in it."""

    def __init__(self, steps: list[Step], docker: StubDocker | None = None) -> None:
        self.fake = FakeArgus()
        self.fake.on(CLAIM, task_json())
        self.session = ScriptedSession(steps)
        self.worker, self.docker, _ = make_worker(self.fake, [self.session], docker)
        self.worker.session_gone_s = SESSION_GONE_S
        self.worker.clock = lambda: self.now
        self.worker._pause = self.pause  # type: ignore[method-assign] -- the fake clock
        self.now = 0.0
        self.pauses = 0

    async def pause(self, cur: Attempt, seconds: float) -> None:
        assert FAIL not in self.fake.seen()
        self.now += seconds
        self.pauses += 1
        await self.worker.beat()

    def die(self, code: int = 137, *, oom: bool = False) -> None:
        """The container ends on its own."""
        self.docker.exits[CONTAINER] = (code, oom)
        self.docker.running_ids.clear()
        self.docker._event(CONTAINER).set()

    def seen_states(self) -> list[str]:
        """The session state of each heartbeat that held the lease."""
        return [
            lease["observation"]["session"]
            for body in self.fake.bodies(HEARTBEAT)
            for lease in body["leases"]
            if "observation" in lease
        ]


async def test_session_lost_waits_for_the_removed_container_to_stay_gone() -> None:
    w = Watched([])
    w.session.steps = [Call(w.worker.beat), None]
    await w.worker.run()

    (fail,) = w.fake.bodies(FAIL)
    assert fail["reason"] == "session_lost"
    # The worker stopped it, so the code is no evidence of an OOM kill.
    assert "stopped by the worker (code 137)" in fail["error"]
    assert "ended without a result" in fail["error"]
    assert "oom_kill" not in fail or fail["oom_kill"] is False
    assert w.now == SESSION_GONE_S
    assert not w.docker.by_id  # removed, not only stopped
    # What the server confirms an `agent_ended` with, were this host lost meanwhile.
    assert w.seen_states()[0] == "running"
    assert set(w.seen_states()[1:]) == {"gone"}


async def test_a_break_in_the_watch_starts_the_grace_again() -> None:
    w = Watched([None])
    state = w.worker.runner.session_state

    async def flaps(container_id: str, **kw: Any) -> Any:
        return "unknown" if w.now == 60 else await state(container_id, **kw)

    w.worker.runner.session_state = flaps  # type: ignore[method-assign] -- Docker does not answer once
    await w.worker.run()

    assert w.fake.bodies(FAIL)[0]["reason"] == "session_lost"
    assert w.now == 60 + 10 + SESSION_GONE_S


async def test_a_container_that_cannot_be_removed_is_not_a_confirmed_exit() -> None:
    class Stuck(StubDocker):
        async def run(self, *args: str, **kw: Any) -> tuple[int, str, str]:
            if args[0] == "rm":
                self.calls.append(args)
                return 1, "", "removal is already in progress"
            return await super().run(*args, **kw)

    w = Watched([None], Stuck())
    await w.worker.run()

    (fail,) = w.fake.bodies(FAIL)
    assert fail["reason"] == "channel_error"
    assert "could not be confirmed gone" in fail["error"]
    assert w.now >= SESSION_GONE_LIMIT_S


@pytest.mark.parametrize("ending", ["claim_rejected", "stop"])
async def test_a_claim_that_ends_during_the_watch_reports_nothing(ending: str) -> None:
    w = Watched([None])

    async def pause(cur: Attempt, seconds: float) -> None:
        await end_claim(w.worker, w.fake, ending)

    w.worker._pause = pause  # type: ignore[method-assign] -- the claim ends here
    await w.worker.run()

    assert FAIL not in w.fake.seen()
    assert not w.docker.by_id


@pytest.mark.parametrize("seen_as", ["exit", "failed-turn", "exec-error", "paused-ask"])
@pytest.mark.parametrize("oom", [False, True])
async def test_a_container_that_exits_is_a_lost_session_not_the_workers_word(
    seen_as: str, oom: bool
) -> None:
    w = Watched([])
    die = Call(lambda: w.die(137, oom=oom))
    w.session.steps = {
        "exit": [die, Wait(asyncio.Event())],
        "failed-turn": [die, Directive("fail", "claude exited with code 137")],
        "exec-error": [
            die,
            Directive("fail", "container exec failed", reason="session_lost"),
        ],
        "paused-ask": [Directive("ask", "which db?")],
    }[seen_as]
    if seen_as == "paused-ask":
        w.fake.hooks[ASK] = lambda: w.die(137, oom=oom)
    await w.worker.run()

    (fail,) = w.fake.bodies(FAIL)
    assert fail["reason"] == "session_lost"
    assert "session container exited (code 137)" in fail["error"]
    assert fail.get("oom_kill", False) is oom
    assert not w.docker.by_id


async def test_a_failed_turn_in_a_live_container_stays_the_workers_word() -> None:
    w = Watched([Directive("fail", "claude exited with code 1", reason="worker_fail")])
    await w.worker.run()

    (fail,) = w.fake.bodies(FAIL)
    assert (fail["reason"], fail["error"]) == (
        "worker_fail",
        "claude exited with code 1",
    )
    assert w.pauses == 0


async def test_an_oom_kill_is_recorded_by_the_real_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server refuses `oom_kill` with any reason but `session_lost`, and a refused
    fail is dropped: only its own answer shows that the failure is recorded."""
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")
    async with app.router.lifespan_context(app):
        asgi = httpx.ASGITransport(app=app)
        admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
        boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
        await admin._call("PUT", "/projects/demo", {"name": "Demo"})
        task = await admin._call(
            "POST", "/tasks", {"project": "demo", "title": "t", "max_attempts": 2}
        )
        settings = make_settings(
            ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
            ARGUS_BOOTSTRAP_TOKEN=boot["token"],
            ARGUS_KEEP_ALIVE="0",
        )
        docker = StubDocker()
        docker.exits[f"argus-inst-1-{task['id'][:12]}-1"] = (137, True)
        client = ArgusClient(settings.api_url, transport=LeaseLocally(asgi))
        session = ScriptedSession([Wait(asyncio.Event())])
        worker = Worker(
            settings,
            client,
            ScriptedFactory([session]),
            ContainerRunner(docker, settings.instance_id),
        )
        worker.session_gone_s = 0
        await worker.run()

        after = await admin._call("GET", f"/tasks/{task['id']}")
        assert (after["state"], after["failures"]) == ("ready", 1)
        assert after["oom_kill"] is True
        assert "code 137" in after["error"]
        events = await admin._call("GET", "/events?limit=100")
        assert "task.auto_resumed" in {e["kind"] for e in events}
        await admin.aclose()
        await client.aclose()


@pytest.mark.parametrize(
    ("engine", "stdout", "words"),
    [
        (
            ClaudeEngine(),
            (FIXTURES / "transcripts/claude/failure-auth/events.jsonl").read_text(),
            "Invalid API key",
        ),
        (
            CodexEngine(),
            (FIXTURES / "transcripts/codex/failure-unauth/events.jsonl").read_text(),
            "unexpected status 401 Unauthorized",
        ),
        (MuseEngine(), MUSE_AUTH_REJECTED, "META_API_KEY was rejected"),
    ],
    ids=["claude", "codex", "muse"],
)
async def test_a_refused_login_is_sent_as_argus_recognises_it(
    engine: Engine, stdout: str, words: str
) -> None:
    fake = FakeArgus()
    worker, docker, _ = make_worker(fake, [])
    task = ClaimedTask.model_validate(task_json(engine_lease=lease_json()))
    assert task.engine_lease is not None
    session = EngineSession(engine, task)
    session.attach(
        SessionContext(
            exec=DockerExec(docker, "c"),
            leases={"engine": task.engine_lease},
            workdir="/ws",
            reporter=worker.client,
        )
    )
    ctx = session._ctx()
    await session._finish(engine.parse(ExecResult(1, stdout, ""), ctx.now()))

    d = await session.next_directive()
    assert d is not None
    assert (d.kind, d.reason) == ("fail", "provider_failure")
    assert d.execution_reason == "auth_expired"  # an execution route moves on
    assert auth_expired_output(d.text) == "engine_login_refused"
    assert words in d.text
    # Reported first, it would release the lease this very failure is judged by.
    assert fake.calls == []
