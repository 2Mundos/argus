"""Tool discovery, the offered set, calls and result caps
(builtin-orchestrator spec 3.6).

Hiding a tool is not access control: the REST route behind every tool still
decides, and a refusal comes back as a tool error.
"""

import json
from typing import Any

from argus_core.conversations import CHAT_TURN_HEADER
from argus_core.goals import GOAL_CYCLE_HEADER

from argus_api.orchestrator_builtin.client import ArgusClient
from argus_api.orchestrator_builtin.models import ToolSpec
from argus_api.orchestrator_builtin.transcript import ToolCall

# Manager tools the internal orchestrator is refused (worker-only tools are
# already excluded by MCP `tools/list` for the orchestrator scope). A test fails
# when a tool listed to the orchestrator scope is in neither this set nor offered,
# so every new tool gets classified.
HIDDEN = frozenset(
    {
        "launch_worker",
        "scale_pool",
        "create_worker",
        "drain_agent",
        "force_accept_task",  # owner-authorized only
    }
)
# Manager tools blocked server-side during a goal turn (goals spec 3.4 #3).
GOAL_TURN_RESTRICTED = frozenset(
    {
        "create_task_draft",
        "publish_task_drafts",
        "run_routine",
        "force_accept_task",
    }
)
# Offered when the model's context window is known and small (3.6).
CORE = (
    "get_inbox",
    "list_decisions",
    "get_decision",
    "preview_decision",
    "answer_decision",
    "list_tasks",
    "get_tasks",
    "get_task",
    "get_task_log",
    "create_task",
    "edit_task",
    "list_goals",
    "get_goal",
    "manage_goal",
    "review_goal_criterion",
    "search_knowledge",
    "get_knowledge_page",
    "get_settings",
    "list_engines",
    "get_fleet_capabilities",
)
# Extra tools included alongside CORE during automatic goal turns so small-context
# models can inspect task artifacts/deliveries and retry/unblock linked work.
GOAL_EXTRA_CORE = frozenset(
    {
        "list_artifacts",
        "read_artifact",
        "get_task_delivery",
        "retry_task",
        "unblock_task",
    }
)
CORE_PROFILE_BELOW = 65_536  # tokens of context window
RESULT_CAP = 16 * 1024  # bytes per tool result
SKILL_URI = "skill://argus-orchestrator/SKILL.md"
_ERROR_PREFIX = "Error executing tool "


async def discover(argus: ArgusClient) -> list[ToolSpec]:
    """`initialize` and `tools/list`: already filtered to the caller's scope."""
    await argus.mcp(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "argus-builtin-orchestrator", "version": "1"},
        },
    )
    listed = (await argus.mcp("tools/list"))["tools"]
    return [
        ToolSpec(
            t["name"],
            t.get("description") or "",
            t.get("inputSchema") or {"type": "object", "properties": {}},
        )
        for t in listed
        if t["name"] not in HIDDEN
    ]


async def read_skill(argus: ArgusClient) -> str:
    result = await argus.mcp("resources/read", {"uri": SKILL_URI})
    return "\n".join(c.get("text") or "" for c in result["contents"])


def offered(
    tools: list[ToolSpec],
    context_tokens: int | None,
    *,
    exclude: frozenset[str] = frozenset(),
    include_extra: frozenset[str] = frozenset(),
) -> list[ToolSpec]:
    items = [t for t in tools if t.name not in exclude] if exclude else tools
    if context_tokens is not None and context_tokens < CORE_PROFILE_BELOW:
        allowed = set(CORE) | include_extra
        return [t for t in items if t.name in allowed]
    return items


def cap(text: str) -> str:
    """At most `RESULT_CAP` bytes, cut at a code point boundary."""
    raw = text.encode()
    if len(raw) <= RESULT_CAP:
        return text
    shown = raw[:RESULT_CAP].decode(errors="ignore")
    return f"{shown}\n[cut: {len(shown.encode())} of {len(raw)} bytes]"


def _text(result: dict[str, Any], name: str) -> str:
    if not result.get("isError") and result.get("structuredContent") is not None:
        return json.dumps(
            result["structuredContent"], separators=(",", ":"), ensure_ascii=False
        )
    text = "\n".join(
        c.get("text") or ""
        for c in result.get("content") or []
        if c.get("type") == "text"
    )
    prefix = f"{_ERROR_PREFIX}{name}: "
    return text.removeprefix(prefix)


async def call(
    argus: ArgusClient,
    call: ToolCall,
    offered_names: set[str],
    turn_id: str | None = None,
    *,
    goal_cycle: str | None = None,
) -> tuple[str, bool]:
    """(result text, is_error) for one call, sent with the turn/cycle header."""
    if call.arguments is None:
        return "arguments are not valid JSON", True
    if call.name not in offered_names:
        return f"unknown tool: {call.name}", True
    headers: dict[str, str] = {}
    if turn_id:
        headers[CHAT_TURN_HEADER] = turn_id
    if goal_cycle:
        headers[GOAL_CYCLE_HEADER] = goal_cycle
    try:
        result = await argus.mcp(
            "tools/call",
            {"name": call.name, "arguments": call.arguments},
            headers=headers or None,
        )
    except Exception as exc:  # the MCP transport itself failed
        return f"the tool call failed ({type(exc).__name__})", True
    return cap(_text(result, call.name)), bool(result.get("isError"))
