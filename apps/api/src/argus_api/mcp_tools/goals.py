"""Compact manager MCP tools for persistent goals (docs/specs/goals.spec.md 6.1)."""

from typing import Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from argus_api.mcp_tools._core import MANAGERS, _call, tool


@tool(MANAGERS)
async def list_goals(
    ctx: Context,
    project: str | None = None,
    include_closed: bool = False,
    needs_attention: bool = False,
) -> dict[str, Any]:
    """List goals (project optional; needs_attention=true for active Automatic goals needing action)."""
    path = f"/projects/{project}/goals" if project else "/goals"
    return await _call(
        ctx,
        "GET",
        path,
        params={
            "include_closed": include_closed or None,
            "needs_attention": needs_attention or None,
        },
    )


@tool(MANAGERS)
async def get_goal(
    ctx: Context,
    goal_id: str,
    include_history: bool = False,
) -> dict[str, Any]:
    """Read one goal with criteria, tasks, evidence, verdicts and blockers; include_history=true adds history."""
    detail = await _call(ctx, "GET", f"/goals/{goal_id}")
    if include_history:
        history = await _call(ctx, "GET", f"/goals/{goal_id}/history")
        detail["history"] = history["items"]
    return detail


@tool(MANAGERS)
async def manage_goal(
    ctx: Context,
    action: Literal[
        "list_specs",
        "preview_spec",
        "create",
        "edit",
        "adopt_revision",
        "review_criteria",
        "confirm_criteria",
        "activate",
        "pause",
        "resume",
        "cancel",
        "reopen",
        "complete",
        "update_mode",
        "link_task",
        "unlink_task",
        "escalate",
        "compare_latest",
    ],
    project: str | None = None,
    goal_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Manage a goal (project for list_specs/preview_spec/create, goal_id else).
    payload: expected_version (lifecycle), task_id (link/unlink), question (escalate)."""
    body = payload or {}
    if action == "list_specs":
        if not project:
            raise ToolError("project is required for list_specs")
        ref = body.get("ref")
        refresh = body.get("refresh") is True
        return await _call(
            ctx,
            "GET",
            f"/projects/{project}/specs",
            params={
                "ref": ref if isinstance(ref, str) and ref else None,
                "refresh": refresh or None,
            },
        )
    if action == "preview_spec":
        if not project:
            raise ToolError("project is required for preview_spec")
        return await _call(
            ctx, "POST", f"/projects/{project}/goals/preview-spec", json=body
        )
    if action == "create":
        if not project:
            raise ToolError("project is required for create")
        return await _call(ctx, "POST", f"/projects/{project}/goals", json=body)
    if not goal_id:
        raise ToolError(f"goal_id is required for {action}")
    if action == "edit":
        return await _call(ctx, "PATCH", f"/goals/{goal_id}", json=body)
    if action == "adopt_revision":
        return await _call(ctx, "POST", f"/goals/{goal_id}/revisions", json=body)
    if action == "review_criteria":
        return await _call(ctx, "POST", f"/goals/{goal_id}/criteria-review", json=body)
    if action == "confirm_criteria":
        return await _call(ctx, "POST", f"/goals/{goal_id}/confirm-criteria", json=body)
    if action == "activate":
        return await _call(ctx, "POST", f"/goals/{goal_id}/activate", json=body)
    if action == "pause":
        return await _call(ctx, "POST", f"/goals/{goal_id}/pause", json=body)
    if action == "resume":
        return await _call(ctx, "POST", f"/goals/{goal_id}/resume", json=body)
    if action == "cancel":
        return await _call(ctx, "POST", f"/goals/{goal_id}/cancel", json=body)
    if action == "reopen":
        return await _call(ctx, "POST", f"/goals/{goal_id}/reopen", json=body)
    if action == "complete":
        return await _call(ctx, "POST", f"/goals/{goal_id}/complete", json=body)
    if action == "update_mode":
        return await _call(ctx, "PATCH", f"/goals/{goal_id}/mode", json=body)
    if action == "link_task":
        return await _call(ctx, "POST", f"/goals/{goal_id}/tasks", json=body)
    if action == "unlink_task":
        task_id = body.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ToolError("payload.task_id is required for unlink_task")
        return await _call(ctx, "DELETE", f"/goals/{goal_id}/tasks/{task_id}")
    if action == "escalate":
        return await _call(ctx, "POST", f"/goals/{goal_id}/escalate", json=body)
    if action == "compare_latest":
        return await _call(ctx, "GET", f"/goals/{goal_id}/compare")
    raise ToolError(f"unsupported action: {action}")


@tool(MANAGERS)
async def review_goal_criterion(
    ctx: Context,
    goal_id: str,
    action: Literal["submit_evidence", "verify", "reject", "revoke"],
    criterion_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Submit evidence (kind, criterion_ids, summary, task_id/artifact_id/reference)
    or verdict (criterion_id, rationale, evidence_id) in payload."""
    body = dict(payload or {})
    if action == "submit_evidence":
        return await _call(ctx, "POST", f"/goals/{goal_id}/evidence", json=body)
    if not criterion_id:
        raise ToolError(f"criterion_id is required for {action}")
    body["verdict"] = action
    return await _call(
        ctx, "POST", f"/goals/{goal_id}/criteria/{criterion_id}/verdict", json=body
    )
