"""The built-in orchestrator in the running app: runtime resolution, turns against
a fake model API, failover, limits, and the loop's life
(docs/specs/builtin-orchestrator.spec.md)."""

import asyncio
import itertools
import json
import os
import socket
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from argus_api import mcp_server, orchestrator
from argus_api.eventlog.routes import wait as wait_events
from argus_api.fleet.reconciler import reconcile_pool
from argus_api.fleet.targets import InProcessHandle, InProcessTarget, TargetRegistry
from argus_api.main import app
from argus_api.orchestrator_builtin import tools, turn
from argus_api.orchestrator_builtin.client import BASE_URL, ArgusClient
from argus_api.orchestrator_builtin.loop import BuiltinLoop
from argus_api.orchestrator_builtin.models import ANTHROPIC_URL, OPENAI_URL
from argus_api.secrets import MemorySecretStore
from argus_core.auth import Scope
from fastapi.testclient import TestClient
from test_launch import ADMIN

ADMIN_TOKEN = ADMIN["Authorization"].split()[1]
KEY_A = "sk-ant-api03-" + "a" * 40
KEY_B = "sk-ant-api03-" + "b" * 40
OPENAI_KEY = "sk-proj-" + "o" * 40
POLICY_CLAUDE = "claude-sonnet-5-5"  # first of the default harness chain for claude
# Every tool listed to the orchestrator scope that the built-in offers. A new tool
# fails `test_every_orchestrator_tool_is_classified` until it lands here or in
# `tools.HIDDEN` (spec 3.6).
OFFERED = frozenset(
    {
        "answer_decision", "answer_decisions", "attach_artifact", "cancel_steer",
        "cancel_task", "checkout_project_repository", "create_task",
        "create_task_draft", "discard_task_draft", "edit_task", "edit_task_draft",
        "get_agent_hygiene", "get_agent_models", "get_dead_session_recovery",
        "get_decision", "get_fleet_capabilities", "get_fleet_yield", "get_goal", "get_inbox",
        "get_instance", "get_instance_logs", "get_knowledge_page",
        "get_merge_queue", "get_model_policy", "get_project_repository", "get_project_runtime",
        "get_queue", "get_routine", "get_settings", "get_task", "get_task_changes", "get_task_cost", "get_task_graph",
        "get_task_continuation", "get_task_delivery", "get_task_draft", "get_task_process", "get_task_route",
        "get_task_log", "get_task_models", "get_task_prerequisites", "get_task_recovery", "get_tasks",
        "get_workspace_cleanup", "inspect_pool", "list_accounts", "list_agents",
        "list_artifacts", "list_decisions", "list_engines", "list_goals", "list_pools",
        "list_routines", "list_task_drafts", "list_task_inputs",
        "list_task_steers", "list_tasks", "list_worker_templates",
        "list_workspace_cleanup", "list_workspace_preservations", "manage_goal", "preview_decision", "publish_task_drafts",
        "read_artifact", "read_chat_attachment", "reconcile_task_delivery",
        "reconcile_task_pr", "recycle_instance", "refresh_account_quota",
        "release_task", "retry_task", "review_goal_criterion", "route_task", "run_local", "run_routine",
        "run_workspace_cleanup", "search_knowledge", "set_routine_enabled",
        "set_task_dependencies", "steer_task", "task_resumability_preflight",
        "unblock_task", "update_task_continuation", "upsert_routine",
        "verify_artifact", "wait_for_events", "write_knowledge",
    }
)  # fmt: skip


# -- a fake model API ------------------------------------------------------------

Answer = tuple[int, Any, dict[str, str]]


@dataclass
class Seen:
    url: str
    headers: httpx.Headers
    body: dict[str, Any]


class FakeModel:
    """Scripted answers, in order; an entry may be a function of the request."""

    def __init__(self) -> None:
        self.script: list[Answer | Callable[[dict[str, Any]], Answer]] = []
        self.requests: list[Seen] = []
        self._ids = itertools.count(1)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(Seen(str(request.url), request.headers, body))
        item = self.script.pop(0)
        status, payload, headers = item(body) if callable(item) else item
        return httpx.Response(status, json=payload, headers=headers)

    def text(self, text: str, *, tokens_in: int = 10, usage: bool = True) -> Answer:
        body: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
        if usage:
            body["usage"] = {"input_tokens": tokens_in, "output_tokens": 5}
        return 200, body, {}

    def use(self, *calls: tuple[str, dict], tokens_in: int = 10) -> Answer:
        return (
            200,
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": f"toolu_{next(self._ids)}",
                        "name": n,
                        "input": a,
                    }
                    for n, a in calls
                ],
                "usage": {"input_tokens": tokens_in, "output_tokens": 5},
            },
            {},
        )

    def oa_text(self, text: str) -> Answer:
        return 200, {"choices": [{"message": {"content": text}}]}, {}

    def oa_use(self, name: str, args: dict) -> Answer:
        call = {
            "id": f"call_{next(self._ids)}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        return (
            200,
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {"content": None, "tool_calls": [call]},
                    }
                ]
            },
            {},
        )

    @staticmethod
    def error(status: int, kind: str | None = None, **headers: str) -> Answer:
        token = {"type": kind, "code": kind} if kind else {}
        return status, {"error": {**token, "message": "never read"}}, headers


@dataclass
class Env:
    client: TestClient
    model: FakeModel
    sleeps: list[float]
    loops: list[BuiltinLoop]
    targets: list[InProcessTarget]

    def call(self, fn, *args):
        return self.client.portal.call(fn, *args)  # ty: ignore[unresolved-attribute]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Env]:
    for name in list(os.environ):
        if name.startswith(("ARGUS_", "DOCKER_HOST")) and not name.startswith(
            "ARGUS_TEST_"
        ):
            monkeypatch.delenv(name)
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    # As conftest sets them: claims must not depend on this host's free space.
    monkeypatch.setenv("ARGUS_DISK_GUARD_ENABLED", "false")
    monkeypatch.setenv("ARGUS_CLIENT_DOWNLOADS", "0")
    # Nothing but the test starts a loop: the reconciler's next pass is an hour away,
    # and so is the first local health probe (tests call it themselves).
    monkeypatch.setenv("ARGUS_RECONCILE_INTERVAL_S", "3600")
    monkeypatch.setenv("ARGUS_LOCAL_HEALTH_INTERVAL_S", "3600")
    model, sleeps = FakeModel(), []

    async def no_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    with TestClient(app) as client:
        app.state.secrets = MemorySecretStore()
        app.state.model_transport = httpx.MockTransport(model.handle)
        app.state.local_health.transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"data": [{"id": "qwen3"}, {"id": "spark-x2.6"}]},
            )
        )
        app.state.builtin_sleep = no_sleep
        found = Env(client, model, sleeps, [], [])
        yield found

        async def close() -> None:
            for loop in found.loops:
                await loop.argus.http.aclose()
                await loop.models.aclose()
            for target in found.targets:
                await target.stop_all(timedelta(0))

        found.call(close)
    del app.state.model_transport, app.state.builtin_sleep


def add_account(
    env: Env,
    name: str,
    *,
    provider: str = "anthropic",
    kind: str = "api_key",
    credential: dict | None = None,
    priority: int = 0,
    **extra: Any,
) -> str:
    res = env.client.post(
        "/api/accounts",
        json={
            "name": name,
            "provider": provider,
            "kind": kind,
            "priority": priority,
            "credential": credential or {"api_key": KEY_A},
            **extra,
        },
        headers=ADMIN,
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def put_setting(env: Env, key: str, value: Any):
    return env.client.put(f"/api/settings/{key}", json={"value": value}, headers=ADMIN)


def enable(env: Env) -> None:
    res = put_setting(env, "orchestrator.enabled", True)
    assert res.status_code == 200, res.text


def system_pool(env: Env) -> dict:
    pools = env.client.get("/api/pools", headers=ADMIN).json()
    return next(p for p in pools if p["system"] == "orchestrator")


def chat(env: Env, text: str) -> str:
    conv = env.client.post("/api/conversations", json={}, headers=ADMIN).json()["id"]
    res = env.client.post(
        f"/api/conversations/{conv}/messages", json={"body": text}, headers=ADMIN
    )
    assert res.status_code == 200, res.text
    return conv


def messages(env: Env, conv: str) -> list[dict]:
    return env.client.get(f"/api/conversations/{conv}/messages", headers=ADMIN).json()[
        "items"
    ]


def boot(env: Env) -> BuiltinLoop:
    """Start the system pool's instance through the reconciler, then drive its
    loop by hand: register, read tools and skill, lease."""

    async def go() -> BuiltinLoop:
        handles: list[InProcessHandle] = []
        started = asyncio.Event()

        async def capture(handle: InProcessHandle) -> None:
            handles.append(handle)
            started.set()
            await handle.stopping.wait()

        target = InProcessTarget(capture)
        env.targets.append(target)
        db = app.state.db
        await reconcile_pool(
            db, "orchestrator", TargetRegistry(inprocess=target), app.state.fleet
        )
        await started.wait()
        loop = BuiltinLoop(
            handles[0],
            ArgusClient(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url=BASE_URL
                )
            ),
            httpx.AsyncClient(transport=app.state.model_transport),
            sleep=app.state.builtin_sleep,
        )
        env.loops.append(loop)
        await loop.register()
        await loop.setup()
        assert await loop.engine.acquire()
        return loop

    return env.call(go)


def run_turn(env: Env, loop: BuiltinLoop) -> None:
    async def go() -> None:
        claim = await loop.claim_once()
        assert claim is not None, loop.handle.tail(20)
        await turn.run(loop.deps, claim)

    env.call(go)


def reply_of(env: Env, conv: str) -> str:
    last = messages(env, conv)[-1]
    assert last["author"].startswith("orchestrator:"), last
    return last["body"]


def turn_of(env: Env, conv: str) -> str:
    return next(m["turn_id"] for m in messages(env, conv) if m["turn_id"])


# -- runtime resolution ----------------------------------------------------------


def test_with_no_runtime_available_enabling_is_refused(env: Env) -> None:
    res = put_setting(env, "orchestrator.enabled", True)
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert detail["code"] == "builtin_no_account"
    assert detail["details"] == [orchestrator.NO_BUILTIN_ACCOUNT]
    put_setting(env, "orchestrator.runtime", "builtin")
    res = put_setting(env, "orchestrator.enabled", True)
    assert res.json()["detail"]["code"] == "builtin_no_account"


@pytest.mark.parametrize(
    "account",
    [
        {"provider": "anthropic", "credential": {"api_key": KEY_A}},
        {
            "provider": "openai",
            "credential": {"auth_mode": "apikey", "OPENAI_API_KEY": OPENAI_KEY},
        },
        {
            "provider": "custom",
            "credential": {"api_key": "sk-or-" + "c" * 40},
            "config": {
                "base_url": "https://openrouter.ai/api/v1",
                "label": "openrouter",
                "engine": {"model": "qwen/qwen3-coder"},
            },
        },
        {
            "provider": "local",
            "credential": {"base_url": "http://127.0.0.1:11434", "model": "qwen3"},
        },
    ],
    ids=lambda a: a["provider"],
)
def test_auto_resolves_to_builtin_with_a_capable_account(
    env: Env, account: dict
) -> None:
    add_account(env, "m", **account)
    onboarding = env.client.get("/api/onboarding", headers=ADMIN).json()
    assert (onboarding["orchestrator_runtime"], onboarding["builtin_account"]) == (
        "builtin",
        "m",
    )
    enable(env)
    pool = system_pool(env)
    assert (pool["runtime"], pool["target"], pool["image"]) == (
        "builtin",
        "inprocess",
        "builtin",
    )
    assert pool["desired_replicas"] == 1


def test_subscription_only_account_cannot_enable_builtin_orchestrator(env: Env) -> None:
    add_account(
        env, "sub", kind="subscription", credential={"oauth_token": "sk-ant-oat-x"}
    )
    res = put_setting(env, "orchestrator.enabled", True)
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "builtin_no_account"
    assert put_setting(env, "orchestrator.runtime", "nanoclaw").status_code == 422


def test_only_enabling_writes_an_inprocess_pool(env: Env) -> None:
    res = env.client.put(
        "/api/pools/mine",
        json={
            "image": "builtin",
            "target": "inprocess",
            "runtime": "builtin",
            "max_replicas": 1,
        },
        headers=ADMIN,
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"]["code"] == "inprocess_system_only"

    add_account(env, "a")
    enable(env)
    pool = system_pool(env)
    res = env.client.patch(
        "/api/pools/orchestrator",
        json={"expected_version": pool["version"], "image": "other"},
        headers=ADMIN,
    )
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "system_pool"


# -- tools -----------------------------------------------------------------------


def test_every_orchestrator_tool_is_classified() -> None:
    listed = {n for n, a in mcp_server.audiences.items() if Scope.ORCHESTRATOR in a}
    assert listed == OFFERED | tools.HIDDEN
    assert not OFFERED & tools.HIDDEN
    assert set(tools.CORE) <= OFFERED


def test_hidden_tools_are_not_offered_and_routes_still_refuse(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    assert loop.deps is not None
    offered = {t.name for t in loop.deps.tools}
    assert offered == OFFERED
    result = env.call(
        loop.argus.mcp,
        "tools/call",
        {"name": "launch_worker", "arguments": {"pool": "web", "unconditional": True}},
    )
    assert result["isError"]
    assert "403 internal_orchestrator" in result["content"][0]["text"]


def test_a_small_local_window_gets_the_core_profile(env: Env) -> None:
    add_account(
        env,
        "local",
        provider="local",
        credential={
            "base_url": "http://127.0.0.1:11434",
            "model": "qwen3",
            "context_tokens": 32768,
        },
    )
    enable(env)
    loop = boot(env)
    conv = chat(env, "hello")
    env.model.script = [(200, {"choices": [{"message": {"content": "Hi."}}]}, {})]
    run_turn(env, loop)
    [request] = env.model.requests
    assert request.url == "http://127.0.0.1:11434/v1/chat/completions"
    assert {t["function"]["name"] for t in request.body["tools"]} == set(tools.CORE)
    assert "Only a core set of tools" in request.body["messages"][0]["content"]
    assert reply_of(env, conv) == "Hi."


# -- turns -----------------------------------------------------------------------


def _usage_rows(env: Env, conv: str) -> list[dict]:
    async def read() -> list[dict]:
        async with (
            app.state.db.read() as conn,
            conn.execute(
                "SELECT * FROM conversation_usage WHERE conversation_id = ? ORDER BY id",
                (conv,),
            ) as cur,
        ):
            return [dict(r) for r in await cur.fetchall()]

    return env.call(read)


def test_a_turn_end_to_end(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    conv = chat(env, "What tasks are open?")
    model = env.model
    model.script = [
        model.use(("list_tasks", {})),
        model.text("TITLE: Open tasks\nNone are open."),
    ]
    run_turn(env, loop)

    assert reply_of(env, conv) == "None are open."
    title = env.client.get(f"/api/conversations/{conv}", headers=ADMIN).json()
    assert title["title"] == "Open tasks"
    first, second = model.requests
    assert first.url == ANTHROPIC_URL and first.headers["x-api-key"] == KEY_A
    assert first.body["model"] == POLICY_CLAUDE
    assert (
        "Trusted operator instruction"
        in first.body["messages"][0]["content"][0]["text"]
    )
    assert "# The argus-orchestrator skill" in first.body["system"][0]["text"]
    result = second.body["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and result["is_error"] is False
    assert '"items"' in result["content"]
    rows = _usage_rows(env, conv)
    assert [(r["input_tokens"], r["model"], r["measurement"]) for r in rows] == [
        (10, POLICY_CLAUDE, "measured"),
        (10, POLICY_CLAUDE, "measured"),
    ]
    log = loop.handle.tail(50)
    assert any(line.startswith("step 1: list_tasks") for line in log)
    assert any("finished (1 steps, 20/10 tokens)" in line for line in log)


def test_tasks_from_two_turns_in_flight_keep_their_origin(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    first, second = chat(env, "Make one"), chat(env, "Make another")

    def answer(body: dict) -> Answer:
        conv = body["system"][0]["text"].split("Id: ", 1)[1].split(".", 1)[0]
        last = body["messages"][-1]["content"][0]
        if last.get("type") == "tool_result":
            return env.model.text("Created.")
        return env.model.use(
            ("create_task", {"title": f"for {conv}", "project": "demo"})
        )

    env.model.script = [answer] * 4

    async def both() -> None:
        claims = [await loop.claim_once(), await loop.claim_once()]
        assert all(claims)
        await asyncio.gather(*(turn.run(loop.deps, c) for c in claims))

    env.call(both)

    async def origins() -> dict[str, str]:
        async with (
            app.state.db.read() as conn,
            conn.execute("SELECT title, origin_conversation_id FROM tasks") as cur,
        ):
            return {r[0]: r[1] for r in await cur.fetchall()}

    assert env.call(origins) == {f"for {first}": first, f"for {second}": second}


def test_a_quota_moves_the_same_step_to_the_next_account(env: Env) -> None:
    a = add_account(env, "a", priority=5)
    add_account(env, "b", credential={"api_key": KEY_B}, priority=1)
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    model = env.model
    model.script = [
        model.error(429, "rate_limit_error", **{"retry-after": "3600"}),
        model.text("Done."),
    ]
    run_turn(env, loop)
    assert (
        reply_of(env, conv) == "Switched to account `b` after a provider limit.\nDone."
    )
    first, second = model.requests
    assert first.headers["x-api-key"] == KEY_A and second.headers["x-api-key"] == KEY_B
    assert first.body["messages"] == second.body["messages"]  # the same step
    accounts = env.client.get("/api/accounts", headers=ADMIN).json()
    assert next(x for x in accounts if x["id"] == a)["state"] == "exhausted"
    assert "failover from a to b" in loop.handle.tail(20)


def test_a_quota_with_no_account_left_replies_with_the_reset(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    env.model.script = [env.model.error(429, None, **{"retry-after": "3600"})]
    run_turn(env, loop)
    assert "The earliest reset is 20" in reply_of(env, conv)
    assert loop.engine.lease is None


def test_a_rejected_key_is_recorded_and_named(env: Env) -> None:
    a = add_account(env, "a")
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    env.model.script = [env.model.error(401, "authentication_error")]
    run_turn(env, loop)
    assert reply_of(env, conv) == (
        "The model account `a` was rejected. Sign it in again or replace its key."
    )
    assert loop.engine.lease is None

    async def kinds() -> list[str]:
        async with (
            app.state.db.read() as conn,
            conn.execute(
                "SELECT kind FROM events WHERE subject_type = 'account'"
                " AND subject_id = ?",
                (a,),
            ) as cur,
        ):
            return [r[0] for r in await cur.fetchall()]

    assert "account.auth_rejected" in env.call(kinds)
    accounts = env.client.get("/api/accounts", headers=ADMIN).json()
    assert next(x for x in accounts if x["id"] == a)["state"] == "available"


def test_transient_errors_are_retried_twice_then_replied(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    env.model.script = [env.model.error(503)] * 3
    run_turn(env, loop)
    assert reply_of(env, conv) == (
        "The model provider did not answer (`503`). Account `a`, endpoint"
        f" `https://api.anthropic.com`, runtime builtin, turn `{turn_of(env, conv)}`."
        " Send the message again."
    )
    assert env.sleeps == [2.0, 8.0]


def test_a_too_long_request_elides_earlier_results_once(env: Env) -> None:
    add_account(
        env,
        "oa",
        provider="openai",
        credential={"auth_mode": "apikey", "OPENAI_API_KEY": OPENAI_KEY},
    )
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    model = env.model
    model.script = [
        model.oa_use("list_tasks", {}),
        model.oa_use("get_settings", {}),
        model.error(400, "context_length_exceeded"),
        model.oa_text("Fits now."),
    ]
    run_turn(env, loop)
    assert reply_of(env, conv) == "Fits now."
    first, *_, retry = model.requests
    assert first.url == OPENAI_URL and first.body["max_completion_tokens"] == 4096
    results = [m["content"] for m in retry.body["messages"] if m["role"] == "tool"]
    assert results[0].startswith("[result elided:")
    assert not results[1].startswith("[result elided:")


def test_the_step_limit_ends_with_one_call_without_tools(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(turn, "STEP_LIMIT", 2)
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    conv = chat(env, "loop forever")
    model = env.model
    model.script = [
        model.use(("list_tasks", {})),
        model.use(("list_tasks", {})),
        model.text("Summary."),
    ]
    run_turn(env, loop)
    assert reply_of(env, conv) == "Summary."
    final = model.requests[-1].body
    assert final["tool_choice"] == {"type": "none"}
    assert final["messages"][-1]["content"][-1]["text"] == turn.STEP_LIMIT_TEXT


def test_the_cap_mid_turn_stops_without_another_call(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    assert put_setting(env, "orchestrator.daily_budget_usd", 0.01).status_code == 200
    loop = boot(env)
    conv = chat(env, "spend")
    model = env.model
    model.script = [
        model.use(("list_tasks", {})),
        model.use(("list_tasks", {}), tokens_in=1_000_000),
    ]
    run_turn(env, loop)
    assert reply_of(env, conv) == (
        "Daily budget reached during this turn. It stopped after 1 tool calls:"
        " `list_tasks` (ok)."
    )
    assert len(model.requests) == 2


def test_the_key_is_redacted_and_missing_usage_is_unknown(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    env.model.script = [env.model.text(f"Your key is {KEY_A}.", usage=False)]
    run_turn(env, loop)
    assert reply_of(env, conv) == "Your key is [redacted]."
    [row] = _usage_rows(env, conv)
    assert (row["input_tokens"], row["measurement"]) == (None, "unknown")


def test_the_usage_route_needs_a_live_turn(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    res = env.call(
        loop.argus.rest,
        "POST",
        f"/agents/me/chat/{conv}/usage",
    )
    assert res.status == 422
    body = {"turn_id": "nope", "usage": {"input_tokens": 1, "model": POLICY_CLAUDE}}

    async def post() -> Any:
        return await loop.argus.rest("POST", f"/agents/me/chat/{conv}/usage", json=body)

    res = env.call(post)
    assert (res.status, res.code) == (409, "turn_not_open")


# -- the loop's life -------------------------------------------------------------


def test_the_loop_claims_replies_and_leaves_on_stop(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    conv = chat(env, "hello")
    env.model.script = [env.model.text("Hello back.")]

    async def run() -> list[str]:
        db = app.state.db
        cursor = (await wait_events(db, None, 0)).next_cursor
        await reconcile_pool(db, "orchestrator", app.state.targets, app.state.fleet)
        while True:
            got = await wait_events(db, cursor, 30, "conversation", conv)
            cursor = got.next_cursor
            if any(
                e.kind == "chat.turn" and e.data.get("phase") == "finished"
                for e in got.events
            ):
                break
        await app.state.inprocess.stop_all(timedelta(seconds=30))
        async with db.read() as conn, conn.execute("SELECT state FROM agents") as cur:
            return [r[0] for r in await cur.fetchall()]

    assert env.call(run) == ["gone"]
    assert reply_of(env, conv) == "Hello back."


# -- review fixes ----------------------------------------------------------------


def test_a_local_429_is_load_not_a_quota(env: Env) -> None:
    local = add_account(
        env,
        "local",
        provider="local",
        credential={"base_url": "http://127.0.0.1:11434", "model": "qwen3"},
    )
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    env.model.script = [env.model.error(429)] * 3
    run_turn(env, loop)
    assert reply_of(env, conv) == (
        "The model provider did not answer (`429`). Account `local`, endpoint"
        f" `http://127.0.0.1:11434`, runtime builtin, turn `{turn_of(env, conv)}`."
        " Send the message again."
    )
    assert env.sleeps == [2.0, 8.0]
    accounts = env.client.get("/api/accounts", headers=ADMIN).json()
    assert next(x for x in accounts if x["id"] == local)["state"] == "available"


def test_a_key_in_the_title_line_never_reaches_the_title(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    conv = chat(env, "hi")
    env.model.script = [env.model.text(f"TITLE: {KEY_A}\nDone.")]
    run_turn(env, loop)
    got = env.client.get(f"/api/conversations/{conv}", headers=ADMIN).json()
    assert KEY_A not in got["title"] and got["title"] == "[redacted]"
    assert reply_of(env, conv) == "Done."


def test_tools_do_not_run_past_the_deadline(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    assert loop.deps is not None
    now = [0.0]
    loop.deps.clock = lambda: now[0]
    conv = chat(env, "hi")
    model = env.model

    def late(body: dict) -> Answer:
        now[0] = turn.DEADLINE_S + 1  # the model answered at the deadline
        return model.use(("create_task", {"title": "late", "project": "demo"}))

    model.script = [late, model.text("Out of time.")]
    run_turn(env, loop)
    assert reply_of(env, conv) == "Out of time."
    final = model.requests[-1].body
    result = final["messages"][-1]["content"][0]
    assert (result["content"], result["is_error"]) == (turn.NOT_RUN_TEXT, True)
    assert final["tool_choice"] == {"type": "none"}
    tasks = env.client.get("/api/tasks", headers=ADMIN).json()["items"]
    assert [t for t in tasks if t["title"] == "late"] == []


def test_published_drafts_keep_their_origin(env: Env) -> None:
    add_account(env, "a")
    enable(env)
    loop = boot(env)
    mine, other = chat(env, "Draft it"), chat(env, "Wait")
    model = env.model
    draft = {"title": "drafted", "project": "demo", "spec": "s", "acceptance": ["a"]}

    def publish(body: dict) -> Answer:
        made = json.loads(body["messages"][-1]["content"][0]["content"])
        item = {"draft_id": made["id"], "expected_version": made["version"]}
        return model.use(
            ("publish_task_drafts", {"idempotency_key": "k1", "drafts": [item]})
        )

    model.script = [
        model.use(("create_task_draft", {"draft": draft})),
        publish,
        model.text("Published."),
    ]

    async def go() -> None:
        first = await loop.claim_once()
        assert first and await loop.claim_once()  # two turns in flight
        assert first["conversation"]["id"] == mine
        await turn.run(loop.deps, first)

    env.call(go)
    assert reply_of(env, mine) == "Published."

    async def origin() -> str | None:
        async with (
            app.state.db.read() as conn,
            conn.execute(
                "SELECT origin_conversation_id FROM tasks WHERE title = 'drafted'"
            ) as cur,
        ):
            row = await cur.fetchone()
        return row[0] if row else None

    assert env.call(origin) == mine != other


# -- local endpoints per runtime (local harness spec) ---------------------------


def _local(env: Env, *, container: bool, **credential: Any) -> str:
    app.state.local_health.container = container
    return add_account(
        env,
        "spark",
        provider="local",
        credential={"base_url": "http://host.docker.internal:8080", **credential},
    )


@pytest.mark.parametrize(
    ("container", "url"),
    [
        # The API on the host, workers in Docker: loopback, no hosts entry.
        (False, "http://127.0.0.1:8080/v1/chat/completions"),
        # The API in a container resolves the Docker host name itself.
        (True, "http://host.docker.internal:8080/v1/chat/completions"),
    ],
    ids=["host-api", "container-api"],
)
def test_the_builtin_calls_the_account_api_endpoint_with_the_override_model(
    env: Env, container: bool, url: str
) -> None:
    _local(env, container=container, model="qwen-stale")
    put_setting(env, "orchestrator.model", "local/spark-x2.6")
    enable(env)
    loop = boot(env)
    conv = chat(env, "hello")
    env.model.script = [env.model.oa_text("Hi.")]
    run_turn(env, loop)
    [request] = env.model.requests
    assert request.url == url
    assert (
        request.body["model"] == "spark-x2.6"
    )  # orchestrator.model, not the stale one
    assert reply_of(env, conv) == "Hi."


def test_an_unresolvable_endpoint_replies_once_with_what_to_change(env: Env) -> None:
    # A stated API endpoint the API process cannot resolve (no hosts entry).
    _local(
        env,
        container=False,
        model="qwen3",
        api_base_url="http://host.docker.internal:8080",
    )

    def no_dns(request: httpx.Request) -> httpx.Response:
        try:
            raise socket.gaierror(-2, "Name or service not known")
        except socket.gaierror as exc:
            raise httpx.ConnectError(
                "[Errno -2] Name or service not known", request=request
            ) from exc

    app.state.local_health.transport = httpx.MockTransport(no_dns)
    enable(env)
    loop = boot(env)
    conv = chat(env, "hello")

    def no_dns(_: dict) -> Any:
        try:
            raise socket.gaierror(-2, "Name or service not known")
        except socket.gaierror as exc:
            raise httpx.ConnectError("[Errno -2] Name or service not known") from exc

    env.model.script = [no_dns]
    run_turn(env, loop)
    reply = reply_of(env, conv)
    assert reply == (
        "The model provider could not be reached (`dns_failed`)."
        " `host.docker.internal` does not resolve from the Argus API process. Set the"
        " account's API endpoint in Accounts → Local endpoints, then test it there."
        " Account `spark`, endpoint `http://host.docker.internal:8080`, runtime"
        f" builtin, turn `{turn_of(env, conv)}`."
    )
    assert env.sleeps == []  # not retried: another try cannot fix DNS
    assert "Errno" not in reply and "argus-local-harness" not in reply
    logged = "\n".join(loop.handle.tail(50))
    assert "error: unreachable dns_failed account=spark" in logged
    assert "argus-local-harness" not in logged


def _run_goal_cycle(env: Env, loop: BuiltinLoop) -> dict[str, Any]:
    async def one() -> dict[str, Any]:
        claim = await loop.claim_goal_once()
        assert claim is not None, "no pending goal assessment to claim"
        await loop._goal_turn(claim)
        return claim

    return env.call(one)


def _create_goal(
    env: Env,
    *,
    title: str = "Ship widget",
    confirm_criteria: bool = False,
    cycle_budget: int = 6,
) -> dict[str, Any]:
    env.client.post(
        "/api/projects", json={"slug": "demo", "name": "Demo"}, headers=ADMIN
    )
    created = env.client.post(
        "/api/projects/demo/goals",
        headers=ADMIN,
        json={
            "title": title,
            "source": {"kind": "text", "objective": "Build and verify widget."},
            "criteria": [
                {
                    "outcome": "Widget works",
                    "evidence_requirement": "Report artifact",
                }
            ],
            "mode": "automatic",
            "cycle_budget": cycle_budget,
            "confirm_criteria": confirm_criteria,
        },
    )
    assert created.status_code == 201, created.text
    g = created.json()
    active = env.client.post(
        f"/api/goals/{g['id']}/activate",
        headers=ADMIN,
        json={"expected_version": g["version"]},
    )
    assert active.status_code == 200, active.text
    return active.json()


def test_builtin_goal_turn_autonomous_flow_failover_and_answered_decision(
    env: Env,
) -> None:
    add_account(env, "primary", credential={"api_key": KEY_A}, priority=0)
    add_account(env, "backup", credential={"api_key": KEY_B}, priority=1)
    enable(env)
    loop = boot(env)
    goal = _create_goal(env)
    crit_id = goal["criteria"][0]["id"]

    # Cycle 1: 429 on primary fails over to backup, then dispatches a task linked to crit_id
    env.model.script = [
        env.model.error(429, "rate_limit_error"),
        env.model.use(
            (
                "create_task",
                {
                    "project": "demo",
                    "title": "Build widget",
                    "goal_criterion_ids": [crit_id],
                },
            )
        ),
        env.model.text("Dispatched Build widget for criterion."),
    ]
    _run_goal_cycle(env, loop)

    g1 = env.client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert g1["state"] == "active"
    assert g1["idle_reason"] == "waiting"
    assert len(g1["tasks"]) == 1
    task_id = g1["tasks"][0]["task_id"]
    assert g1["tasks"][0]["criterion_ids"] == [crit_id]

    # Cycle 2: escalate a question -> human answers in Inbox -> cycle 3 sees the human's answer
    esc = env.client.post(
        f"/api/goals/{goal['id']}/escalate",
        headers=ADMIN,
        json={"question": "Use blue theme?"},
    )
    assert esc.status_code == 201, esc.text
    dec_id = esc.json()["id"]
    ans = env.client.post(
        f"/api/decisions/{dec_id}/answer",
        headers=ADMIN,
        json={"text": "Yes, use midnight blue.", "request_id": "ans-1"},
    )
    assert ans.status_code == 200, ans.text

    # Complete task with an artifact -> queues another assessment (coalesced)
    async def _finish_task() -> str:
        from argus_api.db import ts

        async with app.state.db.write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = 'succeeded' WHERE id = ?", (task_id,)
            )
            art_id = "art-widget-1"
            await tx.conn.execute(
                "INSERT INTO artifacts (id, task_id, attempt, name, media_type,"
                " size, sha256, role, created_by, created_at)"
                " VALUES (?, ?, 1, 'widget.txt', 'text/plain', 2, 'bb', 'report', 'worker:1', ?)",
                (art_id, task_id, ts(tx.now)),
            )
            return art_id

    art_id = env.call(_finish_task)

    # Cycle 2 (after human answer + succeeded task): submit evidence, verify, complete
    captured_user_prompts: list[str] = []

    def step_submit(body: dict[str, Any]) -> Answer:
        captured_user_prompts.append(json.dumps(body["messages"]))
        return env.model.use(
            (
                "review_goal_criterion",
                {
                    "goal_id": goal["id"],
                    "action": "submit_evidence",
                    "payload": {
                        "kind": "task_artifact",
                        "criterion_ids": [crit_id],
                        "task_id": task_id,
                        "artifact_id": art_id,
                        "summary": "Widget report verified",
                    },
                },
            )
        )

    def step_verify(body: dict[str, Any]) -> Answer:
        # Read evidence id returned from previous tool call
        last_msg = body["messages"][-1]["content"][0]["content"]
        ev_id = json.loads(last_msg)["id"]
        return env.model.use(
            (
                "review_goal_criterion",
                {
                    "goal_id": goal["id"],
                    "action": "verify",
                    "criterion_id": crit_id,
                    "payload": {
                        "evidence_id": ev_id,
                        "rationale": "Verified from widget report",
                    },
                },
            )
        )

    def step_complete(body: dict[str, Any]) -> Answer:
        last_msg = body["messages"][-1]["content"][0]["content"]
        new_version = json.loads(last_msg)["version"]
        return env.model.use(
            (
                "manage_goal",
                {
                    "goal_id": goal["id"],
                    "action": "complete",
                    "payload": {"expected_version": new_version},
                },
            )
        )

    env.model.script = [
        step_submit,
        step_verify,
        step_complete,
        env.model.text("All criteria verified and goal completed."),
    ]
    _run_goal_cycle(env, loop)

    # Human decision answer was delivered in the woken cycle's user prompt
    assert any("Yes, use midnight blue." in p for p in captured_user_prompts)
    g_done = env.client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert g_done["state"] == "completed"
    assert g_done["verified_count"] == 1


def test_builtin_goal_turn_core_profile_keeps_verification_tools(env: Env) -> None:
    _local(env, container=False, model="qwen3", context_tokens=32_768)
    enable(env)
    loop = boot(env)
    _create_goal(env, title="Small context goal")

    offered_names: set[str] = set()

    def inspect_tools(body: dict[str, Any]) -> Answer:
        offered_names.update(t["function"]["name"] for t in body.get("tools") or [])
        return env.model.oa_text("Checked goal.")

    env.model.script = [inspect_tools]
    _run_goal_cycle(env, loop)
    assert {
        "list_artifacts",
        "read_artifact",
        "get_task_delivery",
        "retry_task",
        "unblock_task",
        "review_goal_criterion",
        "manage_goal",
    } <= offered_names


def test_a_goal_question_survives_the_daily_cap(env: Env) -> None:
    add_account(env, "primary", credential={"api_key": KEY_A})
    enable(env)
    loop = boot(env)
    goal = _create_goal(env)

    assert put_setting(env, "orchestrator.daily_budget_usd", 0.01).status_code == 200
    env.model.script = [
        env.model.use(
            (
                "manage_goal",
                {
                    "goal_id": goal["id"],
                    "action": "escalate",
                    "payload": {"question": "Blue or green?"},
                },
            )
        ),
        env.model.text("Asked a human.", tokens_in=5_000_000),
    ]
    _run_goal_cycle(env, loop)

    after = env.client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert [d["question"] for d in after["open_decisions"]] == ["Blue or green?"]
    assert after["state"] == "active"
