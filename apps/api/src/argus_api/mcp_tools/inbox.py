"""Inbox, decision and bounded event-wait MCP tools."""

from typing import Annotated, Literal

from mcp.server.mcpserver import Context
from pydantic import BaseModel, Field

from argus_api.mcp_tools._core import (
    MANAGERS,
    DecisionKindArg,
    InboxState,
    ViewArg,
    _call,
    tool,
)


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
    """Items waiting on you, oldest first (`order="impact"` puts rows blocking the
    most tasks first; `blocking_only=true` keeps rows with `impact >= 1`). Includes
    blocked, in-review, awaiting-approval, quiet, and dependency-stuck tasks plus
    open pool/knowledge decisions, with `blocks`, `impact`, `groups`, `stuck`, and
    totals. `view="summary"` (default) truncates questions to 300 chars; `"detail"`
    embeds full task/decision objects; `"actionable"` adds bounded question/spec
    excerpts, advisory `authority`, option `effects`, checklist/WIP/delivery evidence
    (`worker_claim` is unverified) and an unexecuted `next` hint (`forge=true` adds
    up to 5 live PR reads)."""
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
    """Answer an open decision addressed to you (`choice` from its options and/or
    `text` notes). Pass a fresh `request_id` so retries replay safely. Review
    `accept_with_deviation` requires owner-authorized text naming the deviation.
    `promote="pr"` with `approve` (admin only) promotes a routine finding into a
    `pr_merged` task with `repository:write`."""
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
    blocked/in review/awaiting approval, a dependency failed) or a queued
    Automatic goal; then get_inbox and list_goals."""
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
