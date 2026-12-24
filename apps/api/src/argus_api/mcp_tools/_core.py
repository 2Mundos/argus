"""Core MCP server, middleware, HTTP forwarding and shared schema types."""

import asyncio
import functools
import inspect
import logging
import time
from base64 import b64decode
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import FunctionType
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpx2 as httpx
from argus_core.auth import Scope
from argus_core.conversations import CHAT_TURN_HEADER
from argus_core.goals import GOAL_CYCLE_HEADER
from argus_core.logging import current_req_id, log_context
from fastapi import FastAPI
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resources import TextResource
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_REQUEST
from starlette.types import ASGIApp, Receive, Send
from starlette.types import Scope as AsgiScope

from argus_api.auth import authenticate
from argus_api.errors import UnauthorizedError

INSTRUCTIONS = """\
Argus coordinates a fleet of agents. As a worker: claim_task, then work on it while
calling heartbeat (renews your leases) and report_progress (include a rough percent
when you can); finish with complete_task
or fail_task. Every task write needs the task's `attempt`; a 409 error means you no
longer hold the task, so stop working on it. If you need a human or orchestrator to
decide something, use ask_question (your task is paused until answered). Read the
knowledge pages listed with each claimed task before starting; search_knowledge for
more, and write_knowledge when you learn something others will need. Lease provider
credentials only after claiming a task, with runtime_providers, task_id and attempt.
If an account runs out of quota, report_account_exhausted (same claim and providers)
returns fallback metadata; call lease_account to receive the next credential.

As an orchestrator, work the inbox: get_inbox lists what waits (blocked, in review,
awaiting approval) with decision and artifact ids; list_decisions(view="detail") or
get_decision reads the questions (get_inbox(view="actionable") gives, per row,
who may answer, what each answer does, what it holds up and labelled evidence: hints
only, nothing is executed); list_artifacts, verify_artifact and read_artifact
check evidence; read_chat_attachment reads a file an admin attached to a chat; answer_decision or answer_decisions acts (give each answer a
request_id, so retries are safe); get_tasks(ids) reads the effects back. edit_task changes a task's title, spec,
acceptance, priority, capabilities, pins or dependencies (pass its `version`);
get_task_route explains a task's provider route and evidence before you re-pin it. To
assemble related tasks before any worker can claim them, create_task_draft each one
(depends_on_drafts links drafts) and publish_task_drafts them together. Lists
are paged: `total` counts every match, follow `next_cursor` while `has_more`. If a
tool you need is missing, say which and stop; do not script REST around it.

For the fleet: inspect_pool shows what each instance is proven to run (a fact's
`source`, or `unknown`); recycle_instance and drain_agent never interrupt claimed
work (recycle_instance(requeue=true) and release_task requeue it without costing an
attempt); admins change options with update_pool(expected_version=the pool's version).
get_agent_hygiene reports lost/gone aggregates and alerts; archive_agents (admin)
archives old lost/gone identities in bounded batches. wait_for_events(subject_type,
subject_id) waits for the change to happen instead of polling; then inspect_pool or
get_tasks reads back the effect. steer_task sends an instruction to the worker
holding a claimed task; it arrives on that worker's next heartbeat.

Orchestrators: read the skill at skill://argus-orchestrator/SKILL.md (also the
prompt "argus-orchestrator") before acting: what you must and must not do."""


log = logging.getLogger(__name__)

server = MCPServer("argus", version="0.1.0", instructions=INSTRUCTIONS)


ORCHESTRATOR_SKILL = (
    Path(__file__).parent.parent / "skills" / "argus-orchestrator" / "SKILL.md"
).read_text()


@server.prompt(
    name="argus-orchestrator",
    title="Argus orchestrator",
    description="Load the Argus orchestrator skill before running the fleet.",
)
def orchestrator_skill() -> str:
    return ORCHESTRATOR_SKILL


_app: FastAPI | None = None


WORKERS = frozenset({Scope.WORKER})


MANAGERS = frozenset({Scope.ORCHESTRATOR, Scope.ADMIN})


ADMINS = frozenset({Scope.ADMIN})


ANYONE = MANAGERS | WORKERS


audiences: dict[str, frozenset[Scope]] = {}


def _compact_schema(obj: Any, *, preserve_keys: bool = False) -> Any:
    """Drop Pydantic JSON Schema metadata (`title`, redundant `default: null`)
    without touching user-defined property or definition names."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if not preserve_keys and (k == "title" or (k == "default" and v is None)):
                continue
            out[k] = _compact_schema(
                v, preserve_keys=(not preserve_keys and k in ("properties", "$defs"))
            )
        return out
    if isinstance(obj, list):
        return [_compact_schema(v) for v in obj]
    return obj


def _logged[F: FunctionType](fn: F) -> F:
    """Bind `tool` (and a string `task_id` argument) and log one completion line.
    Arguments and results are never logged."""
    name = fn.__name__
    params = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        task_id = params.bind_partial(*args, **kwargs).arguments.get("task_id")
        started = time.monotonic()
        outcome = "ok"
        with log_context(
            tool=name, task_id=task_id if isinstance(task_id, str) else None
        ):
            try:
                return await fn(*args, **kwargs)
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except BaseException:
                outcome = "error"
                raise
            finally:
                log.log(
                    logging.WARNING if outcome == "error" else logging.INFO,
                    "mcp tool finished",
                    extra={
                        "fields": {
                            "outcome": outcome,
                            "duration_ms": round((time.monotonic() - started) * 1000),
                        }
                    },
                )

    return cast(F, wrapper)


def tool[F: FunctionType](audience: frozenset[Scope]) -> Callable[[F], F]:
    def register(fn: F) -> F:
        audiences[fn.__name__] = audience
        server.tool()(_logged(fn))
        registered = fn
        t = server._tool_manager.get_tool(fn.__name__)
        if t is not None:
            t.parameters = _compact_schema(t.parameters)
        return registered

    return register


async def _list_tools_for_caller(
    ctx: ServerRequestContext[Any, Any], call_next: CallNext
) -> HandlerResult:
    """Answer `tools/list` with only the tools the caller's scope can use."""
    result = await call_next(ctx)
    # The SDK hands middleware the serialized result; tests pin that shape.
    if ctx.method != "tools/list" or not isinstance(result, dict):
        return result
    headers = getattr(ctx.request, "headers", None) or {}
    scheme, _, token = headers.get("authorization", "").partition(" ")
    assert _app is not None
    try:
        if scheme.lower() != "bearer" or not token:
            raise UnauthorizedError("missing bearer token")
        async with _app.state.db.read() as conn:
            scope = (await authenticate(conn, token, now=_app.state.db.now())).scope
    except UnauthorizedError as exc:
        raise MCPError(INVALID_REQUEST, f"401 unauthorized: {exc}") from exc
    tools = [t for t in result["tools"] if scope in audiences[t["name"]]]
    return {**result, "tools": tools}


def bind(app: FastAPI) -> None:
    """Point the tools at the REST app they call into (set once at import)."""
    global _app
    _app = app


class SlashAlias:
    """Serve `/mcp` as well as `/mcp/`: some MCP clients do not follow a
    redirect on POST."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/mcp":
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
        await self.app(scope, receive, send)


class Endpoint:
    """The ASGI app mounted at /mcp. The SDK's session manager can run only once,
    so each app lifespan builds a fresh one (`async with endpoint.running()`)."""

    def __init__(self) -> None:
        self._app: ASGIApp | None = None

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        self._app = _build()
        async with server.session_manager.run():
            yield
        self._app = None

    async def __call__(self, scope: AsgiScope, receive: Receive, send: Send) -> None:
        if self._app is None:
            raise RuntimeError("MCP endpoint used outside the app lifespan")
        await self._app(scope, receive, send)


endpoint = Endpoint()


def allowed_mcp_hosts(public_url: str | None) -> tuple[list[str], list[str]]:
    """Host/Origin allowlist for MCP DNS-rebinding protection."""
    hosts = [
        "localhost",
        "localhost:*",
        "127.0.0.1",
        "127.0.0.1:*",
        "[::1]",
        "[::1]:*",
        "host.docker.internal",
        "host.docker.internal:*",
    ]
    origins = [
        "http://localhost",
        "http://localhost:*",
        "https://localhost",
        "https://localhost:*",
        "http://127.0.0.1",
        "http://127.0.0.1:*",
        "https://127.0.0.1",
        "https://127.0.0.1:*",
        "http://[::1]",
        "http://[::1]:*",
        "https://[::1]",
        "https://[::1]:*",
        "http://host.docker.internal",
        "http://host.docker.internal:*",
        "https://host.docker.internal",
        "https://host.docker.internal:*",
    ]
    if public_url:
        parsed = urlsplit(public_url)
        host = parsed.hostname
        if host:
            if parsed.port:
                hosts.append(f"{host}:{parsed.port}")
                origins.append(f"{parsed.scheme}://{host}:{parsed.port}")
            else:
                hosts.append(host)
                hosts.append(f"{host}:*")
                origins.append(f"{parsed.scheme}://{host}")
                origins.append(f"{parsed.scheme}://{host}:*")
            # Containers often reach a local Argus as host.docker.internal:PORT.
            if host in ("localhost", "127.0.0.1", "::1", "host.docker.internal"):
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                hosts.append(f"host.docker.internal:{port}")
                origins.append(f"{parsed.scheme}://host.docker.internal:{port}")
    return hosts, origins


def _build() -> ASGIApp:
    public_url = None
    if _app is not None and hasattr(_app.state, "settings"):
        public_url = _app.state.settings.public_url
    hosts, origins = allowed_mcp_hosts(public_url)
    return server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=origins,
        ),
    )


async def _call(
    ctx: Context,
    method: str,
    path: str,
    *,
    json: Any = None,
    params: dict[str, Any] | None = None,
    content: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    raw = ((ctx.headers or {}).get("authorization") or "").strip()
    if not raw:
        raise ToolError(
            "missing token: connect with the header 'Authorization: Bearer <token>'"
        )
    # The REST layer authenticates through HTTPBearer, which requires the scheme.
    # Forward the header verbatim, only adding "Bearer " when the client sent a
    # bare token, so the downstream call is authenticated instead of rejected.
    auth = raw if raw.lower().startswith("bearer ") else f"Bearer {raw}"
    # The built-in runtime's turn id (builtin-orchestrator 3.6): transport
    # metadata, never a tool argument; REST honours it only for that agent.
    turn = (ctx.headers or {}).get(CHAT_TURN_HEADER.lower())
    if turn:
        headers = {CHAT_TURN_HEADER: turn, **(headers or {})}
    goal_cycle = (ctx.headers or {}).get(GOAL_CYCLE_HEADER.lower())
    if goal_cycle:
        headers = {GOAL_CYCLE_HEADER: goal_cycle, **(headers or {})}
    req_id = current_req_id()
    if req_id:
        headers = {"X-Request-ID": req_id, **(headers or {})}
    assert _app is not None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app), base_url="http://argus", timeout=60
    ) as client:
        res = await client.request(
            method,
            "/api" + path,
            json=json,
            params={k: v for k, v in (params or {}).items() if v is not None},
            content=content,
            headers={"Authorization": auth, **(headers or {})},
        )
    if not res.content:
        body = None
    elif res.headers.get("content-type", "").startswith("text/plain"):
        body = res.text
    else:
        body = res.json()
    if res.is_error:
        raise ToolError(_describe(res.status_code, body))
    return body


def _describe(status: int, body: Any) -> str:
    detail = body.get("detail") if isinstance(body, dict) else body
    if isinstance(detail, dict):
        text = f"{status} {detail.get('code')}: {detail.get('message')}"
        if detail.get("details"):
            text += " | " + "; ".join(map(str, detail["details"]))
        return text
    if isinstance(detail, list):  # request validation
        return f"{status} invalid arguments: " + "; ".join(
            f"{'.'.join(map(str, e.get('loc', [])[1:]))}: {e.get('msg')}"
            for e in detail
        )
    return f"{status}: {detail}"


ViewArg = Literal["summary", "detail"]


TaskViewArg = Literal["summary", "detail", "compact"]


QueueState = Literal["blocked", "claimed", "ready", "in_review", "awaiting_approval"]


InboxState = Literal["blocked", "in_review", "awaiting_approval", "pending", "claimed"]


TaskStateArg = Literal[
    "awaiting_approval",
    "pending",
    "ready",
    "claimed",
    "blocked",
    "in_review",
    "succeeded",
    "failed",
    "cancelled",
]


DecisionKindArg = Literal["question", "approval", "review", "policy", "knowledge"]


ArtifactRole = Literal[
    "report", "delegate_report", "policy_snapshot", "qa_receipt", "other"
]


def _attachment_bytes(content: str | None, content_base64: str | None) -> bytes:
    """Decode an attachment, checking the size before any encode or decode. Errors
    never quote the content."""
    assert _app is not None
    limit: int = _app.state.settings.artifact_max_bytes
    too_large = ToolError(f"413 too_large: artifact exceeds the {limit}-byte limit")
    if content is not None:
        if len(content) > limit:  # every character is at least one UTF-8 byte
            raise too_large
        try:
            data = content.encode()  # at most 4 * limit bytes
        except UnicodeEncodeError:
            raise ToolError("content is not valid UTF-8 text") from None
    else:
        assert content_base64 is not None
        if len(content_base64) > 4 * -(-limit // 3):  # longest base64 of `limit`
            raise too_large
        try:
            data = b64decode(content_base64, validate=True)
        except ValueError:
            raise ToolError("content_base64 is not valid base64") from None
    if len(data) > limit:
        raise too_large
    return data


server.add_resource(
    TextResource(
        uri="skill://argus-orchestrator/SKILL.md",
        name="argus-orchestrator",
        title="Argus orchestrator skill",
        description="What an orchestrator can and must do with the Argus tools.",
        mime_type="text/markdown",
        text=ORCHESTRATOR_SKILL,
    )
)


server.middleware.append(_list_tools_for_caller)
