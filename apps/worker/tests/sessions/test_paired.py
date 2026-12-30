"""Paired execution, dynamic engine selection, Copilot refusal, dsh gating, and Worker loop tests."""

import asyncio
import json
import os
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import argus_worker.loop as loop_module
import httpx2 as httpx
import pytest
from argus_core.accounts import AccountKind, AccountLease, LeaseRole, ProxyDelivery
from argus_core.custom_accounts import LeaseSettings
from argus_core.execution_chains import (
    ExecutionSelection,
    PairedAlternative,
    ResolvedSelector,
    Selector,
    SingleAlternative,
)
from argus_core.tasks import ClaimedTask
from argus_worker.config import WorkerSettings
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.loop import Worker
from argus_worker.runner import ContainerRunner, DockerError, check_env
from argus_worker.sessions.base import Call, Directive, ScriptedSession, SessionContext
from argus_worker.sessions.engine import build_prompt
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.paired import (
    EXECUTOR_ENV_FILE,
    RUNTIME_PROVIDERS,
    NativeSessionFactory,
)
from argus_worker.sessions.wiring import HOME, MUSE_SENTINEL, ProxySettings
from worker_support import (
    AGENT_TOKEN,
    BOOTSTRAP,
    FakeArgus,
    ScriptedAppServer,
    StubDocker,
    err,
    lease_json,
    make_worker,
    steer_once,
    task_json,
)

ROOT = Path(__file__).resolve().parents[4]
MANAGED_SETTINGS_FILE = (
    ROOT / "packages" / "worker-tools" / "engines" / "claude-managed-settings.json"
)
SECCOMP = (
    ROOT / "packages" / "worker-tools" / "security" / "argus-codex-worker.seccomp.json"
)
NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)


class FakeExec:
    def __init__(self, handler=None) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, str], str | None]] = []
        self.files: dict[str, tuple[str, str]] = {}
        self.opaque: set[str] = set()
        self.handler = handler

    def allow(self, values: Collection[str]) -> None:
        self.opaque |= set(values)

    async def write_file(self, path: str, content: str, mode: str = "600") -> None:
        self.files[path] = (content, mode)

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        cwd: str | None = None,
        on_stdout: Any = None,
    ) -> ExecResult:
        env_dict = dict(env or {})
        check_env(env_dict, (), self.opaque)
        self.calls.append((tuple(argv), env_dict, stdin))
        if self.handler is not None:
            return self.handler(tuple(argv), env_dict, stdin)
        return ExecResult(0, "", "")


MUSE_DONE = {
    "payload_type": "run.terminal.completed",
    "payload": {"terminal": "completed", "text": "muse took over"},
}


def _lease(
    provider: str,
    role: LeaseRole = "engine",
    *,
    kind: AccountKind = AccountKind.API_KEY,
    base_url: str | None = None,
    settings: LeaseSettings | None = None,
    token: str | None = None,
) -> AccountLease:
    return AccountLease(
        lease_id=f"lease-{role}",
        account_id=f"acct-{provider}",
        name=provider,
        provider=provider,
        kind=kind,
        role=role,
        credential={},
        settings=settings,
        proxy=ProxyDelivery(token=token or f"pt-{role}", base_url=base_url),
    )


def _selection(
    harness_adapter: str,
    harness_provider: str,
    harness_model: str,
    executor: tuple[str, str, str] | None = None,
) -> ExecutionSelection:
    h_sel = Selector.model_validate(
        {
            "adapter": harness_adapter,
            "provider": harness_provider,
            "model": (
                {"source": "account"}
                if harness_provider == "local"
                else {"source": "explicit", "id": harness_model}
            ),
        }
    )
    e_sel = (
        Selector.model_validate(
            {
                "adapter": executor[0],
                "provider": executor[1],
                "model": (
                    {"source": "account"}
                    if executor[1] == "local"
                    else {"source": "explicit", "id": executor[2]}
                ),
            }
        )
        if executor is not None
        else None
    )
    return ExecutionSelection(
        source="global",
        revision="rev-1",
        difficulty="standard",
        index=0,
        generation=1,
        alternative=(
            PairedAlternative(
                id="alt-1",
                mode="paired",
                runtime="worker",
                harness=h_sel,
                executor=e_sel,
            )
            if e_sel is not None
            else SingleAlternative(
                id="alt-1",
                mode="single",
                runtime="worker",
                harness=h_sel,
            )
        ),
        harness=ResolvedSelector(
            selector=h_sel, account_id="acct-h", lease_id="lh", model=harness_model
        ),
        executor=(
            ResolvedSelector(
                selector=e_sel,
                account_id="acct-e",
                lease_id="le",
                model=executor[2],
            )
            if e_sel is not None and executor is not None
            else None
        ),
    )


def test_only_a_named_executor_changes_the_prompt() -> None:
    single = _selection("claude", "anthropic", "claude-sonnet-4-6")
    for more in ({}, {"execution": single.model_dump(mode="json")}):
        task = ClaimedTask.model_validate(task_json(**more))
        assert "argus-delegate" not in build_prompt(task)


@pytest.mark.parametrize(
    ("harness", "told"),
    [("claude", True), ("agy", True), ("codex", False), ("muse", False)],
)
def test_a_harness_whose_commands_have_no_network_is_not_told_to_delegate(
    harness: str, told: bool
) -> None:
    pin = {"executor": "agent", "model": MODEL}
    task = ClaimedTask.model_validate(task_json(executor_model=pin))
    assert ("argus-delegate" in build_prompt(task, harness)) is told
    assert "--review <full head sha>" not in build_prompt(task, harness)
    review = task.model_copy(update={"kind": "code_review"})
    assert ("--review <full head sha>" in build_prompt(review, harness)) is told


def test_copilot_is_not_in_runtime_providers() -> None:
    assert "copilot" not in RUNTIME_PROVIDERS


async def test_paired_claude_harness_with_muse_executor_wires_both_safely() -> None:
    managed = MANAGED_SETTINGS_FILE.read_text()

    def handler(argv, env, _stdin):
        if argv[0] == "sh":
            return ExecResult(0, managed, "")
        return ExecResult(
            0,
            json.dumps({"type": "result", "is_error": False, "result": "paired ok"}),
            "",
        )

    ex = FakeExec(handler)
    sel = _selection(
        "claude",
        "anthropic",
        "claude-sonnet-4-6",
        executor=("muse", "muse", "muse-spark-1.3"),
    )
    task = ClaimedTask.model_validate(task_json(execution=sel.model_dump(mode="json")))
    session = NativeSessionFactory().create(task)
    session.attach(
        SessionContext(
            exec=ex,
            leases={
                "engine": _lease(
                    "anthropic",
                    "engine",
                    base_url="http://127.0.0.1:10256/proxy/anthropic",
                ),
                "executor": _lease("muse", "executor"),
            },
            workdir="/ws/inst-1",
            proxy=ProxySettings(
                connect_url="http://agent-1:pw@172.17.0.1:10256",
                ca_file="/etc/argus/proxy-ca.pem",
            ),
            now=lambda: NOW,
        )
    )
    await session.start(task, {})
    d = await session.next_directive()
    assert d is not None and d.kind == "complete"
    assert EXECUTOR_ENV_FILE in ex.files
    leased = json.loads(ex.files[EXECUTOR_ENV_FILE][0])
    assert leased["executor"] == "muse"
    assert leased["env"]["META_API_KEY"] == MUSE_SENTINEL
    cli_env = ex.calls[-1][1]
    assert cli_env["ARGUS_EXECUTOR_ENV_FILE"] == EXECUTOR_ENV_FILE
    assert "META_API_KEY" not in cli_env
    assert cli_env["ANTHROPIC_API_KEY"] == "pt-engine"


async def test_copilot_refused_as_harness_and_as_executor() -> None:
    copilot_exec_sel = _selection(
        "claude",
        "anthropic",
        "claude-sonnet-4-6",
        executor=("copilot", "copilot", "gpt-5"),
    )
    tasks_and_leases = [
        # Synthetic copilot-only engine lease when execution is omitted:
        (
            ClaimedTask.model_validate(task_json()),
            {"engine": _lease("copilot", "engine")},
        ),
        # Valid paired execution selection with copilot as executor:
        (
            ClaimedTask.model_validate(
                task_json(execution=copilot_exec_sel.model_dump(mode="json"))
            ),
            {
                "engine": _lease(
                    "anthropic", "engine", base_url="http://proxy/anthropic"
                ),
                "executor": _lease("copilot", "executor"),
            },
        ),
    ]
    for task, leases in tasks_and_leases:
        ex = FakeExec()
        session = NativeSessionFactory().create(task)
        session.attach(
            SessionContext(
                exec=ex,
                leases=leases,
                workdir="/ws/inst-1",
                proxy=ProxySettings(connect_url="http://proxy:10256"),
            )
        )
        await session.start(task, {})
        d = await session.next_directive()
        assert d is not None
        assert d.kind == "fail"
        assert d.reason == "runtime_switch_failed"
        assert "copilot_not_supported" in d.text
        assert ex.calls == []


async def test_dsh_executor_refused_unless_enabled_and_runs_when_enabled() -> None:
    sel = _selection(
        "claude",
        "anthropic",
        "claude-sonnet-4-6",
        executor=("dsh", "custom", "deepseek/deepseek-v3"),
    )
    settings = LeaseSettings(
        base_url="http://127.0.0.1:10256/proxy/custom/le/v1",
        label="openrouter",
        model="deepseek/deepseek-v3",
        provider=None,
    )
    task = ClaimedTask.model_validate(task_json(execution=sel.model_dump(mode="json")))
    leases = {
        "engine": _lease("anthropic", "engine", base_url="http://proxy/anthropic"),
        "executor": _lease(
            "custom",
            "executor",
            base_url="http://127.0.0.1:10256/proxy/custom/le/v1",
            settings=settings,
        ),
    }

    s_off = NativeSessionFactory().create(task)
    s_off.attach(
        SessionContext(
            exec=FakeExec(),
            leases=leases,
            workdir="/ws/inst-1",
            proxy=ProxySettings(dsh_enabled=False),
        )
    )
    await s_off.start(task, {})
    d_off = await s_off.next_directive()
    assert d_off is not None and d_off.kind == "fail"
    assert d_off.reason == "runtime_switch_failed"
    assert "dsh_disabled" in d_off.text

    managed = MANAGED_SETTINGS_FILE.read_text()
    ex_on = FakeExec(
        lambda argv, *_: (
            ExecResult(0, managed, "")
            if argv[0] == "sh"
            else ExecResult(
                0, json.dumps({"type": "result", "is_error": False, "result": "ok"}), ""
            )
        )
    )
    s_on = NativeSessionFactory().create(task)
    s_on.attach(
        SessionContext(
            exec=ex_on,
            leases=leases,
            workdir="/ws/inst-1",
            proxy=ProxySettings(dsh_enabled=True),
        )
    )
    await s_on.start(task, {})
    d_on = await s_on.next_directive()
    assert d_on is not None and d_on.kind == "complete"
    leased = json.loads(ex_on.files[EXECUTOR_ENV_FILE][0])
    assert leased["env"]["ARGUS_DSH_ENABLED"] == "true"


async def test_factory_resolves_engine_from_ctx_leases_and_switches_on_failover() -> (
    None
):
    """Loop clears task.engine_lease before factory.create(); NativeSessionFactory must
    resolve the engine from ctx.leases['engine'] and switch engines on cross-provider failover."""
    managed = MANAGED_SETTINGS_FILE.read_text()

    def handler(argv, env, _stdin):
        if argv[0] == "sh":
            return ExecResult(0, managed, "")
        if argv[0] == "claude":
            return ExecResult(
                1,
                json.dumps(
                    {
                        "type": "result",
                        "is_error": True,
                        "result": "You've hit your session limit · resets 2am (UTC)",
                        "session_id": "cl-1",
                    }
                ),
                "",
            )
        if argv[0] == "muse":
            return ExecResult(0, json.dumps(MUSE_DONE), "")
        # muse runs through sh -c "... && muse exec ..."
        if argv[0] == "sh":
            return ExecResult(0, "", "")
        return ExecResult(1, "", "unexpected")

    def muse_or_claude_handler(argv, env, stdin):
        if argv[0] == "sh" and "managed-settings.json" in argv[2]:
            return ExecResult(0, managed, "")
        if argv[0] == "sh" and "muse exec" in argv[2]:
            return ExecResult(0, json.dumps(MUSE_DONE), "")
        return handler(argv, env, stdin)

    ex = FakeExec(muse_or_claude_handler)
    # task has NO execution selection and NO engine_lease (just like loop.py passes it).
    pin = {"executor": "agent", "model": MODEL}
    task = ClaimedTask.model_validate(task_json(executor_model=pin))
    session = NativeSessionFactory().create(task)
    session.attach(
        SessionContext(
            exec=ex,
            leases={
                "engine": _lease(
                    "anthropic",
                    "engine",
                    base_url="http://127.0.0.1:10256/proxy/anthropic",
                )
            },
            workdir="/ws/inst-1",
            proxy=ProxySettings(connect_url="http://agent-1:pw@172.17.0.1:10256"),
            now=lambda: NOW,
        )
    )
    await session.start(task, {})
    d1 = await session.next_directive()
    assert d1 is not None and d1.kind == "quota"

    # Failover returns a muse lease instead of anthropic!
    await session.apply_lease(_lease("muse", "engine"))
    d2 = await session.next_directive()
    assert d2 is not None and d2.kind == "complete"
    assert d2.text == "muse took over"
    # Muse knows nothing of Claude's session: it needs the task, not Claude's notice.
    (prompt,) = [c[2] for c in ex.calls if "muse exec" in c[0][-1]]
    assert prompt is not None
    assert prompt.startswith(build_prompt(task, "muse"))
    # Only a harness that can reach a model from its shell is told to delegate.
    (first,) = [c[2] for c in ex.calls if c[0][0] == "claude"]
    assert first is not None and "argus-delegate" in first
    assert "argus-delegate" not in prompt
    assert prompt.endswith("Continue the task.")
    assert "session limit" not in prompt


class _ScriptedExecDocker(StubDocker):
    """StubDocker that also answers `docker exec` for Worker + NativeSessionFactory e2e."""

    def __init__(self, exec_handler) -> None:
        super().__init__()
        self.exec_handler = exec_handler
        self.exec_calls: list[tuple[str, ...]] = []

    async def run(
        self, *args: str, stdin: str | None = None, on_stdout: Any = None
    ) -> tuple[int, str, str]:
        if args[0] == "exec":
            self.exec_calls.append(args)
            return self.exec_handler(args, stdin)
        return await super().run(*args)

    async def start(self, *args: str) -> ScriptedAppServer:
        self.exec_calls.append(args)
        return ScriptedAppServer(lambda stdin: self.exec_handler(args, stdin))


async def test_worker_loop_drives_native_codex_with_bwrap_and_no_secret_leak() -> None:
    fake = FakeArgus()
    fake.on("POST /tasks/claim", task_json())
    fake.on(
        "POST /accounts/lease",
        {
            "lease_id": "l-openai",
            "account_id": "acct-openai",
            "name": "codex-main",
            "provider": "openai",
            "kind": "api_key",
            "role": "engine",
            "credential": {},
            "proxy": {
                "token": "pt-openai",
                "base_url": "http://127.0.0.1:10256/proxy/openai/v1",
            },
        },
    )

    hooks_state = {"trusted": False}

    def exec_handler(args, stdin):
        # Extract argv after container name
        idx = args.index("argus-inst-1-t1-1")
        argv = args[idx + 1 :]
        if argv[:2] == ("sh", "-c") and "ARGUS_CODEX_SANDBOX" in argv[2]:
            return 0, "", ""
        if argv[:2] == ("test", "-r"):
            return 0, "", ""
        if argv[0] == "codex" and argv[1] == "app-server":
            req = [
                json.loads(line) for line in (stdin or "").splitlines() if line.strip()
            ][2]
            if req["method"] == "hooks/list":
                return (
                    0,
                    json.dumps(
                        {
                            "id": 2,
                            "result": {
                                "data": [
                                    {
                                        "cwd": "/srv/argus/workspaces/inst-1",
                                        "hooks": [
                                            {
                                                "key": "/tmp/argus-home/.codex/hooks.json:pre_tool_use:0:0",
                                                "eventName": "preToolUse",
                                                "command": "python3 /usr/local/lib/argus/command_guard.py",
                                                "matcher": "Bash",
                                                "enabled": True,
                                                "source": "user",
                                                "sourcePath": "/tmp/argus-home/.codex/hooks.json",
                                                "currentHash": f"sha256:{'a' * 64}",
                                                "trustStatus": (
                                                    "trusted"
                                                    if hooks_state["trusted"]
                                                    else "untrusted"
                                                ),
                                            }
                                        ],
                                    }
                                ]
                            },
                        }
                    ),
                    "",
                )
            if req["method"] == "config/batchWrite":
                hooks_state["trusted"] = True
                return 0, json.dumps({"id": 2, "result": {"status": "ok"}}), ""
        if argv[0] == "codex" and argv[1] == "exec":
            return (
                0,
                "\n".join(
                    [
                        json.dumps({"type": "thread.started", "thread_id": "th-e2e"}),
                        json.dumps(
                            {
                                "type": "item.completed",
                                "item": {
                                    "type": "agent_message",
                                    "text": "codex e2e ok",
                                },
                            }
                        ),
                    ]
                ),
                "",
            )
        return 0, "", ""

    docker = _ScriptedExecDocker(exec_handler)
    settings = WorkerSettings.from_env(
        {
            "ARGUS_URL": "http://argus.test",
            "ARGUS_BOOTSTRAP_TOKEN": BOOTSTRAP,
            "ARGUS_WORKSPACES_ROOT": "/srv/argus/workspaces",
            "ARGUS_AGENT_IMAGE": "argus-worker-agent:test",
            "ARGUS_WORKER_NAME": "w1",
            "ARGUS_NODE_ID": "node-1",
            "ARGUS_WORKER_INSTANCE": "inst-1",
            "ARGUS_WORKER_CODEX_BWRAP": "1",
            "ARGUS_WORKER_SECCOMP": str(SECCOMP),
        }
    )
    from argus_worker.api_client import ArgusClient

    client = ArgusClient("http://argus.test", transport=fake.transport())
    runner = ContainerRunner(docker, "inst-1", forbidden_values=[BOOTSTRAP])
    worker = Worker(settings, client, NativeSessionFactory(), runner)
    fake.on_idle = worker.request_stop

    await worker.run()
    await client.aclose()

    run_args = " ".join(docker.run_args())
    assert "ARGUS_CODEX_SANDBOX=bwrap" in run_args
    assert f"seccomp={SECCOMP}" in run_args
    assert "apparmor=argus-codex-worker" in run_args
    assert AGENT_TOKEN not in run_args
    assert BOOTSTRAP not in run_args
    for call in docker.exec_calls:
        joined = " ".join(call)
        assert AGENT_TOKEN not in joined
        assert BOOTSTRAP not in joined
    assert (
        fake.bodies("POST /tasks/{id}/complete")[0]["result"]["summary"]
        == "codex e2e ok"
    )


EXECUTION = "POST /tasks/{id}/execution"
APPLIED = f"{EXECUTION} applied"
CLAIM_KEY = "POST /tasks/claim"
PAUSED = {"paused": True, "pause_reason": "quota"}


def _chain_task() -> dict[str, Any]:
    sel = _selection("claude", "anthropic", "claude-opus-5-6")
    return task_json(
        execution=sel.model_dump(mode="json"), engine_lease=lease_json("engine")
    )


def _chain_quota(*replies: Any) -> tuple[FakeArgus, ScriptedSession, Worker, list[str]]:
    """A chain task whose session hits its quota; `replies` answer its route reports.
    `events` holds the reports, completion, failure and container removal in order."""
    fake = FakeArgus()
    fake.on(CLAIM_KEY, _chain_task())
    fake.on(EXECUTION, *replies)
    session = ScriptedSession(
        [Directive("quota", "limit"), Directive("complete", "after quota")]
    )
    events: list[str] = []

    class Docker(StubDocker):
        async def run(self, *args: str, stdin: str | None = None):
            if args[0] == "rm":
                events.append("removed")
            return await super().run(*args, stdin=stdin)

    worker, _, _ = make_worker(fake, [session], Docker())
    fake.hooks[EXECUTION] = lambda: events.append(
        f"stopped={fake.bodies(EXECUTION)[-1]['stopped']}"
    )
    fake.hooks["POST /tasks/{id}/complete"] = lambda: events.append("complete")
    fake.hooks["POST /tasks/{id}/fail"] = lambda: events.append("fail")
    return fake, session, worker, events


async def test_chain_quota_pause_keeps_the_container_and_resumes_in_place() -> None:
    fake, session, worker, events = _chain_quota(PAUSED)
    fake.on("POST /agents/me/heartbeat", steer_once("t1", 1, "quota is back"))
    log_report = fake.hooks[EXECUTION]
    beats: list[asyncio.Future[None]] = []

    def paused() -> None:
        log_report()
        beats.append(asyncio.ensure_future(worker.beat()))

    fake.hooks[EXECUTION] = paused

    await worker.run()

    assert events == ["stopped=False", "complete", "removed"]
    assert session.injected == ["quota is back"]
    # the claim's own lease was kept through the pause, not leased again
    assert [x.proxy.token for x in session.leases if x.proxy] == ["pt-engine"]
    assert "POST /accounts/lease" not in fake.seen()


@pytest.mark.parametrize(
    ("second", "tail"),
    [({}, []), (PAUSED, ["fail"])],
    ids=["advances", "pauses-only-after-the-stop"],
)
async def test_chain_quota_that_must_advance_stops_the_session_first(
    second: dict[str, Any], tail: list[str]
) -> None:
    fake, session, worker, events = _chain_quota(err(422, "stop_required"), second)

    await worker.run()

    assert events[:3] == ["stopped=False", "removed", "stopped=True"]
    assert [e for e in events[3:] if e != "removed"] == tail
    assert session.leases == []
    if tail:
        assert fake.bodies("POST /tasks/{id}/fail")[0]["reason"] == "session_lost"


class _StuckDocker(StubDocker):
    """A daemon that stops answering once `dead` is set: the container keeps running."""

    dead = False

    async def run(self, *args: str, **kw: Any):
        if self.dead:
            raise DockerError("the daemon does not answer")
        return await super().run(*args, **kw)


@pytest.mark.parametrize("failure", ["quota", "provider_failure"])
async def test_a_chain_never_advances_while_its_container_may_still_run(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(loop_module, "SESSION_GONE_LIMIT_S", 0)
    docker = _StuckDocker()

    def dies() -> None:
        docker.dead = True

    last = (
        Directive("quota", "limit")
        if failure == "quota"
        else Directive("fail", "upstream is broken", reason=failure)
    )
    fake = FakeArgus()
    fake.on(CLAIM_KEY, _chain_task())
    fake.on(EXECUTION, err(422, "stop_required"))
    worker, _, _ = make_worker(fake, [ScriptedSession([Call(dies), last])], docker)

    await worker.run()

    assert docker.running_ids  # it was never stopped
    assert not [b for b in fake.bodies(EXECUTION) if b["stopped"]]
    [failed] = fake.bodies("POST /tasks/{id}/fail")
    assert failed["reason"] == "channel_error"
    assert "could not be confirmed gone" in failed["error"]


@pytest.mark.parametrize(
    ("reply", "advanced"),
    [
        (err(409, "execution_lease_missing"), True),
        (err(409, "execution_generation_mismatch"), False),
        (err(409, "stale_attempt"), False),
    ],
)
async def test_a_chain_starts_only_once_argus_accepts_its_tuple(
    reply: httpx.Response, advanced: bool
) -> None:
    fake = FakeArgus()
    fake.on(CLAIM_KEY, _chain_task())
    fake.on(APPLIED, reply)
    session = ScriptedSession([Directive("complete", "never")])
    worker, docker, _ = make_worker(fake, [session])

    await worker.run()

    assert "run" not in docker.verbs() and not session.started
    reports = fake.bodies(EXECUTION)
    assert [(r["action"], r["stopped"], r["reason"]) for r in reports] == (
        [("advance", True, "provider_unavailable")] if advanced else []
    )


async def test_a_chain_acknowledges_its_tuple_before_the_container_starts() -> None:
    fake = FakeArgus()
    fake.on(CLAIM_KEY, _chain_task())
    # A server error is not an answer: it is asked again.
    fake.on(APPLIED, err(503, "unavailable"), {})
    worker, docker, _ = make_worker(
        fake, [ScriptedSession([Directive("complete", "done")])]
    )
    ran: list[bool] = []
    fake.hooks[APPLIED] = lambda: ran.append("run" in docker.verbs())

    await worker.run()

    assert ran == [False, False]
    assert fake.bodies(APPLIED)[-1]["generation"] == 1
    assert "POST /tasks/{id}/complete" in fake.seen()


# -- the executor, from its lease to its CLI (native-worker 3.15) --

DELEGATE = ROOT / "packages/worker-tools/engines/argus-delegate.mjs"
PROXY = "http://172.17.0.1:10256"
ANTHROPIC = f"{PROXY}/proxy/anthropic"
LOCAL = "http://127.0.0.1:11434"
MODEL = "exec-model"

# A CLI that records how it was started and answers with nothing a parser rejects.
CLI = """#!/usr/bin/env python3
import json, os, pathlib, sys
if "--version" in sys.argv:
    print("1.0.0")
    raise SystemExit
sys.stdin.read()
with open(os.environ["ARGUS_TEST_SEEN"], "w") as f:
    files = [a for a in sys.argv if a.endswith("overlay.yml")]
    text = "".join(pathlib.Path(p).read_text() for p in files)
    json.dump({"argv": sys.argv, "env": dict(os.environ), "config": text}, f)
"""


def _settings(base_url: str, label: str) -> LeaseSettings:
    return LeaseSettings(base_url=base_url, label=label, model=MODEL, provider=None)


def _executor_lease(provider: str) -> AccountLease:
    match provider:
        case "anthropic":
            return _lease(provider, "executor", base_url=ANTHROPIC)
        case "openai":
            return _lease(provider, "executor", base_url=f"{PROXY}/proxy/openai")
        case "custom":
            return _lease(
                provider,
                "executor",
                base_url=f"{PROXY}/proxy/custom/le/v1",
                settings=_settings("https://openrouter.ai/api/v1", "openrouter"),
            )
        case "local":
            return _lease(provider, "executor", settings=_settings(LOCAL, "local"))
        case _:
            return _lease(provider, "executor")


async def _delegate(
    tmp_path: Path,
    adapter: str,
    provider: str,
    *,
    harness: str = "anthropic",
    pinned: bool = False,
    kubeconfig: bool = False,
) -> tuple[dict[str, str], int, dict[str, Any], dict[str, Any] | None]:
    """The harness env, then the delegate's exit code, report and what the CLI saw."""
    group = tmp_path / "ws" / "inst-1"
    checkout = group / "checkout"
    checkout.mkdir(parents=True)
    leases = {
        "engine": (
            _lease("local", "engine", settings=_settings(LOCAL, "local"))
            if harness == "local"
            else _lease(harness, "engine", base_url=ANTHROPIC)
        ),
        "executor": _executor_lease(provider),
    }
    more: dict[str, Any] = {"id": str(uuid.uuid4())}
    if pinned:
        more["executor_model"] = {
            "executor": adapter,
            "model": MODEL,
            "account_provider": provider if provider in ("custom", "local") else None,
        }
        more["model_policy"] = {"harness": {}, "implementation": {}}
    else:
        sel = _selection("claude", harness, "h-model", (adapter, provider, MODEL))
        more["execution"] = sel.model_dump(mode="json")
    task = ClaimedTask.model_validate(task_json(**more))

    managed = MANAGED_SETTINGS_FILE.read_text()
    done = json.dumps({"type": "result", "is_error": False, "result": "ok"})
    ex = FakeExec(
        lambda argv, _env, _stdin: ExecResult(
            0, managed if argv[0] == "sh" else done, ""
        )
    )
    session = NativeSessionFactory().create(task)
    proxy = ProxySettings(
        connect_url="http://agent-1:pw@172.17.0.1:10256", dsh_enabled=True
    )
    session.attach(
        SessionContext(exec=ex, leases=dict(leases), workdir=str(checkout), proxy=proxy)
    )
    await session.start(task, {})
    directive = await session.next_directive()
    assert directive is not None and directive.kind == "complete", directive
    harness_env, prompt = ex.calls[-1][1:]
    assert prompt is not None and f"argus-delegate {adapter} " in prompt

    hooks = NativeAttemptHooks(None, group_dir=str(group))  # type: ignore[arg-type] — no API call is made
    container: dict[str, str] = {}
    hooks.container_env(task, container, leases)  # type: ignore[arg-type] — role keys are literals
    await hooks._write_model_policy(task, leases)  # type: ignore[arg-type] — as above
    if kubeconfig:
        attempt = group / "task-integrations" / task.id / f"{task.attempt}-x"
        attempt.mkdir(parents=True)
        (attempt / "kubeconfig").write_text("{}")

    # The container's home and image tools, on this machine.
    home = tmp_path / "home"
    for path, (content, _mode) in ex.files.items():
        real = Path(path.replace(HOME, str(home)))
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text(content.replace(HOME, str(home)))
        real.chmod(0o600)
    tools = tmp_path / "bin"
    tools.mkdir()
    cli = tools / adapter
    cli.write_text(CLI)
    cli.chmod(0o755)
    seen = tmp_path / "seen.json"
    env = {k: v.replace(HOME, str(home)) for k, v in (container | harness_env).items()}
    env |= {"PATH": f"{tools}:{os.environ['PATH']}", "ARGUS_TEST_SEEN": str(seen)}
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        "node",
        str(DELEGATE),
        adapter,
        "--cwd",
        str(checkout),
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(b"implement it")
    assert proc.returncode is not None
    assert out.strip(), err.decode()
    report = json.loads(out.decode().strip().splitlines()[-1])
    ran = json.loads(seen.read_text()) if seen.exists() else None
    return harness_env, proc.returncode, report, ran


# Executor, account provider, and what its CLI must have been given.
EXECUTORS = [
    ("claude", "anthropic", {"ANTHROPIC_BASE_URL": ANTHROPIC}),
    ("codex", "openai", {"OPENAI_API_KEY": "pt-executor"}),
    ("agent", "cursor", {}),
    ("agy", "google", {}),
    ("muse", "muse", {}),
    ("opencode", "custom", {"ARGUS_ACCOUNT_API_KEY": "pt-executor"}),
    ("opencode", "local", {}),
    ("dsh", "custom", {"ARGUS_ACCOUNT_API_KEY": "pt-executor"}),
]


@pytest.mark.parametrize("pinned", [False, True], ids=["chain", "pin"])
@pytest.mark.parametrize(("adapter", "provider", "given"), EXECUTORS)
async def test_the_delegate_runs_the_leased_executor(
    tmp_path: Path, adapter: str, provider: str, given: dict[str, str], pinned: bool
) -> None:
    harness_env, code, report, ran = await _delegate(
        tmp_path, adapter, provider, pinned=pinned
    )
    assert ran is not None, report
    assert code == 0 or report.get("exit_code") == 0, report
    assert MODEL in json.dumps(ran["argv"]) + ran["config"], ran["argv"]
    assert given.items() <= ran["env"].items()
    # The harness keeps its own endpoint and token, and never holds the executor's.
    assert harness_env["ANTHROPIC_BASE_URL"] == ANTHROPIC
    assert harness_env["ANTHROPIC_API_KEY"] == "pt-engine"
    assert "pt-executor" not in harness_env.values()
    assert harness_env["ARGUS_EXECUTOR_ENV_FILE"] == EXECUTOR_ENV_FILE
    if adapter == "opencode":
        config = json.loads(ran["env"]["OPENCODE_CONFIG_CONTENT"])
        [block] = config["provider"].values()
        want = LOCAL if provider == "local" else f"{PROXY}/proxy/custom/le/v1"
        assert block["options"]["baseURL"] == want


async def test_an_executor_never_takes_the_local_harness_account(
    tmp_path: Path,
) -> None:
    _, _, report, ran = await _delegate(tmp_path, "agent", "cursor", harness="local")
    assert ran is not None, report
    assert "account_label" not in report
    assert LOCAL not in json.dumps(ran)


async def test_only_claude_gets_the_attempts_kubeconfig(tmp_path: Path) -> None:
    _, code, report, ran = await _delegate(
        tmp_path / "codex", "codex", "openai", kubeconfig=True
    )
    assert (code, report["blocked"]) == (78, "integration_engine_unsupported")
    assert ran is None
    _, _, report, ran = await _delegate(
        tmp_path / "claude", "claude", "anthropic", kubeconfig=True
    )
    assert ran is not None, report
    assert ran["env"]["KUBECONFIG"].endswith("/kubeconfig")
