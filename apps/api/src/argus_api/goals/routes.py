"""REST routes for goals and the internal orchestrator's goal-assessment channel
(docs/specs/goals.spec.md 3.1-3.5, 6)."""

from __future__ import annotations

import asyncio
from typing import Annotated

from argus_core.conversations import ChatUsageAck
from argus_core.goals import (
    AgentGoalClaim,
    AgentGoalCycleFinish,
    AgentGoalUsageReport,
    GoalActivate,
    GoalCancel,
    GoalComplete,
    GoalConfirmCriteria,
    GoalCreate,
    GoalCriteriaReviewRequest,
    GoalCriterionVerdictCreate,
    GoalDecisionRef,
    GoalDetail,
    GoalDraftEdit,
    GoalEscalateCreate,
    GoalEvidence,
    GoalEvidenceCreate,
    GoalHistoryPage,
    GoalInspectionTaskRequest,
    GoalList,
    GoalModeUpdate,
    GoalPause,
    GoalReopen,
    GoalResume,
    GoalRevisionCreate,
    GoalSpecCompareResponse,
    GoalSpecPreviewRequest,
    GoalSpecPreviewResponse,
    GoalTaskLinkCreate,
    ProjectSpecsResponse,
)
from argus_core.knowledge import SLUG_PATTERN
from argus_core.tasks import Task
from fastapi import APIRouter, Header, Path, Query, Request, status

from argus_api.deps import AgentDep, CallerDep, DbDep, SettingsDep
from argus_api.errors import ForbiddenError
from argus_api.events import OverflowedError
from argus_api.goals import cycles, service
from argus_api.orchestrator import agent_system_pool

router = APIRouter(tags=["goals"])
Slug = Annotated[str, Path(pattern=SLUG_PATTERN)]
GoalCycleHeader = Annotated[
    str | None, Header(min_length=1, max_length=80, include_in_schema=False)
]


# -- Project-scoped goal routes -------------------------------------------------


@router.get("/projects/{slug}/specs")
async def list_project_specs(
    slug: Slug,
    request: Request,
    db: DbDep,
    caller: CallerDep,
    ref: Annotated[str | None, Query(max_length=200)] = None,
    refresh: bool = False,
) -> ProjectSpecsResponse:
    """List a project's Markdown specs at one resolved commit, annotated with
    open or draft goals (project-specs spec 3.1). `refresh=true` rebuilds the
    exact-commit cache from the forge."""
    return await service.list_project_specs(
        db, request.app.state.pr_checker, slug, ref, caller, refresh=refresh
    )


@router.post("/projects/{slug}/goals/preview-spec")
async def preview_goal_spec(
    slug: Slug,
    body: GoalSpecPreviewRequest,
    request: Request,
    db: DbDep,
    caller: CallerDep,
) -> GoalSpecPreviewResponse:
    """Resolve ref to a commit and read a Markdown spec via PrChecker outside any
    write transaction, proposing initial criteria deterministically."""
    return await service.preview_spec(
        db, request.app.state.pr_checker, slug, body, caller
    )


@router.post(
    "/projects/{slug}/goals/inspection-task", status_code=status.HTTP_201_CREATED
)
async def create_goal_inspection_task(
    slug: Slug,
    body: GoalInspectionTaskRequest,
    db: DbDep,
    caller: CallerDep,
) -> Task:
    """Create an explicit repository inspection task when the forge API cannot
    serve a spec file (billed separately from subsequent goal automation)."""
    async with db.write() as tx:
        return await service.create_inspection_task(tx, slug, body, caller)


@router.get("/goals")
async def list_all_goals(
    db: DbDep,
    caller: CallerDep,
    include_closed: bool = False,
    needs_attention: bool = False,
) -> GoalList:
    """List goals across all projects. Set `needs_attention=true` to return
    only active Automatic goals that have a pending assessment or actionable
    unverified criteria with no work in flight."""
    async with db.read() as conn:
        items = await service.list_goals(
            conn,
            None,
            caller,
            include_closed=include_closed,
            needs_attention=needs_attention,
            now=db.now(),
        )
    return GoalList(items=items)


@router.get("/projects/{slug}/goals")
async def list_project_goals(
    slug: Slug,
    db: DbDep,
    caller: CallerDep,
    include_closed: bool = False,
    needs_attention: bool = False,
) -> GoalList:
    """List a project's goals; completed and cancelled goals stay hidden unless
    `include_closed=true`."""
    async with db.read() as conn:
        items = await service.list_goals(
            conn,
            slug,
            caller,
            include_closed=include_closed,
            needs_attention=needs_attention,
            now=db.now(),
        )
    return GoalList(items=items)


@router.post("/projects/{slug}/goals", status_code=status.HTTP_201_CREATED)
async def create_project_goal(
    slug: Slug,
    body: GoalCreate,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    """Create a new goal draft in a non-`global` project."""
    async with db.write() as tx:
        return await service.create_goal(tx, slug, body, caller)


# -- Goal detail, revisions, evidence, verdicts, lifecycle ----------------------


@router.get("/goals/{goal_id}")
async def get_goal(goal_id: str, db: DbDep, caller: CallerDep) -> GoalDetail:
    service.require_goal_reader(caller)
    async with db.read() as conn:
        return await service.get_goal_detail(conn, goal_id)


@router.get("/goals/{goal_id}/history")
async def get_goal_history(
    goal_id: str,
    db: DbDep,
    caller: CallerDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> GoalHistoryPage:
    async with db.read() as conn:
        items = await service.goal_history(conn, goal_id, caller, limit=limit)
    return GoalHistoryPage(items=items)


@router.get("/goals/{goal_id}/compare")
async def compare_goal_spec(
    goal_id: str,
    request: Request,
    db: DbDep,
    caller: CallerDep,
) -> GoalSpecCompareResponse:
    """Compare a spec goal's pinned revision with the latest commit on its ref."""
    return await service.compare_with_latest(
        db, request.app.state.pr_checker, goal_id, caller
    )


@router.patch("/goals/{goal_id}")
async def edit_goal_draft(
    goal_id: str,
    body: GoalDraftEdit,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.edit_draft(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/revisions")
async def adopt_goal_revision(
    goal_id: str,
    body: GoalRevisionCreate,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    """Admin-only: adopt a new revision on a paused or draft goal."""
    async with db.write() as tx:
        return await service.adopt_revision(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/criteria-review")
async def review_goal_criteria(
    goal_id: str,
    body: GoalCriteriaReviewRequest,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    """Start the agent review of a spec draft's criteria: an ordinary read-only task,
    billed to a subscription account, never to a paid API key."""
    async with db.write() as tx:
        return await service.request_criteria_review(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/confirm-criteria")
async def confirm_goal_criteria(
    goal_id: str,
    body: GoalConfirmCriteria,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    """Admin-only: confirm criteria as trusted operator requirements or withdraw. On a
    spec draft this applies the finished criteria review, with the caller's edits."""
    async with db.write() as tx:
        return await service.confirm_criteria(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/activate")
async def activate_goal(
    goal_id: str,
    body: GoalActivate,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.activate_goal(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/pause")
async def pause_goal(
    goal_id: str,
    body: GoalPause,
    db: DbDep,
    caller: CallerDep,
    x_argus_goal_cycle: GoalCycleHeader = None,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.pause_goal(
            tx, goal_id, body, caller, goal_cycle=x_argus_goal_cycle
        )


@router.post("/goals/{goal_id}/resume")
async def resume_goal(
    goal_id: str,
    body: GoalResume,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.resume_goal(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/cancel")
async def cancel_goal(
    goal_id: str,
    body: GoalCancel,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.cancel_goal(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/reopen")
async def reopen_goal(
    goal_id: str,
    body: GoalReopen,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.reopen_goal(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/complete")
async def complete_goal(
    goal_id: str,
    body: GoalComplete,
    request: Request,
    db: DbDep,
    caller: CallerDep,
    x_argus_goal_cycle: GoalCycleHeader = None,
) -> GoalDetail:
    verified = await service.verify_spec_delivery(
        db, request.app.state.pr_checker, goal_id, body, caller
    )
    async with db.write() as tx:
        return await service.complete_goal(
            tx,
            goal_id,
            body,
            caller,
            verified_spec_task=verified,
            goal_cycle=x_argus_goal_cycle,
        )


@router.patch("/goals/{goal_id}/mode")
async def update_goal_mode(
    goal_id: str,
    body: GoalModeUpdate,
    db: DbDep,
    caller: CallerDep,
) -> GoalDetail:
    """Admin-only: switch mode while paused or extend cycle budget."""
    async with db.write() as tx:
        return await service.update_mode_or_budget(tx, goal_id, body, caller)


@router.post("/goals/{goal_id}/tasks")
async def link_goal_task(
    goal_id: str,
    body: GoalTaskLinkCreate,
    db: DbDep,
    caller: CallerDep,
    x_argus_goal_cycle: GoalCycleHeader = None,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.link_task(
            tx, goal_id, body, caller, goal_cycle=x_argus_goal_cycle
        )


@router.delete("/goals/{goal_id}/tasks/{task_id}")
async def unlink_goal_task(
    goal_id: str,
    task_id: str,
    db: DbDep,
    caller: CallerDep,
    x_argus_goal_cycle: GoalCycleHeader = None,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.unlink_task(
            tx, goal_id, task_id, caller, goal_cycle=x_argus_goal_cycle
        )


@router.post("/goals/{goal_id}/evidence", status_code=status.HTTP_201_CREATED)
async def submit_goal_evidence(
    goal_id: str,
    body: GoalEvidenceCreate,
    db: DbDep,
    caller: CallerDep,
    x_argus_goal_cycle: GoalCycleHeader = None,
) -> GoalEvidence:
    async with db.write() as tx:
        return await service.submit_evidence(
            tx, goal_id, body, caller, goal_cycle=x_argus_goal_cycle
        )


@router.post("/goals/{goal_id}/criteria/{criterion_id}/verdict")
async def review_goal_criterion(
    goal_id: str,
    criterion_id: str,
    body: GoalCriterionVerdictCreate,
    db: DbDep,
    caller: CallerDep,
    x_argus_goal_cycle: GoalCycleHeader = None,
) -> GoalDetail:
    async with db.write() as tx:
        return await service.record_verdict(
            tx,
            goal_id,
            criterion_id,
            body,
            caller,
            goal_cycle=x_argus_goal_cycle,
        )


@router.post("/goals/{goal_id}/escalate", status_code=status.HTTP_201_CREATED)
async def escalate_goal(
    goal_id: str,
    body: GoalEscalateCreate,
    db: DbDep,
    caller: CallerDep,
    x_argus_goal_cycle: GoalCycleHeader = None,
) -> GoalDecisionRef:
    """Open a human-audience goal decision in Inbox."""
    async with db.write() as tx:
        return await service.escalate_goal(
            tx, goal_id, body, caller, goal_cycle=x_argus_goal_cycle
        )


# -- Orchestrator goal-assessment channel (goals spec 3.4 #2) -------------------


async def _require_orchestrator_agent(db, agent_id: str) -> None:
    async with (
        db.read() as conn,
        conn.execute("SELECT role FROM agents WHERE id = ?", (agent_id,)) as cur,
    ):
        row = await cur.fetchone()
    if row is None or row["role"] != "orchestrator":
        raise ForbiddenError(
            "goal assessment channel requires an orchestrator agent",
            code="not_orchestrator_agent",
        )


async def _require_internal_orchestrator(db, agent_id: str) -> None:
    async with db.read() as conn:
        if await agent_system_pool(conn, agent_id) != "orchestrator":
            raise ForbiddenError(
                "goal usage reporting is only for the internal orchestrator",
                code="not_internal_orchestrator",
            )


@router.get("/agents/me/goals/claim")
async def claim_goal_assessment(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    agent_id: AgentDep,
    wait_s: Annotated[float, Query(ge=0, le=30)] = 0,
) -> AgentGoalClaim | None:
    """Long-poll via the in-process event bus for the next pending Automatic
    goal assessment, reserving one cycle atomically. Open to built-in and
    registered external orchestrator agents."""
    await _require_orchestrator_agent(db, agent_id)
    disk_guard = request.app.state.disk_guard
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s

    with db.bus.subscribe() as sub:
        while True:
            disk_guard.require_admission()
            async with db.read() as conn:
                ready = await cycles.has_claimable_goal(
                    conn, db.now(), settings.model_policy_path, agent_id
                )
            if ready:
                async with db.write() as tx:
                    claimed = await cycles.claim_next_goal(
                        tx,
                        agent_id=agent_id,
                        path=settings.model_policy_path,
                        disk_guard=disk_guard,
                    )
                if claimed is not None:
                    return claimed
            remaining = deadline - loop.time()
            if wait_s <= 0 or remaining <= 0:
                return None
            try:
                async with asyncio.timeout(min(remaining, 2.0)):
                    await sub.next_matching(
                        lambda ev: (
                            ev.subject_type == "goal"
                            and ev.kind
                            in (
                                "goal.assessment_queued",
                                "goal.cycle_finished",
                                "goal.cycle_released",
                            )
                        )
                    )
            except (TimeoutError, OverflowedError):
                pass


@router.post("/agents/me/goals/{goal_id}/usage")
async def post_goal_usage(
    goal_id: str,
    body: AgentGoalUsageReport,
    db: DbDep,
    settings: SettingsDep,
    agent_id: AgentDep,
) -> ChatUsageAck:
    """Record per-step model spend during a goal cycle against the shared
    orchestrator daily budget."""
    await _require_internal_orchestrator(db, agent_id)
    async with db.write() as tx:
        capped = await cycles.record_goal_step_usage(
            tx,
            goal_id,
            body.cycle_id,
            body.usage,
            settings.pricing_file,
            settings.model_policy_path,
        )
    return ChatUsageAck(cap_reached=capped)


@router.post(
    "/agents/me/goals/{goal_id}/cycles/{cycle_id}/finish",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def finish_goal_cycle(
    goal_id: str,
    cycle_id: str,
    body: AgentGoalCycleFinish,
    db: DbDep,
    agent_id: AgentDep,
) -> None:
    """Finish, release, or abort a reserved goal cycle."""
    await _require_orchestrator_agent(db, agent_id)
    async with db.write() as tx:
        await cycles.finish_goal_cycle(tx, goal_id, cycle_id, body, agent_id)
