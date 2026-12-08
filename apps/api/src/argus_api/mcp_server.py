"""MCP endpoint for agents (worker lifecycle 3.7), served at /mcp/.

Every tool is a thin call to the REST API, made in-process with the agent's own
bearer token. Scopes, validation, leases, and errors therefore behave exactly
as over HTTP; this module holds no state or logic of its own.

Connect with `Authorization: Bearer <agent token>` (or an admin token for the
orchestrator-style tools).
"""

from base64 import b64decode
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import FunctionType
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx2 as httpx
from argus_core.auth import Scope
from argus_core.continuation import (
    ChecklistReport,
    ContinuationUpdate,
    ObservationRequest,
)
from argus_core.conversations import CHAT_TURN_HEADER
from argus_core.task_drafts import PublishItem, TaskDraftBody
from argus_core.task_edit import TaskChanges
from argus_core.tasks import Deliverable, ExecutorModel, HarnessModel
from fastapi import FastAPI
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resources import TextResource
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_REQUEST
from pydantic import BaseModel, Field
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

server = MCPServer("argus", version="0.1.0", instructions=INSTRUCTIONS)

# The orchestrator skill, in the Agent Skills format (SKILL.md), served as an MCP
# resource and as a prompt so any connected client can load it (MCP operations 3.4).
ORCHESTRATOR_SKILL = (
    Path(__file__).parent / "skills" / "argus-orchestrator" / "SKILL.md"
).read_text()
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


@server.prompt(
    name="argus-orchestrator",
    title="Argus orchestrator",
    description="Load the Argus orchestrator skill before running the fleet.",
)
def orchestrator_skill() -> str:
    return ORCHESTRATOR_SKILL


_app: FastAPI | None = None

# Who a tool is listed to (MCP operations 3.4). Listing is not access control:
# every call is still decided by the REST endpoint it forwards to.
WORKERS = frozenset({Scope.WORKER})
MANAGERS = frozenset({Scope.ORCHESTRATOR, Scope.ADMIN})
ADMINS = frozenset({Scope.ADMIN})
ANYONE = frozenset(Scope)
audiences: dict[str, frozenset[Scope]] = {}


def tool[F: FunctionType](audience: frozenset[Scope]) -> Callable[[F], F]:
    def register(fn: F) -> F:
        audiences[fn.__name__] = audience
        return server.tool()(fn)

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


server.middleware.append(_list_tools_for_caller)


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


class Lease(BaseModel):
    task_id: str
    attempt: int
    activity_at: datetime | None = None


class Runtime(BaseModel):
    worker_version: str | None = None
    engine: str | None = None
    executor: str | None = None
    features: list[str] = []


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


# -- working on tasks ---------------------------------------------------------------


@tool(WORKERS)
async def report_execution_route(
    ctx: Context,
    task_id: str,
    attempt: int,
    generation: int,
    action: Literal["applied", "advance"],
    stopped: bool = False,
    failed_role: Literal["harness", "executor"] = "harness",
    reason: Literal[
        "quota",
        "provider_unavailable",
        "auth_missing",
        "auth_expired",
        "not_installed",
        "model_not_served",
        "provider_protocol",
        "provider_transport",
    ]
    | None = None,
) -> dict:
    """Acknowledge the claimed execution generation; advance only after stopping its complete runtime. Never substitute one layer."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/execution",
        json={
            "attempt": attempt,
            "generation": generation,
            "action": action,
            "stopped": stopped,
            "failed_role": failed_role,
            "reason": reason,
        },
    )


@tool(WORKERS)
async def claim_task(
    ctx: Context,
    capabilities: list[str] | None = None,
    wait_s: float = 20,
    runtime_providers: list[str] | None = None,
) -> dict:
    """Claim the next task you can do, waiting up to wait_s seconds (max 30) for one.
    `runtime_providers` are the account providers you can apply; a task restricted to
    other providers (account_providers) is skipped and stays ready.
    Returns the task (keep its `id` and `attempt`) with `knowledge_refs`: pages to
    read first. `steer_unknown` > 0 means that many operator steers sent to the
    previous attempt were never confirmed: they may or may not have been applied, so
    check the work rather than assume either way. Returns {"task": null} when nothing
    became ready."""
    task = await _call(
        ctx,
        "POST",
        "/tasks/claim",
        json={
            "capabilities": capabilities or [],
            "wait_s": wait_s,
            "runtime_providers": runtime_providers or [],
        },
    )
    return {"task": task}


@tool(WORKERS)
async def heartbeat(
    ctx: Context,
    leases: list[Lease] | None = None,
    runtime: Runtime | None = None,
    steer_acks: list[str] | None = None,
) -> dict:
    """Prove you are alive and renew the leases on tasks you hold. Call it at least
    every heartbeat_interval_s (30 s). If a lease comes back rejected, stop working on
    that task. If state is "draining", finish your task and then call leave.
    `runtime` reports what you run (worker_version, engine, executor, features), if known.
    `steers` in the answer are operator instructions to inject; send their ids back as
    `steer_acks` once injected. A steer stays listed until you ack it or the attempt
    ends; de-duplicate by id."""
    body: dict[str, Any] = {
        "leases": [lease.model_dump() for lease in leases or []],
        "steer_acks": steer_acks or [],
    }
    if runtime is not None:
        body["runtime"] = runtime.model_dump()
    return await _call(ctx, "POST", "/agents/me/heartbeat", json=body)


@tool(ANYONE)
async def get_task(ctx: Context, task_id: str) -> dict:
    """Read a task: spec, acceptance criteria, state, attempt, clarifications."""
    return await _call(ctx, "GET", f"/tasks/{task_id}")


@tool(MANAGERS)
async def get_task_log(
    ctx: Context,
    task_id: str,
    attempt: int | None = None,
    after: int | None = None,
    limit: int = 200,
) -> dict:
    """Read the live output log of a task attempt (default: the current one), as the
    dashboard's "Ao vivo" panel shows it: {attempt, lines: [{seq, source, at, line}],
    last_seq}. Without `after` you get the newest `limit` lines (max 1000); pass
    `after`=last_seq to read on. Secrets are redacted. Workers read leased tasks only."""
    return await _call(
        ctx,
        "GET",
        f"/tasks/{task_id}/log",
        params={"attempt": attempt, "after": after, "limit": limit},
    )


@tool(MANAGERS)
async def get_task_cost(ctx: Context, task_id: str) -> dict:
    """What a task has spent: {pricing, totals, partial, provisional, known_cost_usd,
    by_attempt, budget_usd, budget_state}. Costs are estimates at API rates; `partial`
    means unpriced or unreported runs, so the true figure may be higher. `provisional`
    is in-flight executor usage not yet final (a lower bound). Workers read leased
    tasks only."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/cost")


@tool(MANAGERS)
async def get_task_changes(
    ctx: Context, task_id: str, attempt: int | None = None
) -> dict:
    """Read what a task attempt (default: the current one) has changed in its
    workspace, as the dashboard's Changes panel shows it: {branch, base, head,
    commits, files: [{path, status, added, deleted, binary}], untracked, patch,
    truncated, at}. 404 no_changes when the worker has posted none. Secrets are
    redacted. Workers read leased tasks only."""
    return await _call(
        ctx, "GET", f"/tasks/{task_id}/changes", params={"attempt": attempt}
    )


@tool(ANYONE)
async def get_tasks(
    ctx: Context, ids: list[str], view: TaskViewArg = "summary"
) -> dict:
    """Read up to 50 tasks in one call, in the order given; unknown ids come back in
    `missing`. view=summary (default) has ids and state, text cut to 300 chars, no
    models; view=detail adds spec and result (long text cut, see `truncated`);
    view=compact keeps only id, title, state, attempt, progress and timestamps."""
    return await _call(
        ctx, "GET", "/tasks", params={"ids": ",".join(ids), "view": view}
    )


@tool(MANAGERS)
async def get_queue(
    ctx: Context,
    project: str | None = None,
    states: list[QueueState] | None = None,
) -> dict:
    """Live work in one read: every blocked, claimed, ready, in-review and
    awaiting-approval task (never finished or pending ones; at most 200, then
    `truncated`), each with attempt, failures, max_attempts, block_reason, title and
    its open decision {id (full), kind, question cut to 300 chars}, plus
    `totals_by_state`."""
    return await _call(
        ctx, "GET", "/tasks/queue", params={"project": project, "state": states}
    )


@tool(MANAGERS)
async def get_task_recovery(ctx: Context, task_id: str) -> dict:
    """Where a task's worker left its work, per attempt: agent id, instance id and the
    workspace-cleanup ledger rows (status, reason, archive_path) with the archive
    manifest summary per repo (branch, head, local_commits, has_wip, staged, unstaged
    and untracked counts, files with bytes and sha256, `verified` from re-hashing the
    stored files), plus the task's non-policy artifacts. Metadata only, no file bytes."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/recovery")


@tool(MANAGERS)
async def list_workspace_preservations(ctx: Context, task_id: str) -> list[dict]:
    """A task's verified workspace preservations on the node's recovery store, newest
    first: preservation_id, verified, attempt, agent_id, source_instance_id,
    preserved_at, has_wip, branch. Metadata only, no file bytes. 422 when the task's
    pool has no recovery directory or the task has no nanoclaw pool."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/workspace-preservations")


@tool(ADMINS)
async def preserve_task_workspace(
    ctx: Context,
    task_id: str,
    attempt: int,
    source_instance_id: str | None = None,
) -> dict:
    """Preserve one attempt's task workspace from its instance directory into the
    pool's recovery store (admin). Returns task_id, preservation_id, attempt,
    source_instance_id and has_wip; no file bytes. The source is not changed."""
    body: dict[str, Any] = {"attempt": attempt}
    if source_instance_id is not None:
        body["source_instance_id"] = source_instance_id
    return await _call(
        ctx, "POST", f"/tasks/{task_id}/workspace-preservations", json=body
    )


@tool(MANAGERS)
async def get_task_graph(
    ctx: Context, project: str, include_done: bool = False
) -> dict:
    """A project's task graph in one snapshot: `nodes` (id, title, state, kind,
    priority, block_reason, failed_dependencies) and `edges` ({from, to}: `to`
    waits for `from`), at most 500 nodes newest first with their dependencies;
    `truncated` says some were left out. Archived and long-succeeded tasks are
    left out unless include_done=true."""
    return await _call(
        ctx,
        "GET",
        f"/projects/{project}/task-graph",
        params={"include_done": include_done or None},
    )


@tool(ANYONE)
async def list_artifacts(
    ctx: Context,
    task_id: str,
    attempt: int | None = None,
    role: ArtifactRole | None = None,
) -> list[dict]:
    """A task's artifacts: name, attempt, role, size, sha256, and `in_result` (the
    task's result lists it). Metadata only; read_artifact for content."""
    return await _call(
        ctx,
        "GET",
        f"/tasks/{task_id}/artifacts",
        params={"attempt": attempt, "role": role},
    )


@tool(MANAGERS)
async def read_chat_attachment(
    ctx: Context,
    conversation_id: str,
    attachment_id: str,
    offset: int = 0,
    max_bytes: int = 16384,
) -> dict:
    """Read a file an admin attached to a chat. Text and JSON come back as UTF-8
    from byte `offset` (max_bytes ≤ 65536); continue from `next_offset`. Other
    types: `binary` true and `content_base64` of that slice. Not a way to send
    chat — only to read a file already on a message."""
    return await _call(
        ctx,
        "GET",
        f"/conversations/{conversation_id}/attachments/{attachment_id}/text",
        params={"offset": offset, "max_bytes": max_bytes},
    )


@tool(ANYONE)
async def read_artifact(
    ctx: Context, artifact_id: str, offset: int = 0, max_bytes: int = 16384
) -> dict:
    """Read a text or JSON artifact as UTF-8 from byte `offset` (max_bytes ≤ 65536);
    continue from `next_offset` until it is null. Other media types: `binary` true."""
    return await _call(
        ctx,
        "GET",
        f"/artifacts/{artifact_id}/text",
        params={"offset": offset, "max_bytes": max_bytes},
    )


@tool(MANAGERS)
async def verify_artifact(ctx: Context, artifact_id: str) -> dict:
    """Re-hash an artifact's stored bytes against its recorded size and SHA-256.
    `ok` means the bytes are intact, not that the content is acceptable."""
    return await _call(ctx, "POST", f"/artifacts/{artifact_id}/verify")


@tool(WORKERS)
async def report_progress(
    ctx: Context,
    task_id: str,
    attempt: int,
    message: str,
    percent: int | None = None,
    kind: str | None = None,
    data: dict | None = None,
) -> dict:
    """Post a short progress note shown to humans (at most one per 10 s). It also
    renews your lease. Pass `percent` (0-100) when you can estimate how much of the
    task is done; the card keeps the last reported value until you send a new one.
    Optional `kind` marks a milestone: commit_created
    {branch, sha}, pr_opened {number, url}, ci_running|ci_passed|ci_failed {sha},
    gate_failed {gate}, waiting_input, waiting {on, ref, since}; a milestone is not limited unless its kind repeats."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/progress",
        json={
            "attempt": attempt,
            "message": message,
            "percent": percent,
            "kind": kind,
            "data": data,
        },
    )


@tool(WORKERS)
async def append_task_log(
    ctx: Context,
    task_id: str,
    attempt: int,
    lines: list[str],
    source: Literal["worker", "delegate"] = "worker",
) -> dict:
    """Append output lines to the live log of the attempt you hold: up to 200 lines
    per batch and one batch per second per source. Secrets are redacted before they
    are stored. Returns {accepted, last_seq, output_at}."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/log",
        json={"attempt": attempt, "source": source, "lines": lines},
    )


@tool(WORKERS)
async def report_task_models(
    ctx: Context,
    task_id: str,
    attempt: int,
    executions: list[dict] | None = None,
    selections: list[dict] | None = None,
    execution_generation: int | None = None,
) -> dict:
    """Report which models ran for your task attempt, in two separate layers:
    `harness` (your agent runtime) and `delegate` (a CLI implementer). Each execution
    has a unique `key`, `layer`, `state` (selected|running|succeeded|failed|cancelled)
    and optional runtime/engine/executor/provider/requested_model/configured_model/
    observed_model + `evidence` (reported_by_runtime|cli_output|provider_response;
    never claim an observed model from config), policy_revision, account_id,
    delegation_id, run_key, resumed_from, error_code, started_at (omit if the model
    never started), ended_at. Each selection has `key`, `layer`, `kind` (initial|
    account_switch|model_switch|provider_switch|executor_switch|retry_no_fallback),
    `reason_code` (priority|availability|compatibility|context|quota|error|policy),
    a short `explanation`, from_*/to_* model/provider/executor/account_id,
    alternatives, execution_key, outcome. Re-sending a key completes it; it never
    overwrites. Never include credentials or prompts."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/models",
        json={
            "attempt": attempt,
            "executions": executions or [],
            "selections": selections or [],
            "execution_generation": execution_generation,
        },
    )


@tool(MANAGERS)
async def get_task_models(ctx: Context, task_id: str) -> dict:
    """Which models ran for a task, per layer (harness vs delegate): every execution
    across attempts with requested/configured/observed model and evidence, plus the
    selection and fallback timeline. An unreported model is null / not_reported."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/models")


@tool(MANAGERS)
async def get_agent_models(ctx: Context, agent_id: str) -> dict:
    """A worker's latest model per layer and its recent runs, with evidence."""
    return await _call(ctx, "GET", f"/agents/{agent_id}/models")


@tool(WORKERS)
async def complete_task(
    ctx: Context,
    task_id: str,
    attempt: int,
    summary: str,
    data: dict | None = None,
    artifacts: list[str] | None = None,
    account_id: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: float | None = None,
    checklist: list[ChecklistReport] | None = None,
) -> dict:
    """Finish the task. `summary` says what you did (Markdown); `data` must match the
    task kind's result schema if it has one; `artifacts` are ids from
    upload_text_artifact. Report token usage and the account you used, if known.
    `checklist` reports each acceptance item of the task's continuation contract by id
    (status done needs evidence); any item not done sends the result to review instead
    of success."""
    usage = {
        "account_id": account_id,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
    }
    result: dict[str, Any] = {
        "summary": summary,
        "data": data,
        "artifacts": artifacts or [],
        "checklist": [c.model_dump(mode="json") for c in checklist or []],
    }
    if any(v is not None for v in usage.values()):
        result["usage"] = usage
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/complete",
        json={"attempt": attempt, "result": result},
    )


@tool(WORKERS)
async def fail_task(ctx: Context, task_id: str, attempt: int, error: str) -> dict:
    """Give up on the task, explaining why. It is retried (by you or another agent)
    until it runs out of attempts."""
    return await _call(
        ctx, "POST", f"/tasks/{task_id}/fail", json={"attempt": attempt, "error": error}
    )


@tool(WORKERS)
async def ask_question(
    ctx: Context,
    task_id: str,
    attempt: int,
    question: str,
    options: list[str] | None = None,
    audience: Literal["any", "orchestrator", "human"] = "any",
    category: Literal["decision", "assistance"] = "decision",
    resource: str | None = None,
) -> dict:
    """Ask for a real choice of scope, cost or permission that you cannot make yourself.
    Your attempt stays claimed and the session stays open until someone answers; the
    answer is injected as a steer, recorded as an effective decision and in the
    spec's "Clarifications" history. Never ask whether to run a gate, accept a
    partial result or verify merged work: resolve facts within your authorization.
    A missing tool, credential or service is `category="assistance"` with the
    `resource` name: it goes to the orchestrator (never a human) and is not a
    decision about the goal. 409 already_answered: the question has an effective
    answer (in the message). 409 already_paused: the claim is already paused."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/ask",
        json={
            "attempt": attempt,
            "question": question,
            "options": options,
            "audience": audience,
            "category": category,
            "resource": resource,
        },
    )


@tool(MANAGERS)
async def get_task_continuation(ctx: Context, task_id: str) -> dict:
    """The continuation contract of a task: phase (implement | resume | reconcile | qa |
    close_evidence), known branch/PR/commit artifacts with provenance and observation
    time, preserved WIP, the last interruption, the checklist with evidence, effective
    decisions (newest first) and `gaps` (what Argus does not know: unknown is not
    absent). Merged is not accepted: pending items stay pending."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/continuation")


@tool(MANAGERS)
async def get_task_route(ctx: Context, task_id: str) -> dict:
    """Read-only: why a task ran where it did and what it would use now. State, pins,
    account_providers, the resolved engine providers/account, the current attempt's
    executions (provider, account_id, error_code) and redacted `error` (current attempt only; an earlier attempt's is `previous_failure` with its attempt and time), per-provider
    accounts (usable | exhausted | disabled; copilot unsupported) and the worker's
    readiness. gateway_access and executor_binary stay `unknown` unless an attempt
    reported denied/missing: an available account never proves agent access. Fix a
    blocked task's route with edit_task."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/route")


@tool(MANAGERS)
async def task_resumability_preflight(
    ctx: Context,
    task_id: str,
    expected_attempt: int | None = None,
    expected_version: str | None = None,
) -> dict:
    """Read-only resumability preflight for a task: attempt/lease state, WIP class
    (published vs local_only vs unknown), and whether shared attachments are currently
    available by re-reading size and SHA-256. Recorded metadata and historical
    receipts do not prove current availability. Grants nothing: no merge, deploy or
    Production access. Optional expected_attempt / expected_version make a mismatch
    `stale` instead of describing a newer state. The REST route enforces the task
    read rule (managers global; workers only tasks they hold or held)."""
    return await _call(
        ctx,
        "GET",
        f"/tasks/{task_id}/resumability",
        params={
            "expected_attempt": expected_attempt,
            "expected_version": expected_version,
        },
    )


@tool(MANAGERS)
async def get_task_process(ctx: Context, task_id: str) -> dict:
    """Refresh and read the task's delivery process: effective policy (source and
    revision per field), steps with skip, wait or block reasons, and next_action."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/process")


@tool(MANAGERS)
async def get_task_delivery(ctx: Context, task_id: str) -> dict | None:
    """Bounded read-only delivery projection for a task's PR (inbox review evidence).
    Top-level: pr, pr_state (open|merged|closed|unknown; unknown means unread, not open),
    merged_at, checked_at, flags, accept_decision_id / accept_blocked.
    Additive: task, head/base (source+sha+checked_at), merge, exact-head checks/statuses
    (pending|skipped|failed|…), checks_combined, required_gates (null when unknown),
    review evidence, checklist and authorization separately, stale, partial, disclosures.
    Green checks do not authorize merge; merge is not acceptance. null: no unambiguous PR."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/delivery")


@tool(ANYONE)
async def get_task_prerequisites(
    ctx: Context, task_id: str, expected_base: str | None = None
) -> dict:
    """Evidence for each direct dependency of a task: whether it is forge-merged
    (optionally on expected_base) or has a listed artifact re-verified on disk.
    task_succeeded is reported separately and is never folded into verdict.
    enforced is always false; depends_on semantics are unchanged. unknown when the
    forge or artifact cannot be read — never inferred from titles or closed PRs."""
    return await _call(
        ctx,
        "GET",
        f"/tasks/{task_id}/prerequisites",
        params={"expected_base": expected_base},
    )


@tool(WORKERS)
async def report_observations(
    ctx: Context, task_id: str, attempt: int, observations: ObservationRequest
) -> dict:
    """Report what you saw of the live system for the task you hold: artifact state
    (PR open/merged/closed, head sha), environment readiness per resource
    (installed, credential_usable, reachable, permitted, validated) and preserved WIP.
    Idempotent; Argus stores it with runtime provenance and flags contradictions."""
    body = observations.model_dump(mode="json", exclude_none=True)
    body["attempt"] = attempt
    return await _call(ctx, "POST", f"/tasks/{task_id}/observations", json=body)


@tool(MANAGERS)
async def update_task_continuation(
    ctx: Context, task_id: str, update: ContinuationUpdate
) -> dict:
    """Settle continuation facts the runtime cannot: phase, artifacts, WIP, checklist
    items and evidence, environment status, decisions to retire. Pass the contract's
    `revision` as expected_revision (409 stale_continuation otherwise). Recorded with
    orchestrator provenance and audited."""
    return await _call(
        ctx,
        "PATCH",
        f"/tasks/{task_id}/continuation",
        json=update.model_dump(mode="json", exclude_none=True),
    )


@tool(MANAGERS)
async def reconcile_task_pr(
    ctx: Context,
    task_id: str,
    repository: str,
    number: int,
    head_sha: str,
    reason: str,
    follow_up_of: str | None = None,
    expected_head_sha: str | None = None,
) -> dict:
    """Bind a PR the worker opened but never reported (e.g. a task failed
    deliverable_missing while its PR existed). repository is the project's
    https://host/owner/repo; head_sha the exact 40-char lowercase head you expect.
    Argus reads the forge and refuses another repository (pr_wrong_repository), a
    moved head (pr_stale_head) or an unreadable PR (pr_unverified). Evidence only:
    the task's state is unchanged and no gate is waived. A failed task whose PR merged
    goes on with reconcile_task_delivery; otherwise retry_task. Replays are no-ops;
    another head for a bound PR is pr_already_bound unless expected_head_sha names the
    bound head (compare-and-set advance; else pr_stale_binding). follow_up_of (an
    earlier task of the project that delivered this PR) declares this task a follow-up
    that updates that PR, so a PR older than the task is its deliverable."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/reconcile-pr",
        json={
            "repository": repository,
            "number": number,
            "head_sha": head_sha,
            "reason": reason,
            "follow_up_of": follow_up_of,
            "expected_head_sha": expected_head_sha,
        },
    )


@tool(MANAGERS)
async def reconcile_task_delivery(
    ctx: Context,
    task_id: str,
    repository: str,
    number: int,
    head_sha: str,
    attempt: int,
    failure_event_id: int,
    reason: str,
) -> dict:
    """Take a task that failed deliverable_missing to in_review once its PR merged.
    Bind the PR with reconcile_task_pr first. attempt is the task's attempt and
    failure_event_id the id of the event that failed it (both from get_task and its
    events). Argus checks the failure (stale_failure,
    failure_not_deliverable_missing, task_not_failed), the binding (pr_not_bound,
    pr_ambiguous) and the forge (pr_not_merged, pr_stale_head, pr_branch_mismatch,
    pr_unverified). The review decision still decides: this never accepts, retries or
    changes the checklist. Replays are no-ops."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/reconcile-delivery",
        json={
            "repository": repository,
            "number": number,
            "head_sha": head_sha,
            "attempt": attempt,
            "failure_event_id": failure_event_id,
            "reason": reason,
        },
    )


@tool(ANYONE)
async def create_task(
    ctx: Context,
    title: str,
    project: str | None = None,
    spec: str = "",
    kind: str = "generic",
    parent_id: str | None = None,
    depends_on: list[str] | None = None,
    required_capabilities: list[str] | None = None,
    priority: int | None = None,
    acceptance: list[str] | None = None,
    knowledge: list[str] | None = None,
    difficulty: Literal["trivial", "simple", "standard", "hard"] | None = None,
    difficulty_source: Literal["declared", "inferred"] | None = None,
    complexity: Literal["trivial", "standard", "hard"] | None = None,
    account_providers: list[str] | None = None,
    harness_model: HarnessModel | None = None,
    executor_model: ExecutorModel | None = None,
    harness_account: str | None = None,
    deliverable: Deliverable | None = None,
    budget_usd: float | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Create a task. Workers may only create subtasks of a task they hold (set
    parent_id; the project is inherited). Orchestrators create any task and must name
    a real project (not `global`, which holds only knowledge and settings).
    When the project has a repository configured on the pool, the worker gets a
    checkout before the model runs without you setting any capability (project code
    availability spec). Set `repository:write` only when the task may push, publish
    commits, or open or update PRs. Omitted deliverable, priority, difficulty,
    required_capabilities and budget_usd take the project's task defaults
    (get_settings {project}, task_default_*), then the global ones.
    `deliverable` is what the task must leave behind: response (built-in: a
    summary), knowledge (a page written), artifact (a file listed in the result),
    subtasks (at least one child), branch (pushed), pr_open, pr_green (open with
    passing checks) or pr_merged. The branch and pr_* values need
    `required_capabilities` with repository:write and a project that has a repository
    at create time (422 deliverable_capability or deliverable_repository); completing
    without the evidence is refused (422 deliverable_missing), and a pr_green or
    pr_merged task is accepted only once the forge shows it (409 deliverable_unmet or
    deliverable_unverified). `knowledge` pins pages the claiming agent should read. `difficulty`:
    "trivial" (a copy change, a typo) or "simple" take the cheap Cursor executor
    (composer-2.5), trivial first on the node's local model with the cloud as the
    fallback; "standard" (the default) the Claude or Codex executor; "hard"
    (architecture, data migration, security, several services) the strong model (Opus).
    Omitted with no default, Argus infers one conservatively from the title and spec.
    `difficulty_source` is "declared" by default; send "inferred" when the level is
    your suggestion (editable later). A failed attempt for context overflow or a
    failed verification raises it one level. `complexity` is the deprecated name
    (trivial | standard | hard) and is used only when `difficulty` is absent.
    `account_providers` (e.g. ["local"]) restricts the task to those engine account
    providers; leave it out for no restriction. `harness_model` ({engine: claude |
    codex, model}) and `executor_model` ({executor: claude | codex | agent, model})
    pin the engine/executor and its model for every attempt, with no fallback chain;
    the task then only runs on that provider's accounts. Leave them out to follow
    the model policy. `harness_account` (an account id or name, e.g. "strata-local"
    or a custom OpenRouter account) pins the engine lease to that one account: the
    task waits as awaiting_quota while it cannot serve and never runs on another.
    Local and custom accounts bring their own model, so pair them with no
    harness_model; a local (Strata) harness delegates only to the Cursor agent.
    `budget_usd` (at most 10000) caps the estimated spend. Pass `idempotency_key` when you may retry: the
    same key and arguments return the task the first call created instead of a
    duplicate."""
    body: dict[str, Any] = {
        "title": title,
        "project": project,
        "spec": spec,
        "kind": kind,
        "parent_id": parent_id,
        "depends_on": depends_on or [],
        "acceptance": acceptance or [],
        "knowledge": knowledge or [],
    }
    if priority is not None:
        body["priority"] = priority
    if required_capabilities is not None:
        body["required_capabilities"] = required_capabilities
    if difficulty is not None or complexity is not None:
        body["difficulty"] = difficulty or complexity
    if difficulty_source is not None:
        body["difficulty_source"] = difficulty_source
    if account_providers is not None:
        body["account_providers"] = account_providers
    if harness_model is not None:
        body["harness_model"] = harness_model.model_dump()
    if executor_model is not None:
        body["executor_model"] = executor_model.model_dump()
    if harness_account is not None:
        body["harness_account"] = harness_account
    if deliverable is not None:
        body["deliverable"] = deliverable.value
    if budget_usd is not None:
        body["budget_usd"] = budget_usd
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
    return await _call(ctx, "POST", "/tasks", json=body, headers=headers)


@tool(WORKERS)
async def upload_text_artifact(
    ctx: Context,
    task_id: str,
    attempt: int,
    name: str,
    content: str,
    media_type: str = "text/plain",
    role: ArtifactRole | None = None,
) -> dict:
    """Attach a text file (report, diff, log, notes) to the task you hold. Pass the
    returned id in complete_task's `artifacts`. Names: letters, digits, . _ -
    `role`: report (yours), delegate_report (a delegate's original), policy_snapshot,
    qa_receipt, other."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/artifacts",
        params={"attempt": attempt, "name": name, "role": role},
        content=content.encode(),
        headers={"Content-Type": media_type},
    )


@tool(MANAGERS)
async def attach_artifact(
    ctx: Context,
    task_id: str,
    name: str,
    content: str | None = None,
    content_base64: str | None = None,
    media_type: str = "text/plain",
    role: ArtifactRole | None = None,
    share_with_workers: bool = False,
    expected_sha256: str | None = None,
) -> dict:
    """Attach evidence to any task without a lease: pass text as `content` or binary
    (screenshot, ZIP) as `content_base64`. Returns the artifact (id, name, media_type,
    size, sha256, source "attachment"), never its bytes. Immutable; names: letters,
    digits, . _ - Only orchestrators and admins can read attachments, unless
    `share_with_workers` is true: then any worker leased on the task can list,
    verify and read it as a task input. `expected_sha256` (64 lowercase hex): a
    different hash of the decoded bytes is 422 integrity_mismatch and attaches
    nothing. For small text only: upload anything you would have to transcribe
    with scripts/attach_artifact.py instead."""
    if (content is None) == (content_base64 is None):
        raise ToolError("pass exactly one of content or content_base64")
    data = _attachment_bytes(content, content_base64)
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/attachments",
        params={
            "name": name,
            "role": role,
            "worker_readable": "true" if share_with_workers else None,
            "expected_sha256": expected_sha256,
        },
        content=data,
        headers={"Content-Type": media_type},
    )


@tool(MANAGERS)
async def list_task_inputs(ctx: Context, task_id: str) -> dict:
    """A task's inputs: attachments shared with workers, each with id, name, size,
    sha256, attached_by and `receipts` (latest per attempt and state: materialized,
    verified, consumed, failed with a reason). `unshared_attachments` counts
    attachments workers cannot see. Metadata only, never content."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/inputs")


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


@tool(WORKERS)
async def leave(ctx: Context) -> dict:
    """End your identity cleanly (when drained or shutting down). Any task you still
    hold is released for someone else."""
    return await _call(ctx, "POST", "/agents/me/leave")


# -- knowledge ---------------------------------------------------------------------------


@tool(ANYONE)
async def search_knowledge(
    ctx: Context, query: str, project: str | None = None, limit: int = 10
) -> list[dict]:
    """Search the shared knowledge base (titles, summaries, bodies, tags). Stale pages
    are marked and ranked last; verify them before relying on them."""
    return await _call(
        ctx,
        "GET",
        "/knowledge/search",
        params={"q": query, "project": project, "limit": limit},
    )


@tool(ANYONE)
async def get_knowledge_page(
    ctx: Context, page_id: str, revision: int | None = None
) -> dict:
    """Read a knowledge page (Markdown body). Keep `revision_id` if you plan to edit it."""
    return await _call(
        ctx, "GET", f"/knowledge/pages/{page_id}", params={"revision": revision}
    )


@tool(ANYONE)
async def write_knowledge(
    ctx: Context,
    title: str,
    body: str,
    reason: str,
    summary: str = "",
    tags: list[str] | None = None,
    project: str = "global",
    page_id: str | None = None,
    base_revision_id: str | None = None,
) -> dict:
    """Record something others will need. Without page_id this creates a page; with
    page_id and base_revision_id (from get_knowledge_page) it edits it, and fails with
    knowledge_conflict if someone changed it meanwhile (re-read and retry). Depending
    on settings, your change is published or proposed for review (see `status`)."""
    content = {
        "title": title,
        "body": body,
        "summary": summary,
        "tags": tags or [],
        "reason": reason,
    }
    if page_id is None:
        return await _call(
            ctx, "POST", "/knowledge/pages", json={**content, "project": project}
        )
    if base_revision_id is None:
        raise ToolError("editing needs base_revision_id: read the page first")
    return await _call(
        ctx,
        "POST",
        f"/knowledge/pages/{page_id}/revisions",
        json={**content, "base_revision_id": base_revision_id},
    )


# -- provider accounts --------------------------------------------------------------------


@tool(MANAGERS)
async def get_fleet_yield(ctx: Context, window_hours: int = 24) -> dict:
    """Fleet yield over `window_hours` (1-720): attempt success rate, measured vs
    not-reported attempt coverage, and tokens/cost per succeeded task. Unknown
    usage is never zero. The `yield` block of GET /api/fleet/health."""
    health = await _call(ctx, "GET", "/fleet/health", params={"window": window_hours})
    return health.get("yield", health)


@tool(MANAGERS)
async def get_dead_session_recovery(ctx: Context, window_hours: int = 24) -> dict:
    """Dead-session recovery latency over `window_hours` (1-720): from each
    `session_lost` fail (observed lost; not a death timestamp) to the task's next
    `task.claim` by event id after a requeue. Coverage, denominator, outliers vs
    the 5 min target, and percentiles only when enough measured samples exist
    (never a fabricated median). `pending` (still waiting) and `pending_overdue`
    (waiting at least the target; a lower bound, never in the percentiles) are
    censored; `ended_unclaimed` were requeued but the task ended without a claim;
    `anomalous` includes clock rollback. The `dead_session_recovery` block of
    GET /api/fleet/health."""
    health = await _call(ctx, "GET", "/fleet/health", params={"window": window_hours})
    return health.get("dead_session_recovery", health)


@tool(MANAGERS)
async def list_accounts(ctx: Context) -> dict:
    """Provider accounts with what each reports about its quota. Per account:
    `quota` (provider windows: used_percent is the share USED, with reset and
    observed_at), `credit` (money left on a key, in USD, never tokens),
    `quota_status` (state known|stale|unknown, a `reason` code saying why a figure
    is missing, the last probe's outcome and code) and token usage. A missing figure
    is unknown, never zero. `last_accepted_at` / `last_rejected_at` are the latest
    measured output and recorded authentication rejection (null when none). `credential` is
    present|missing|expired as stored (never a health verdict; null for repository
    accounts). A `local` account's `local` holds its worker endpoint (`base_url`),
    the endpoint the Argus API uses (`api_endpoint`, with its source), its model,
    the built-in orchestrator's model, the last model listing, the last test's
    inference and orchestrator statuses, and stale model `warnings`.
    Read-only; no credentials."""
    return {"accounts": await _call(ctx, "GET", "/accounts")}


@tool(MANAGERS)
async def refresh_account_quota(ctx: Context, account_id: str) -> dict:
    """Read one account's quota from its provider now (a read-only request; at most
    once per account per 5 minutes; never refreshes the login). Returns the outcome
    (updated|skipped|rate_limited|failed, with a `code`), the stored windows and
    credit, and the account's resulting `quota_status`."""
    return await _call(ctx, "POST", f"/accounts/{account_id}/quota/refresh")


@tool(ADMINS)
async def mark_account_available(ctx: Context, account_id: str) -> dict:
    """Clear an account's login block (expired provider login) once it is renewed."""
    await _call(ctx, "POST", f"/accounts/{account_id}/mark-available")
    return {"ok": True}


LocalField = Literal["api_base_url", "model", "context_tokens"]


@tool(ADMINS)
async def update_local_account(
    ctx: Context,
    account_id: str,
    base_url: str | None = None,
    api_base_url: str | None = None,
    model: str | None = None,
    context_tokens: int | None = None,
    clear: list[LocalField] | None = None,
    reset: bool = False,
) -> dict:
    """Edit a `local` account's endpoints or model (admin). `base_url` is where
    worker containers reach the model (e.g. http://host.docker.internal:8080);
    `api_base_url` where the Argus API process (the built-in orchestrator, health
    probe and tests) reaches it, e.g. http://127.0.0.1:8080. Only loopback or
    host.docker.internal hosts are accepted. Fields left out are kept; `clear`
    lists optional fields to remove (api_base_url back to its default, model back
    to the served one); `reset: true` clears all three. Returns the account with a
    fresh model listing (no inference) and any stale model warning."""
    body: dict[str, Any] = {
        k: v
        for k, v in (
            ("base_url", base_url),
            ("api_base_url", api_base_url),
            ("model", model),
            ("context_tokens", context_tokens),
        )
        if v is not None
    }
    for name in ("api_base_url", "model", "context_tokens") if reset else clear or []:
        body[name] = None
    return await _call(ctx, "PUT", f"/accounts/{account_id}/local", json=body)


@tool(ADMINS)
async def test_local_account(
    ctx: Context,
    account_id: str,
    inference: bool = False,
    tool_calling: bool = False,
) -> dict:
    """Test a `local` account from the Argus API process against its own API
    endpoint (admin). Always: DNS/connection and the model list, with whether the
    account's and the built-in orchestrator's models are served. `inference: true`
    also sends one short completion; `tool_calling: true` one completion offering a
    tool, on the model the built-in orchestrator would run. Returns separate
    `discovery`, `inference` and `orchestrator` statuses (passed, failed, skipped,
    not_run) with failure classes and Argus's own sentences, never server text."""
    return await _call(
        ctx,
        "POST",
        f"/accounts/{account_id}/local/test",
        json={"inference": inference, "tool_calling": tool_calling},
    )


@tool(WORKERS)
async def lease_account(
    ctx: Context,
    runtime_providers: list[str],
    task_id: str,
    attempt: int,
) -> dict:
    """Get a provider account for a currently claimed task.

    `runtime_providers` is required and lists providers this runtime can apply;
    `task_id` and `attempt` must identify your live task claim. The best eligible
    account is selected by priority."""
    return await _call(
        ctx,
        "POST",
        "/accounts/lease",
        json={
            "runtime_providers": runtime_providers,
            "task_id": task_id,
            "attempt": attempt,
        },
    )


@tool(WORKERS)
async def report_account_exhausted(
    ctx: Context,
    account_id: str,
    runtime_providers: list[str],
    task_id: str,
    attempt: int,
    reason: str = "",
    until: str | None = None,
) -> dict:
    """Mark your leased account exhausted for a live claimed task.

    Returns fallback account metadata only. Obtain any next credential with
    `lease_account`; `runtime_providers` and the live claim are required.
    `until` is the provider's reset time (ISO 8601), if known."""
    return await _call(
        ctx,
        "POST",
        f"/accounts/{account_id}/exhausted",
        json={
            "reason": reason,
            "until": until,
            "runtime_providers": runtime_providers,
            "task_id": task_id,
            "attempt": attempt,
        },
    )


# -- orchestration ---------------------------------------------------------------------------


@tool(MANAGERS)
async def get_inbox(
    ctx: Context,
    project: str | None = None,
    states: list[InboxState] | None = None,
    decision_kinds: list[DecisionKindArg] | None = None,
    blocking_only: bool = False,
    order: Literal["age", "impact"] = "age",
    view: Literal["summary", "detail", "actionable"] = "summary",
    forge: bool = False,
    limit: int = 25,
    cursor: str | None = None,
) -> dict:
    """What waits on you, oldest first (order=impact: most blocked tasks first). view=summary
    (default) adds each row's `question` cut to 300 chars; blocked, in-review and awaiting-approval
    tasks with their open decision (id, kind, audience) and current artifact ids,
    pending tasks stuck on a failed or cancelled dependency (`failed_dependencies`:
    retry it or set_task_dependencies), plus open pool and knowledge decisions. Each row
    has `blocks` (the tasks it holds up) and `impact`; `groups` count open decisions,
    oldest age and stalled tasks per project/task. blocking_only=true keeps rows that
    block a task. `stuck` {kind, reason, since, age_s, threshold_s} marks a task that kept the
    same block reason or progress for inbox.stuck_after_s (default 6h). Totals by state and
    decision kind cover every match. view=detail
    adds each task and decision in full. view=actionable adds `actionable` per row
    (at most 25 rows, 64 KB): the question and spec excerpt (cut text names its
    full read), authority (`caller_may_attempt` is not a grant; the real call is
    re-checked), each option's effect, direct/transitive impact, checklist, WIP,
    transfer and delivery evidence with `source` (worker_claim is unverified) and
    `status`, and a `next` hint Argus never executes. forge=true adds up to 5 live
    PR reads, after `snapshot_at` and outside it (`external`); a stored state they
    contradict is `conflict`."""
    return await _call(
        ctx,
        "GET",
        "/inbox",
        params={
            "project": project,
            "state": states,
            "decision_kind": decision_kinds,
            "blocking_only": blocking_only,
            "order": order,
            "view": view,
            "forge": forge or None,
            "limit": limit,
            "cursor": cursor,
        },
    )


@tool(MANAGERS)
async def list_tasks(
    ctx: Context,
    states: list[TaskStateArg] | None = None,
    project: str | None = None,
    kind: str | None = None,
    assignee: str | None = None,
    view: TaskViewArg = "summary",
    limit: int = 25,
    cursor: str | None = None,
    q: str | None = None,
) -> dict:
    """List tasks, newest first, in pages (limit ≤ 100). Summary rows carry state
    and ids (decisions, artifacts, dependencies), not the spec or result.
    `assignee` (an agent id) narrows to the tasks that agent holds now.
    Optional `q` is literal case-insensitive substring search over title and spec
    (at most 8 whitespace-separated terms ≤ 64 chars); matching rows carry
    `matches` snippets. Text match is not duplicate detection. view=compact is the
    cheapest scan: rows carry only id, title, state, attempt, max_attempts,
    block_reason, progress_message, created_at, updated_at (no ids, models or
    `matches`); use it for large pages, then get_tasks for the ones you need."""
    return await _call(
        ctx,
        "GET",
        "/tasks",
        params={
            "state": states,
            "project": project,
            "kind": kind,
            "assignee": assignee,
            "view": view,
            "limit": limit,
            "cursor": cursor,
            "q": q,
        },
    )


@tool(MANAGERS)
async def edit_task(
    ctx: Context, task_id: str, expected_version: str, changes: TaskChanges
) -> dict:
    """Edit a task's definition: title, spec, acceptance, priority,
    required_capabilities, knowledge (pinned page ids), depends_on,
    account_providers, difficulty (trivial | simple | standard | hard; not clearable),
    deliverable (not clearable; the creation rules re-run), harness_model ({engine,
    model}), executor_model ({executor, model}) and
    harness_account (an account id or name) and budget_usd. `changes` is a partial
    patch: a field you leave out is kept, null clears spec, acceptance,
    required_capabilities, knowledge, depends_on, account_providers (no restriction),
    a model pin (back to the policy), the harness account pin (any account) or the
    budget. Pass the task's `version` as expected_version (409 stale_version carries
    the current one). The task's `editable_fields` says what its state allows: ready,
    pending and awaiting_approval tasks take everything; in_review takes priority,
    deliverable and budget_usd; blocked priority, budget_usd and the route
    (account_providers, harness_model, executor_model, harness_account: state and open
    decision kept, nothing leased or retried); claimed priority and budget_usd
    (raising a spent budget continues a budget_exhausted task); finished ones nothing
    (409 task_not_editable). Returns the task with its new `version`. Nothing is written when any field is refused."""
    return await _call(
        ctx,
        "PATCH",
        f"/tasks/{task_id}",
        json={
            "expected_version": expected_version,
            "changes": changes.model_dump(mode="json", exclude_unset=True),
        },
    )


@tool(MANAGERS)
async def set_task_dependencies(
    ctx: Context, task_id: str, depends_on: list[str], expected_version: str
) -> dict:
    """Replace a waiting task's dependencies (pending, awaiting_approval or ready);
    pass its `version` as expected_version. Drop a failed or cancelled dependency
    to release a stuck task. Cycles are refused (422 dependency_cycle)."""
    return await _call(
        ctx,
        "PUT",
        f"/tasks/{task_id}/dependencies",
        json={"depends_on": depends_on, "expected_version": expected_version},
    )


@tool(MANAGERS)
async def create_task_draft(ctx: Context, draft: TaskDraftBody) -> dict:
    """Save a task definition as a draft: nothing can claim, list or count it until
    publish_task_drafts. `draft` takes create_task's fields (same rules) plus
    depends_on_drafts (ids of other drafts; depends_on stays for existing tasks).
    Title, spec, acceptance and project may be filled in later; publish requires
    them. Returns the draft with its `version`."""
    return await _call(
        ctx,
        "POST",
        "/task-drafts",
        json=draft.model_dump(mode="json", exclude_unset=True),
    )


@tool(MANAGERS)
async def list_task_drafts(ctx: Context) -> dict:
    """Open drafts, oldest first ({items, total}; at most 200, always whole)."""
    return await _call(ctx, "GET", "/task-drafts")


@tool(MANAGERS)
async def get_task_draft(ctx: Context, draft_id: str) -> dict:
    """One draft, open or published (then with published_task_id)."""
    return await _call(ctx, "GET", f"/task-drafts/{draft_id}")


@tool(MANAGERS)
async def edit_task_draft(
    ctx: Context, draft_id: str, expected_version: str, changes: dict[str, Any]
) -> dict:
    """Patch an open draft's fields: a field you leave out is kept, null resets it.
    Pass the draft's `version` as expected_version (409 stale_version carries the
    current one); a published draft is 409 draft_published."""
    return await _call(
        ctx,
        "PATCH",
        f"/task-drafts/{draft_id}",
        json={"expected_version": expected_version, "changes": changes},
    )


@tool(MANAGERS)
async def discard_task_draft(ctx: Context, draft_id: str, expected_version: str) -> str:
    """Delete an open draft (pass its `version`)."""
    await _call(
        ctx,
        "DELETE",
        f"/task-drafts/{draft_id}",
        params={"expected_version": expected_version},
    )
    return "discarded"


@tool(MANAGERS)
async def publish_task_drafts(
    ctx: Context,
    idempotency_key: str,
    drafts: list[PublishItem],
    mode: Literal["atomic", "partial"] = "atomic",
) -> dict:
    """Publish up to 50 drafts ([{draft_id, expected_version}]) as tasks in one
    transaction: depends_on_drafts become the new task ids, cycles are refused, and
    each draft needs a project, spec, acceptance and capabilities some pool or agent
    declares. mode "atomic" (default) publishes all or nothing (the error lists each
    failing draft); "partial" publishes the valid ones and returns an outcome per
    draft (published | rejected | skipped). Retrying with the same idempotency_key
    and drafts returns the first answer (replayed: true) and creates nothing."""
    return await _call(
        ctx,
        "POST",
        "/task-drafts/publish",
        json={
            "idempotency_key": idempotency_key,
            "mode": mode,
            "drafts": [d.model_dump() for d in drafts],
        },
    )


@tool(MANAGERS)
async def steer_task(ctx: Context, task_id: str, message: str) -> dict:
    """Send an instruction to the worker holding this claimed task. 409 not_claimed
    if it is not claimed, 409 steer_unsupported if that worker does not report the
    steer feature, 409 too_many_pending after 10 waiting steers, 429 rate_limited
    more than once a second. If the attempt ends first, the steer expires, or becomes
    unknown (it may have been delivered) when a heartbeat had carried it."""
    return await _call(
        ctx, "POST", f"/tasks/{task_id}/steers", json={"message": message}
    )


@tool(MANAGERS)
async def list_task_steers(
    ctx: Context, task_id: str, attempt: int | None = None
) -> dict:
    """Steers for one attempt (the current one, when attempt is omitted), oldest first:
    pending, delivered, cancelled, expired or unknown (sent to the worker, never
    confirmed: it may have been delivered)."""
    return await _call(
        ctx, "GET", f"/tasks/{task_id}/steers", params={"attempt": attempt}
    )


@tool(MANAGERS)
async def cancel_steer(ctx: Context, task_id: str, steer_id: str) -> dict:
    """Cancel a pending steer (409 not_pending otherwise). A delivered steer cannot
    be taken back; send another one."""
    return await _call(ctx, "DELETE", f"/tasks/{task_id}/steers/{steer_id}")


@tool(MANAGERS)
async def unblock_task(
    ctx: Context, task_id: str, reset_execution_route: bool = False
) -> dict:
    """Return a blocked task to ready without answering its question (the question
    is cancelled). To answer it, use answer_decision instead."""
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/unblock",
        params={"reset_execution_route": reset_execution_route},
    )


@tool(MANAGERS)
async def retry_task(
    ctx: Context,
    task_id: str,
    reset_execution_route: bool = False,
    harness_model: dict | None = None,
    executor_model: dict | None = None,
    account_providers: list[str] | None = None,
    difficulty: str | None = None,
    deliverable: dict | None = None,
    priority: int | None = None,
    budget_usd: float | None = None,
) -> dict:
    """Give a failed task a fresh window of attempts (409 task_not_failed otherwise).
    Optional harness_model, executor_model, account_providers, difficulty,
    deliverable, priority and budget_usd take the edit_task shapes and rules and
    apply in the same step; a refused one retries nothing."""
    given = {
        k: v
        for k, v in {
            "harness_model": harness_model,
            "executor_model": executor_model,
            "account_providers": account_providers,
            "difficulty": difficulty,
            "deliverable": deliverable,
            "priority": priority,
            "budget_usd": budget_usd,
        }.items()
        if v is not None
    }
    return await _call(
        ctx,
        "POST",
        f"/tasks/{task_id}/retry",
        json=given or None,
        params={"reset_execution_route": reset_execution_route},
    )


@tool(MANAGERS)
async def release_task(
    ctx: Context, task_id: str, reason: str, attempt: int | None = None
) -> dict:
    """Take a claimed task back from its worker and requeue it without counting a
    failed attempt (e.g. to free a worker for a recycle). `reason` is required;
    pass `attempt` to release only that claim (409 stale_attempt otherwise). 409
    task_not_claimed if it is not claimed."""
    body: dict = {"reason": reason}
    if attempt is not None:
        body["attempt"] = attempt
    return await _call(ctx, "POST", f"/tasks/{task_id}/release", json=body)


@tool(MANAGERS)
async def cancel_task(ctx: Context, task_id: str) -> dict:
    """Cancel a task (orchestrators and admins)."""
    return await _call(ctx, "POST", f"/tasks/{task_id}/cancel")


@tool(MANAGERS)
async def force_accept_task(
    ctx: Context,
    task_id: str,
    reason: str,
    expected_version: str | None = None,
) -> dict:
    """Owner-authorized only: close a non-terminal task as `succeeded` with the
    disposition `force_accepted` (orchestrators and admins). Use it only on the
    owner's explicit instruction, e.g. when the owner already verified and merged
    the work and review can no longer answer. `reason` is required and recorded.
    Skips review and deliverable gates; unmet checklist items stay
    `verification_missing`. Releases the claim without a failure, cancels open
    decisions and review children, and never merges, pushes or closes a PR. 409
    `task_not_open` on a finished task; `expected_version` guards a stale read."""
    body: dict[str, Any] = {"reason": reason}
    if expected_version is not None:
        body["expected_version"] = expected_version
    return await _call(ctx, "POST", f"/tasks/{task_id}/force-accept", json=body)


@tool(ADMINS)
async def attest_checkpoint_nothing_to_save(
    ctx: Context,
    task_id: str,
    attempt: int,
    reason: str,
    owner_agent_id: str | None = None,
    override_failed: bool = False,
) -> dict:
    """Attest `nothing_to_save` for one ended attempt whose checkpoint step was never
    reported (admin only). Audited with actor and reason; refuses open claims, live
    owners, and recorded checkpoint states, except `failed` with override_failed=true."""
    body: dict[str, Any] = {"reason": reason}
    if override_failed:
        body["override_failed"] = True
    if owner_agent_id is not None:
        body["owner_agent_id"] = owner_agent_id
    return await _call(
        ctx, "POST", f"/tasks/{task_id}/attempts/{attempt}/checkpoint/attest", json=body
    )


@tool(MANAGERS)
async def list_agents(ctx: Context, state: str | None = None) -> list[dict]:
    """List agents (active, draining, gone, lost) and how many tasks each holds."""
    return await _call(ctx, "GET", "/agents", params={"state": state})


@tool(MANAGERS)
async def get_agent_hygiene(ctx: Context) -> dict:
    """Lost and gone aggregates by pool and age, claim holders, and the lost spike."""
    return await _call(ctx, "GET", "/agents/hygiene")


@tool(ADMINS)
async def archive_agents(
    ctx: Context,
    states: list[str],
    older_than_days: int | None = None,
    limit: int = 200,
    dry_run: bool = False,
) -> dict:
    """Archive lost/gone identities older than N days (admin). dry_run counts only.
    With no older_than_days and no ARGUS_AGENT_ARCHIVE_AFTER_DAYS, returns 409."""
    body: dict = {"states": states, "limit": limit, "dry_run": dry_run}
    if older_than_days is not None:
        body["older_than_days"] = older_than_days
    return await _call(ctx, "POST", "/agents/archive", json=body)


@tool(MANAGERS)
async def list_pools(ctx: Context) -> list[dict]:
    """List worker pools with desired/max replicas and live instances. `env` shows
    keys only; values are write-only."""
    return await _call(ctx, "GET", "/pools")


@tool(MANAGERS)
async def inspect_pool(ctx: Context, name: str) -> dict:
    """A pool with its live instances and agents, and per instance what is proven
    about what runs: image, image_digest, worker_version, capabilities, engine,
    executor, ready. Each fact has a `source` (configured < requested < started <
    validated) or `unknown`: never read unknown as success."""
    return await _call(ctx, "GET", f"/pools/{name}/inspect")


@tool(ADMINS)
async def update_pool(
    ctx: Context,
    name: str,
    expected_version: str,
    image: str | None = None,
    capabilities: list[str] | None = None,
    desired_replicas: int | None = None,
    max_replicas: int | None = None,
    agents_per_instance: int | None = None,
    env: dict[str, str | None] | None = None,
    cpus: float | None = None,
    memory_mb: int | None = None,
    docker: dict | None = None,
    kubernetes: dict | None = None,
    nanoclaw: dict | None = None,
) -> dict:
    """Change some of a pool's options, keeping the rest (admin only). Pass the
    pool's `version` as expected_version; 409 stale_version means it changed: read
    it again. `env` merges (null removes a key). Name, target, runtime are fixed."""
    changes = {
        "image": image,
        "capabilities": capabilities,
        "desired_replicas": desired_replicas,
        "max_replicas": max_replicas,
        "agents_per_instance": agents_per_instance,
        "env": env,
        "cpus": cpus,
        "memory_mb": memory_mb,
        "docker": docker,
        "kubernetes": kubernetes,
        "nanoclaw": nanoclaw,
    }
    body = {k: v for k, v in changes.items() if v is not None}
    return await _call(
        ctx,
        "PATCH",
        f"/pools/{name}",
        json={"expected_version": expected_version, **body},
    )


@tool(ADMINS)
async def delete_pool(ctx: Context, name: str, confirm_name: str) -> dict:
    """Delete a worker pool (admin only). `confirm_name` must equal the pool's
    current name. Refuses system pools and any still-live instance; scale to
    zero and wait for termination first. Removes terminated instance rows."""
    await _call(ctx, "DELETE", f"/pools/{name}", params={"confirm_name": confirm_name})
    return {"deleted": True, "name": name}


@tool(MANAGERS)
async def get_instance(ctx: Context, instance_id: str) -> dict:
    """One instance: state, draining, image and digest, and its agents."""
    return await _call(ctx, "GET", f"/instances/{instance_id}")


@tool(MANAGERS)
async def get_instance_logs(
    ctx: Context, instance_id: str, tail: Annotated[int, Field(ge=1, le=500)] = 200
) -> dict:
    """The last `tail` lines (max 500) of an instance's container output, read live
    from its target."""
    logs = await _call(
        ctx, "GET", f"/instances/{instance_id}/logs", params={"tail": tail}
    )
    return {"logs": logs}


@tool(MANAGERS)
async def drain_agent(ctx: Context, agent_id: str) -> dict:
    """Let an agent finish its current task, then claim nothing new."""
    return await _call(ctx, "POST", f"/agents/{agent_id}/drain")


@tool(MANAGERS)
async def recycle_instance(
    ctx: Context, instance_id: str, requeue: bool = False
) -> dict:
    """Replace a running instance: its agents drain, it stops once none holds a
    claimed task, then a new one starts. By default work finishes first; with
    `requeue` its claimed tasks are released now (no attempt counted) so it stops
    on the next pass. Follow it with inspect_pool."""
    return await _call(
        ctx, "POST", f"/instances/{instance_id}/recycle", json={"requeue": requeue}
    )


@tool(MANAGERS)
async def scale_pool(ctx: Context, name: str, desired_replicas: int) -> dict:
    """Set how many instances a pool should run. Above the pool's cap, a human is
    asked to approve instead (the result carries a decision_id)."""
    return await _call(
        ctx, "POST", f"/pools/{name}/scale", json={"desired_replicas": desired_replicas}
    )


@tool(MANAGERS)
async def list_decisions(
    ctx: Context,
    state: Literal["open", "answered", "cancelled"] = "open",
    subject_id: str | None = None,
    project: str | None = None,
    kinds: list[DecisionKindArg] | None = None,
    view: ViewArg = "summary",
    limit: int = 25,
    cursor: str | None = None,
) -> dict:
    """Decisions (questions, approvals, reviews, policy, knowledge), oldest first, in
    pages. Summary rows have options but not the question; view=detail adds it."""
    return await _call(
        ctx,
        "GET",
        "/decisions",
        params={
            "state": state,
            "subject_id": subject_id,
            "project": project,
            "kind": kinds,
            "view": view,
            "limit": limit,
            "cursor": cursor,
        },
    )


@tool(MANAGERS)
async def get_decision(ctx: Context, decision_id: str) -> dict:
    """Read one decision in full: question, options, payload, answer."""
    return await _call(ctx, "GET", f"/decisions/{decision_id}")


@tool(MANAGERS)
async def preview_decision(
    ctx: Context,
    decision_id: str,
    choice: str | None = None,
    text: str = "",
    request_id: str | None = None,
    promote: Literal["pr"] | None = None,
) -> dict:
    """See what answering would do, before you answer: whether you may, whether the
    choice is valid, the task transition and side effects, and stored observations
    that contradict the decision's premise (for example a PR head that moved). Read-only
    and advisory: it authorizes and executes nothing, and makes no live forge call. A
    snapshot; answer_decision still checks everything itself."""
    return await _call(
        ctx,
        "GET",
        f"/decisions/{decision_id}/preview",
        params={
            "choice": choice,
            "text": text,
            "request_id": request_id,
            "promote": promote,
        },
    )


@tool(MANAGERS)
async def answer_decision(
    ctx: Context,
    decision_id: str,
    choice: str | None = None,
    text: str = "",
    request_id: str | None = None,
    promote: Literal["pr"] | None = None,
) -> dict:
    """Answer an open decision addressed to you: one of its options as `choice`
    (e.g. approve/reject, accept/reject), and/or a text answer or notes. A review
    accept is 409 acceptance_unmet while criteria lack evidence; the owner-authorized
    `accept_with_deviation` succeeds anyway and needs text naming the deviation and
    who authorized it (unmet items stay verification_missing). Pass a
    fresh `request_id` so a retry returns the stored answer (`replayed`), not 409.
    `promote="pr"` with `approve` (admin only; the decision payload lists it) makes a
    routine finding task a pr_merged deliverable with repository:write; it completes
    only after the owner merges the PR."""
    return await _call(
        ctx,
        "POST",
        f"/decisions/{decision_id}/answer",
        json={
            "choice": choice,
            "text": text,
            "request_id": request_id,
            "promote": promote,
        },
    )


class Answer(BaseModel):
    decision_id: str
    choice: str | None = None
    text: str = ""
    request_id: str | None = None
    promote: Literal["pr"] | None = None


@tool(MANAGERS)
async def answer_decisions(ctx: Context, answers: list[Answer]) -> dict:
    """Answer up to 20 decisions at once, each with its own explicit answer (as in
    answer_decision). Each is applied on its own: read `results[i].ok` and `error`
    per item; one failure does not stop the others."""
    return await _call(
        ctx,
        "POST",
        "/decisions/answers",
        json={"answers": [a.model_dump() for a in answers]},
    )


@tool(MANAGERS)
async def wait_for_events(
    ctx: Context,
    after: int | None = None,
    wait_s: Annotated[float, Field(ge=0, le=30)] = 20,
    subject_type: str | None = None,
    subject_id: str | None = None,
    inbox: bool = False,
) -> dict:
    """Wait for what happens next instead of polling: events after cursor `after`
    (oldest first, ≤100), or up to wait_s seconds (max 30) for the first one.
    Without `after`, waits from now. Pass back `next_cursor`; `timed_out` means
    nothing happened. Filter by subject, e.g. ("instance", id) or ("task", id).
    inbox=true wakes only on what adds a get_inbox row (a decision opened, a task
    blocked/in review/awaiting approval, a dependency failed); then get_inbox."""
    return await _call(
        ctx,
        "GET",
        "/events/wait",
        params={
            "after": after,
            "wait_s": wait_s,
            "subject_type": subject_type,
            "subject_id": subject_id,
            "inbox": inbox,
        },
    )


@tool(MANAGERS)
async def get_fleet_capabilities(ctx: Context) -> dict:
    """What this node can actually run, measured now: each target's reachability,
    OCI runtimes and resources, and per pool whether a worker can be launched
    (`launchable`, `blockers`, per-check detail; ok=null means unverified)."""
    return await _call(ctx, "GET", "/fleet/capabilities")


@tool(MANAGERS)
async def launch_worker(
    ctx: Context,
    pool: str,
    expected_desired_replicas: int | None = None,
    unconditional: bool = False,
) -> dict:
    """Request one more worker from a pool (adds 1 to its desired replicas, up to
    its cap). The result means *requested*, not running: poll list_pools or
    get_fleet_capabilities. Required: the pool's current desired_replicas as
    expected_desired_replicas; a retry with the same value cannot launch twice
    (409 stale_pool). unconditional=true instead skips that check and a retry can
    add another worker. Neither, or both, is 422 and changes nothing."""
    return await _call(
        ctx,
        "POST",
        f"/pools/{pool}/launch",
        json={
            "expected_desired_replicas": expected_desired_replicas,
            "unconditional": unconditional,
        },
    )


@tool(MANAGERS)
async def list_worker_templates(ctx: Context) -> dict:
    """The worker templates this node supports, per node: `ready`, or `missing`
    (what to set up). Only a ready template can be created. Read-only. Defaults
    (suggested pool name, quantity 1, cap) are in each template's `defaults`."""
    return await _call(ctx, "GET", "/fleet/templates")


@tool(MANAGERS)
async def create_worker(
    ctx: Context,
    template: str,
    name: str,
    node: str = "local",
    quantity: int = 1,
    image: str | None = None,
    advanced: dict | None = None,
) -> dict:
    """Create a pool from a ready template and request `quantity` workers (default
    1). `name` is required and is the idempotency key: repeating a call is 409
    pool_exists, never a second worker (take a free name from `defaults.name` in
    list_worker_templates). Image, runtime, and options come from the template; `image` is only for
    argus-worker and must be one it offers. `advanced` (capabilities, env,
    extra_hosts, max_replicas) is admin only. The result means *requested*, not running: follow
    it with list_pools. A name that exists is 409 pool_exists (use launch_worker)."""
    return await _call(
        ctx,
        "POST",
        "/fleet/workers",
        json={
            "template": template,
            "node": node,
            "name": name,
            "quantity": quantity,
            "image": image,
            "advanced": advanced,
        },
    )


@tool(MANAGERS)
async def get_workspace_cleanup(ctx: Context) -> dict:
    """Cleanup of terminated NanoClaw instance directories: settings in effect,
    last run, counts per status (eligible/preserved/blocked/cleaned/failed), bytes
    estimated vs freed (approximate), and the latest blocked or failed rows."""
    return await _call(ctx, "GET", "/fleet/workspace-cleanup")


@tool(MANAGERS)
async def list_workspace_cleanup(
    ctx: Context,
    status: Literal["eligible", "preserved", "blocked", "cleaned", "failed"]
    | None = None,
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict:
    """Per-directory workspace cleanup audit rows (reason codes, attempts, bytes,
    archive path), most recently updated first, with a total."""
    return await _call(
        ctx,
        "GET",
        "/fleet/workspace-cleanup/instances",
        params={"status": status, "limit": limit, "offset": offset},
    )


@tool(MANAGERS)
async def run_workspace_cleanup(
    ctx: Context,
    dry_run: bool = True,
    wait_s: Annotated[float, Field(ge=0, le=30)] = 5,
) -> dict:
    """Start a workspace cleanup run now and wait up to wait_s for it. A dry run
    (the default) only reports. dry_run=false deletes terminated instances'
    directories after archiving their WIP: admin only, needs cleanup enabled."""
    return await _call(
        ctx,
        "POST",
        "/fleet/workspace-cleanup/run",
        json={"dry_run": dry_run, "wait_s": wait_s},
    )


# -- settings ---------------------------------------------------------------------------


@tool(MANAGERS)
async def get_settings(ctx: Context, project: str | None = None) -> dict:
    """Typed settings: global values, or effective values for a project (override, else
    global, else default). Each entry has `key`, `value`, `source` (project | global |
    default | env | file). `models` is the effective model policy; `review.independent`
    gates code delivery with a different-model review."""
    path = f"/projects/{project}/settings" if project else "/settings"
    return await _call(ctx, "GET", path)


@tool(ADMINS)
async def set_setting(
    ctx: Context, key: str, value: Any, project: str | None = None
) -> dict:
    """Set a typed setting (admin only). `project` writes a project override; omit it
    for the global value. Unknown keys and values that fail the key's schema are 422;
    a key not settable at that scope is 422 scope_not_allowed."""
    path = f"/projects/{project}/settings/{key}" if project else f"/settings/{key}"
    return await _call(ctx, "PUT", path, json={"value": value})


@tool(ADMINS)
async def reset_setting(ctx: Context, key: str, project: str | None = None) -> dict:
    """Remove a stored setting so the inherited value applies (admin only). For global
    `models` this restores the repository defaults; for a project it drops the override."""
    path = f"/projects/{project}/settings/{key}" if project else f"/settings/{key}"
    return await _call(ctx, "DELETE", path)


# -- routines ---------------------------------------------------------------------------


@tool(MANAGERS)
async def list_routines(ctx: Context, project: str) -> list[dict]:
    """A project's routines: schedule, timezone, template, findings mode, `enabled`,
    `next_run_at` and `next_slots` (the next three slots, UTC, enabled or not)."""
    return await _call(ctx, "GET", f"/projects/{project}/routines")


@tool(MANAGERS)
async def get_routine(
    ctx: Context, routine_id: str, project: str | None = None
) -> dict:
    """One routine with its next three slots, its most recent run tasks and its
    `version`. With `project`, `routine_id` is the routine's slug."""
    if project is not None:
        return await _call(ctx, "GET", f"/projects/{project}/routines/{routine_id}")
    return await _call(ctx, "GET", f"/routines/{routine_id}")


@tool(MANAGERS)
async def upsert_routine(
    ctx: Context,
    project: str,
    slug: str,
    title: str,
    schedule: str,
    template: dict | None = None,
    timezone: str = "UTC",
    findings: Literal["off", "approval", "auto"] = "approval",
    enabled: bool = True,
) -> dict:
    """Create or replace a routine. `schedule` is 5-field cron or @hourly, @daily,
    @weekly in the IANA `timezone`. `template` holds task fields (kind, title, spec,
    acceptance, input, required_capabilities, priority, review, difficulty,
    deliverable, max_attempts, timeout_s, budget_usd, harness_model, executor_model),
    checked with the task create rules; a bad one is a 422 on save. Fields it leaves
    out take the task defaults at each run. `findings: auto`, or changing an auto routine, is admin only."""
    return await _call(
        ctx,
        "PUT",
        f"/projects/{project}/routines/{slug}",
        json={
            "title": title,
            "schedule": schedule,
            "timezone": timezone,
            "template": template or {},
            "findings": findings,
            "enabled": enabled,
        },
    )


@tool(ADMINS)
async def patch_routine_template(
    ctx: Context,
    project: str,
    routines: list[str] | Literal["all"],
    set: dict | None = None,
    append_to_spec: str | None = None,
    dry_run: bool = False,
    expected_version: str | None = None,
) -> dict:
    """Change only the named template fields of routine slugs (or "all") in a project,
    all or none; other fields keep their stored bytes. `set` maps template fields to
    values, checked as a save is; `append_to_spec` adds text to each spec unless it is
    already there. `expected_version` (a routine's `version`, one routine only)
    refuses a stale write. Returns per routine the spec length before and after and
    the changed fields; dry_run=true writes nothing."""
    return await _call(
        ctx,
        "PATCH",
        f"/projects/{project}/routines",
        json={
            "routines": routines,
            "set": set or {},
            "append_to_spec": append_to_spec,
            "dry_run": dry_run,
            "expected_version": expected_version,
        },
    )


@tool(MANAGERS)
async def set_routine_enabled(
    ctx: Context, project: str, slug: str, enabled: bool
) -> dict:
    """Enable or disable a routine. Enabling recomputes `next_run_at` from now;
    enabling an `auto` routine is admin only."""
    return await _call(
        ctx,
        "PATCH",
        f"/projects/{project}/routines/{slug}",
        json={"enabled": enabled},
    )


@tool(MANAGERS)
async def run_routine(ctx: Context, routine_id: str) -> dict:
    """Run a routine now, even while it is disabled or routines are paused. Returns
    `task_id`, or `skipped: previous_running` (and no task) while its previous run
    task is not terminal."""
    return await _call(ctx, "POST", f"/routines/{routine_id}/run")


# -- preferred models -------------------------------------------------------------------


@tool(MANAGERS)
async def get_model_policy(ctx: Context) -> dict:
    """The effective model policy: `harness` and `implementation` maps (engine -> ordered
    model chain), `revision`, `source` (env | file | defaults), and `env_overrides` (true
    means ARGUS_MODEL_POLICY wins over saved edits). IDs are opaque; availability at the
    provider is not checked."""
    return await _call(ctx, "GET", "/models")


@tool(ADMINS)
async def set_model_policy(ctx: Context, harness: dict, implementation: dict) -> dict:
    """Replace the whole model policy (admin only). Both maps are required; each maps an
    engine (codex, claude, opencode, agent, agy) to a nonempty chain of at most 10 distinct
    model IDs. A bad chain is a 422 naming it. New NanoClaw instances pick it up."""
    return await _call(
        ctx,
        "PUT",
        "/models",
        json={"harness": harness, "implementation": implementation},
    )


@tool(ADMINS)
async def reset_model_policy(ctx: Context) -> dict:
    """Remove the saved model policy so the shipped defaults apply again (admin only)."""
    return await _call(ctx, "DELETE", "/models")


# -- engines and the local model ---------------------------------------------------------


@tool(ANYONE)
async def list_engines(ctx: Context) -> dict:
    """Engines (claude, codex, muse, antigravity, opencode, cursor-agent) and the local model.
    Each entry lists its `layers`: the NanoClaw `harness` and the code `executor` (claude,
    codex, muse and antigravity have both; cursor-agent and opencode only the executor). Every
    layer has its own `readiness` (installed, authenticated, validated; ok=null is unknown),
    `accounts` and `usable` (true only when all three hold). Validating one layer proves
    nothing about the other. The top-level `readiness`, `accounts`, `usable` and `role` are
    the deprecated single-layer view. Read-only."""
    return await _call(ctx, "GET", "/engines")


@tool(MANAGERS)
async def route_task(
    ctx: Context,
    summary: str,
    simple: bool = False,
    low_risk: bool = False,
    criteria_deterministic: bool = False,
    multi_file: bool = False,
    touches_sensitive: bool = False,
    is_code: bool = False,
    input_chars: int | None = None,
    output_tokens: int = 512,
    difficulty: Literal["trivial", "simple", "standard", "hard"] | None = None,
) -> dict:
    """Decide where a task should run: the local model, or codex/claude, and which code
    executor and model do the work. `difficulty` (the task's, when it has one) replaces
    `simple` (trivial and simple mean simple) and picks the executor chain: trivial and
    simple Cursor with composer-2.5, standard Claude or Codex, hard the strong model;
    an executor that is not usable is skipped, in chain order, with the reason.
    The local model is chosen only if the task is simple, low risk, has deterministic acceptance criteria,
    is not sensitive and, unless it is routed to the NanoClaw harness with the Cursor
    executor (a `difficulty`, whose executor is `agent`), is not multi-file, and `input_chars` (everything the model would see:
    instructions, tool schemas, history, inputs) provably fits. Unknown size never goes
    local. Needs the orchestrator or admin scope. The decision and its reason are recorded."""
    return await _call(
        ctx,
        "POST",
        "/engines/route",
        json={
            "summary": summary,
            "simple": simple,
            "low_risk": low_risk,
            "criteria_deterministic": criteria_deterministic,
            "multi_file": multi_file,
            "touches_sensitive": touches_sensitive,
            "is_code": is_code,
            "input_chars": input_chars,
            "output_tokens": output_tokens,
            "difficulty": difficulty,
        },
    )


@tool(ANYONE)
async def run_local(
    ctx: Context,
    prompt: str,
    system: str | None = None,
    criteria: dict | None = None,
    max_output_tokens: int = 512,
    max_attempts: int = 1,
) -> dict:
    """Run one bounded completion on the local model (no tools, no side effects) and
    check it against `criteria` ({json_schema, must_contain, equals, max_chars}).
    `verdict` is `accepted` (use `text`) or `escalate`: then do the work with
    `escalate_to` yourself. Cost is unknown (null), not zero. Use route_task first."""
    return await _call(
        ctx,
        "POST",
        "/engines/local/run",
        json={
            "prompt": prompt,
            "system": system,
            "criteria": criteria or {},
            "max_output_tokens": max_output_tokens,
            "max_attempts": max_attempts,
        },
    )


@tool(ANYONE)
async def get_project_repository(ctx: Context, project: str) -> dict:
    """The repository Argus resolves for a project: `status` configured (use
    `repository_url`), unset, ambiguous (pools disagree) or invalid, with `detail`
    saying what an admin must do. Read this instead of asking the user for a URL
    Argus already stores. Workers may read only projects they have leased."""
    return await _call(ctx, "GET", f"/projects/{project}/repository")


@tool(MANAGERS)
async def checkout_project_repository(
    ctx: Context, project: str, ref: str | None = None
) -> dict:
    """Start a read-only checkout of the project's configured repository (`ref`:
    branch, tag or commit; default the repository's default branch). It creates a
    task that gets its own isolated workspace through the task-scoped repository
    lease; the result names the repository, ref, task_id, workspace and branch.
    It is initiated, not finished: follow the task with get_task before saying the
    code is there. Refused with repository_unset, repository_ambiguous or
    repository_invalid when the project has no usable repository."""
    return await _call(ctx, "POST", f"/projects/{project}/checkout", json={"ref": ref})


@tool(ADMINS)
async def set_project_repository(
    ctx: Context, project: str, repository_url: str | None
) -> dict:
    """Admin only: it decides which host a repository credential is sent to. Set (or
    clear with null) the project's repository: an HTTPS
    https://host/owner/repository URL, no credentials. Workers resolve it at their
    next claim, so no worker or pool needs editing. It is a pointer, not access: a
    task still needs a registered repository account (Settings > Accounts) and gets
    a task-scoped lease. A project name that does not exist is unknown_project."""
    return await _call(
        ctx,
        "PATCH",
        f"/projects/{project}/repository",
        json={"repository_url": repository_url},
    )


@tool(MANAGERS)
async def get_project_runtime(ctx: Context, project: str) -> dict:
    """A project's declared runtime (approved components, test services), the gaps
    it records, and every derived image: state (preparing, building, verifying,
    ready, failed), the reason, probe evidence, the base image and the digest.
    `ready` always means every probe passed; read `failed` reasons, never infer."""
    return await _call(ctx, "GET", f"/projects/{project}/runtime")


@tool(ADMINS)
async def set_project_runtime(
    ctx: Context,
    project: str,
    components: list[dict],
    services: list[dict] | None = None,
    codex_turn_timeout_s: int | None = None,
) -> dict:
    """Declare what a project's tasks need in their image. `components` are
    {id, version?, required?} from GET /runtime/catalog (python, pytest, pango, graft, psql,
    postgres-server, valkey, node, git, chromium; pnpm, sops-age, minio, elasticsearch
    are recorded as gaps with required=false). `services` are disposable test services
    {kind: postgres|valkey, env: {VARIABLE: "{url}"}}. Never Dockerfile text: an
    unapproved declaration is refused with every problem (422 runtime_invalid)."""
    return await _call(
        ctx,
        "PUT",
        f"/projects/{project}/runtime",
        json={
            "components": components,
            "services": services or [],
            "codex_turn_timeout_s": codex_turn_timeout_s,
        },
    )


@tool(ADMINS)
async def rebuild_project_runtime(ctx: Context, project: str) -> dict:
    """Retry the failed derived-image builds of the project's current recipe and
    return its runtime-held tasks to ready. A changed declaration does this itself."""
    return await _call(ctx, "POST", f"/projects/{project}/runtime/rebuild")
