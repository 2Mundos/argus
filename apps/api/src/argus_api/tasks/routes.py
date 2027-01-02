import asyncio
from datetime import timedelta
from typing import Annotated, Any, Literal

from argus_core import google_auth
from argus_core.accounts import NativeSessionReport
from argus_core.auth import Scope
from argus_core.continuation import (
    ContinuationUpdate,
    EffectiveContinuation,
    ObservationRequest,
)
from argus_core.cost import TaskCost
from argus_core.delivery import Delivery, DeliveryReconciliation, PrBinding
from argus_core.delivery_process import DeliveryProcess
from argus_core.difficulty import chain_for
from argus_core.execution_chains import ExecutionReport, ExecutionReportResult
from argus_core.resumability import DEFAULT_READ_BOUND, ResumabilityReport
from argus_core.task_edit import (
    RetryOverrides,
    TaskAttempt,
    TaskAttemptSummary,
    TaskEdit,
)
from argus_core.tasks import (
    ANSWER_PENDING,
    ENV_BLOCK_REASONS,
    TERMINAL,
    ClaimedTask,
    PriorWorkspace,
    Task,
    TaskCreate,
    TaskResult,
    TaskState,
    validate_milestone,
)
from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from argus_api.access import (
    is_global_reader,
    require_task_readable,
    worker_task_filter,
)
from argus_api.accounts import google_refresh, local_health, pricing
from argus_api.accounts import service as accounts
from argus_api.artifacts.store import LocalArtifactStore
from argus_api.db import utcnow
from argus_api.deps import (
    AdminDep,
    AgentDep,
    CallerDep,
    DbDep,
    ManagerDep,
    SecretsDep,
    SettingsDep,
    TokenDep,
)
from argus_api.engines.router import DEFAULT_EXECUTORS
from argus_api.errors import (
    ConflictError,
    ForbiddenError,
    ValidationFailedError,
)
from argus_api.events import Event, OverflowedError
from argus_api.fleet.task_workspace_recovery import DEFAULT_MAX_BYTES
from argus_api.knowledge import service as knowledge
from argus_api.paging import DEFAULT_LIMIT
from argus_api.settings import service as settings_svc
from argus_api.tasks import (
    changes,
    command_blocked,
    deliverable,
    delivery,
    delivery_handoff,
    execution_routes,
    finalization,
    independent_review,
    log,
    pr_binding,
    pr_open,
    prerequisites,
    queue,
    quota_resume,
    recovery,
    resumability,
    review_rounds,
    route,
    service,
    steers,
    views,
    workspace_recovery,
)
from argus_api.tasks import (
    cost as task_cost,
)
from argus_api.tasks import (
    delivery_process as task_process,
)
from argus_api.tasks.prerequisites import PrerequisitesView
from argus_api.tasks.quota_resume import QuotaResumeTaken
from argus_api.tasks.views import TaskPage


def _artifact_store(request: Request) -> LocalArtifactStore:
    return request.app.state.artifacts


StoreDep = Annotated[LocalArtifactStore, Depends(_artifact_store)]

router = APIRouter(prefix="/tasks", tags=["tasks"])


class ClaimRequest(BaseModel):
    capabilities: list[str] = []
    wait_s: float = Field(default=0, ge=0, le=30)
    # Account providers the runtime can apply: a task restricted to others is skipped.
    runtime_providers: list[str] = []
    # `proxy`: any reserved engine/executor leases carry opaque proxy tokens and
    # empty `credential` dicts (credential-proxy spec 3.1).
    credential_delivery: Literal["inline", "proxy"] = "inline"


@router.post("/{task_id}/execution", response_model=None)
async def report_execution(
    task_id: str, body: ExecutionReport, db: DbDep, agent_id: AgentDep
) -> ExecutionReportResult | Response:
    """Acknowledge the exact selection, or advance after stopping the complete runtime.

    Returns 200 with `paused: true` when a quota hold keeps the claim in place
    (session continuity 3.2); otherwise 204.
    """
    async with db.write() as tx:
        result = await execution_routes.report(tx, task_id, agent_id, body)
    if result.paused:
        return result
    return Response(status_code=204)


class CompleteRequest(BaseModel):
    attempt: int
    result: TaskResult
    # Session continuity 3.4: first write wins on the attempt row.
    native_session: NativeSessionReport | None = None


class RunEndedRequest(BaseModel):
    attempt: int


class RunEnded(BaseModel):
    """`refusal` names the one reason the run did not enter review; the task then
    stays claimed (task delivery process spec 3.8)."""

    handed_off: bool
    refusal: str | None = None
    task: Task


class ProgressRequest(BaseModel):
    attempt: int
    message: str = Field(min_length=1, max_length=2000)
    percent: int | None = Field(default=None, ge=0, le=100)
    # A milestone (progress-milestones spec 3.1): a kind from the closed set and its data.
    kind: str | None = None
    data: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _milestone(self) -> "ProgressRequest":
        validate_milestone(self.kind, self.data)
        return self


class LogRequest(BaseModel):
    attempt: int
    source: log.Source
    lines: list[str] = Field(min_length=1, max_length=log.MAX_LINES)


class FailRequest(BaseModel):
    attempt: int
    error: str = Field(min_length=1)
    reason: Literal[
        "worker_fail",
        "channel_error",
        "provider_failure",
        "quota",
        "account_unavailable",
        "runtime_switch_failed",
        "context_overflow",
        "verification_failed",
        "session_lost",
    ] = "worker_fail"
    """Why the attempt failed: the worker said so, or the channel detected it.
    `session_lost` is a vanished session container (stall visibility).
    `account_unavailable` is a lease or apply error: admission, like `quota`, so it
    spends no attempt. The
    difficulty raisers are `context_overflow` and `verification_failed`."""
    native_session: NativeSessionReport | None = None
    """The engine session to offer the next claim; read only for a quota pause."""
    oom_kill: bool = False
    """The channel's evidence that the `session_lost` session was OOM-killed:
    Docker's `OOMKilled` with exit 137 on the container it saw (failure classes
    3.2.1). Only valid with `session_lost`."""
    details: list[Annotated[str, Field(max_length=300)]] = Field(
        default_factory=list, max_length=20
    )
    """Why the API rejected the worker's reply (the `details` of a 422): kept in the
    `task.fail` event, the error text and the task log."""


class DependenciesRequest(BaseModel):
    depends_on: list[str] = Field(max_length=service.MAX_DEPENDENCIES)
    expected_version: str = Field(min_length=1)  # the task's `version`


class BulkArchiveRequest(BaseModel):
    """Which terminal tasks to archive: all of `states`, narrowed by project and
    by how long ago they last changed. `dry_run` only counts."""

    states: list[TaskState] = Field(min_length=1)
    project: str | None = None
    older_than_days: int | None = Field(default=None, ge=0)
    dry_run: bool = False


class BulkArchiveResult(BaseModel):
    count: int  # tasks archived, or that would be with `dry_run`
    dry_run: bool


class ReleaseRequest(BaseModel):
    reason: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=service.RELEASE_REASON_MAX
        ),
    ]
    """Why the operator takes the task back (recorded on the event and attempt)."""
    attempt: int | None = None
    """Compare-and-set guard: release only if this is still the current attempt."""


class ForceAcceptRequest(BaseModel):
    reason: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=service.FORCE_ACCEPT_REASON_MAX,
        ),
    ]
    """Why the owner closes the task as accepted (recorded on the disposition)."""
    expected_version: str | None = None
    """The task's `version`; a mismatch is 409 `stale_version`."""


class BlockRequest(BaseModel):
    attempt: int
    reason: str = Field(min_length=1)
    """An environment problem (failure classes 3.3): one of `ENV_BLOCK_REASONS`.
    Or `answer_pending`: nobody answered the question that paused this claim, so the
    task waits as `blocked` on it. 409 `not_paused` when no question holds the claim."""
    error: str | None = Field(default=None, max_length=1500)
    workspace_refused: bool = False
    """The workspace fence refused the claim before it created or changed anything: the
    server records the attempt's checkpoint step as `nothing_to_save` in the same
    transaction (task workspace 3.7). Honoured only for the fence's own reasons."""
    native_session: NativeSessionReport | None = None
    """Observed engine session for the ending attempt (session continuity 3.4)."""

    @field_validator("reason")
    @classmethod
    def _environment(cls, value: str) -> str:
        allowed = ENV_BLOCK_REASONS | {ANSWER_PENDING}
        if value not in allowed:
            raise ValueError(f"reason must be one of {sorted(allowed)}")
        return value


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_task(
    body: TaskCreate,
    db: DbDep,
    caller: CallerDep,
    settings: SettingsDep,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=200)] = None,
    x_argus_chat_turn: Annotated[
        str | None, Header(min_length=1, max_length=80, include_in_schema=False)
    ] = None,
    x_argus_goal_cycle: Annotated[
        str | None, Header(min_length=1, max_length=80, include_in_schema=False)
    ] = None,
) -> Task:
    """Orchestrators and admins create any task; workers only subtasks of a task
    they hold. Past the per-agent hourly limit, an agent's new tasks wait for
    human approval (a `policy` decision) instead of being refused. A retry with
    the same `Idempotency-Key` and body returns the task the first call created;
    the same key with another body is 409 `idempotency_key_reused`."""
    import hashlib

    from argus_api.goals import fencing as goal_fencing
    from argus_api.goals import service as goals_service

    if body.integrations and caller.scope is not Scope.ADMIN:
        # A credential grant is an operator decision (integrations spec 3.6).
        raise ForbiddenError(
            "only an admin may opt a task into integrations",
            code="integration_admin_only",
        )
    if body.goal_criterion_ids and not body.goal_id and not x_argus_goal_cycle:
        raise ValidationFailedError(
            "goal_criterion_ids requires goal_id outside an automatic goal turn",
            code="goal_id_required",
        )
    as_worker = caller.agent_id if caller.scope is Scope.WORKER else None
    limit = settings.max_tasks_per_agent_hour
    hourly_limit = limit if caller.agent_id is not None and limit > 0 else None
    digest = hashlib.sha256(
        body.model_dump_json(exclude_unset=True).encode()
    ).hexdigest()
    async with db.write() as tx:
        (
            live_cycle,
            dedup_task_id,
            cycle_cids,
        ) = await goal_fencing.check_create_dispatch(
            tx.conn,
            tx.now,
            caller,
            x_argus_goal_cycle,
            project=body.project,
            digest=digest,
            goal_id=body.goal_id,
            criterion_ids=body.goal_criterion_ids,
        )
        if dedup_task_id is not None:
            return await service.get_task(tx.conn, dedup_task_id)
        ext_cids: list[str] = []
        # A replay changes nothing, so it neither validates nor links again.
        links_goal = (
            live_cycle is None
            and body.goal_id is not None
            and not await service.is_replay(tx.conn, caller.actor, idempotency_key)
        )
        if links_goal and body.goal_id is not None:
            goals_service.require_goal_reader(caller)
            ext_cids = await goals_service.validate_task_goal_link(
                tx.conn, body.goal_id, body.project, body.goal_criterion_ids
            )
        task = await service.create_task(
            tx,
            body,
            caller.actor,
            as_worker=as_worker,
            hourly_limit=hourly_limit,
            idempotency_key=idempotency_key,
            chat_turn=x_argus_chat_turn,
            dsh_enabled=settings.dsh_enabled,
        )
        if live_cycle is not None:
            await goal_fencing.record_create_dispatch(
                tx,
                live_cycle,
                task.id,
                digest,
                caller.actor,
                criterion_ids=cycle_cids,
            )
        elif links_goal and body.goal_id is not None:
            await goals_service.attach_created_task_to_goal(
                tx,
                body.goal_id,
                task.id,
                task.project,
                ext_cids,
                caller.actor,
            )
        return task


@router.get("/queue")
async def get_queue(
    db: DbDep,
    caller: ManagerDep,
    project: str | None = None,
    state: Annotated[list[queue.QueueState] | None, Query()] = None,
) -> queue.Queue:
    """Every blocked, claimed, ready, in-review and awaiting-approval task (never
    historical or pending ones), at most 200 rows, with the open decision's full id,
    kind and question excerpt, and totals per state."""
    async with db.snapshot() as snap:
        return await queue.get_queue(snap, project=project, states=state)


@router.get("")
async def list_tasks(
    db: DbDep,
    caller: CallerDep,
    state: Annotated[list[TaskState] | None, Query()] = None,
    project: str | None = None,
    kind: str | None = None,
    assignee: str | None = None,
    archived: bool = False,
    ids: str | None = None,
    view: views.TaskView = "summary",
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    q: str | None = None,
    hide_review_children: bool = False,
) -> TaskPage:
    """Tasks newest first, in pages (max 100). `assignee` is the agent holding a
    task now (claimed tasks only). `ids` (comma-separated, max 50) is a batch read
    instead: no other filter, no paging, unknown ids in `missing`. Archived tasks
    are left out unless `archived=true`, which lists only those. Workers only see
    tasks they have leased. Optional `q` is literal substring search over title
    and spec (task discovery). `view=compact` returns only id, title, state, attempt,
    max_attempts, block_reason, progress_message, created_at and updated_at (no refs,
    models or `matches`): the cheapest way to scan many tasks. `hide_review_children=true`
    leaves out `code_review` and `review_verification` tasks that have a parent (their rounds are read with
    `GET /tasks/{id}/reviews`) and adds `review_badge` to parents with rounds; it is
    off by default."""
    scope = worker_task_filter(caller)
    async with db.snapshot() as snap:
        if ids is not None:
            if (
                state
                or project
                or kind
                or assignee
                or archived
                or cursor
                or q
                or hide_review_children
            ):
                raise ValidationFailedError(
                    "ids is a batch read; it takes no other filter or cursor",
                    code="ids_exclusive",
                )
            return await views.get_tasks(snap, ids.split(","), view, task_scope=scope)
        return await views.list_tasks(
            snap,
            states=state,
            project=project,
            kind=kind,
            assignee=assignee,
            archived=archived,
            view=view,
            limit=limit,
            cursor=cursor,
            task_scope=scope,
            q=q,
            hide_review_children=hide_review_children,
        )


@router.post(
    "/claim",
    response_model=ClaimedTask,
    responses={204: {"description": "No matching task became ready within wait_s"}},
)
async def claim_task(
    request: Request,
    body: ClaimRequest,
    db: DbDep,
    agent_id: AgentDep,
    settings: SettingsDep,
    secrets: SecretsDep,
) -> ClaimedTask | Response:
    """Claim a ready task, long-polling up to `wait_s` seconds for one."""
    disk_guard = request.app.state.disk_guard
    proxy = body.credential_delivery == "proxy"
    proxy_base = settings.credential_proxy_client_addr
    if proxy and (settings.credential_proxy_bind is None or proxy_base is None):
        raise ConflictError(
            "the credential proxy is disabled", code="credential_proxy_disabled"
        )
    local_served_models = await local_health.served_models_for_leases(
        db, secrets, request.app.state.local_health
    )
    await google_refresh.refresher_for(request.app.state).refresh_for_lease(db, secrets)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + body.wait_s
    with db.bus.subscribe() as sub:
        while True:
            # Re-checked every pass (not only before the poll): a guard that
            # refuses while the caller waits gets `disk_low`, not a timeout.
            disk_guard.require_admission()
            minter = request.app.state.credential_proxy.tokens if proxy else None
            async with db.write() as tx:
                task, engine_lease, executor_lease = await accounts.claim(
                    tx,
                    agent_id,
                    body.capabilities,
                    body.runtime_providers,
                    secrets,
                    default_timeout_s=settings.task_timeout_s,
                    disk_guard=disk_guard,
                    local_served_models=local_served_models,
                    dsh_enabled=settings.dsh_enabled,
                    proxy=proxy,
                    proxy_minter=minter,
                    proxy_base=proxy_base if proxy else None,
                )
                project_repository = (
                    await delivery.project_repository_url(tx.conn, task.project)
                    if task is not None
                    else None
                )
            if task is not None:
                async with db.read() as conn:
                    refs = await knowledge.refs_for_task(
                        conn,
                        task,
                        now=utcnow(),
                        stale_after=timedelta(days=settings.knowledge_stale_days),
                    )
                    policy, revision = await settings_svc.effective_model_policy(
                        conn, settings.model_policy_path, task.project
                    )
                    exec_overrides = await settings_svc.effective_difficulty_executors(
                        conn,
                        settings.model_policy_path,
                        task.project,
                        env_difficulty_executors=settings.difficulty_executors,
                    )
                    difficulty_executors = list(
                        chain_for(task.difficulty, exec_overrides, DEFAULT_EXECUTORS)
                    )
                    git_identity = await settings_svc.claim_git_identity(
                        conn, task.project
                    )
                    command_guard_enabled = (
                        await settings_svc.claim_command_guard_enabled(
                            conn, task.project
                        )
                    )
                    auto_merge = await settings_svc.auto_merge_enabled(
                        conn, task.project
                    )
                    acceptance_enabled = await settings_svc.acceptance_enabled(
                        conn, task.project
                    )
                    forge_review = await settings_svc.forge_agentic_review_required(
                        conn, task.project
                    )
                    indep_setting = await settings_svc.get_review(
                        conn, settings.model_policy_path, task.project
                    )
                    indep_required = (
                        indep_setting.mode != "off"
                        and task.kind != independent_review.CODE_REVIEW_KIND
                        and not await independent_review.is_waived(conn, task.id)
                    )
                    # A reviewer's fix push of a held branch opens no PR either.
                    before_pr = (
                        indep_required
                        or (
                            indep_setting.mode != "off"
                            and task.kind == independent_review.CODE_REVIEW_KIND
                        )
                    ) and await settings_svc.review_before_pr_enabled(
                        conn, task.project
                    )
                    refs_only = await settings_svc.pr_body_refs_only_enabled(
                        conn, task.project
                    )
                    approved_pr, approved_head = (
                        await independent_review.reviewed_approval_of(conn, task.id)
                        if indep_required
                        else (None, None)
                    )
                    switch = await service.attempt_model_switch(
                        conn, task.id, task.attempt
                    )
                    unknown = await steers.previous_unknown(conn, task.id, task.attempt)
                    resume = await quota_resume.offered(conn, task.id, task.attempt)
                    prior = await finalization.prior_workspaces(
                        conn, task.id, task.attempt, utcnow()
                    )
                    execution = await execution_routes.current(
                        conn, task.id, task.attempt
                    )
                if (
                    engine_lease is not None
                    and engine_lease.provider == google_auth.PROVIDER
                    and engine_lease.proxy is None
                ):
                    await google_refresh.refresher_for(
                        request.app.state
                    ).refresh_account(db, secrets, engine_lease.account_id)
                    async with (
                        db.read() as conn,
                        conn.execute(
                            "SELECT secret_ref FROM accounts WHERE id = ?",
                            (engine_lease.account_id,),
                        ) as cur,
                    ):
                        row = await cur.fetchone()
                    if row is not None:
                        from argus_api.secrets import ref_name

                        name = ref_name(row["secret_ref"])
                        refreshed = secrets.get(name) if name else None
                        if refreshed is not None:
                            engine_lease = engine_lease.model_copy(
                                update={"credential": refreshed}
                            )
                if (
                    execution is not None
                    and execution.executor is not None
                    and execution.executor.selector.provider == google_auth.PROVIDER
                    and (
                        engine_lease is None
                        or execution.executor.account_id != engine_lease.account_id
                    )
                ):
                    await google_refresh.refresher_for(
                        request.app.state
                    ).refresh_account(db, secrets, execution.executor.account_id)
                if execution is not None and executor_lease is None:
                    async with db.read() as conn:
                        executor_lease = await execution_routes.executor_delivery(
                            conn, execution, agent_id, secrets
                        )
                async with db.read() as conn:
                    forge = await task_process.read_forge(
                        conn, request.app.state.pr_checker, task
                    )
                async with db.write() as tx:
                    process = await task_process.refresh(tx, task.id, forge)
                if engine_lease is not None:
                    # A claim is never in-process: the worker endpoint.
                    engine_lease = await local_health.deliver(
                        request.app.state.local_health, engine_lease, "worker"
                    )
                if executor_lease is not None:
                    executor_lease = await local_health.deliver(
                        request.app.state.local_health, executor_lease, "worker"
                    )
                return ClaimedTask(
                    **task.model_copy(
                        update={"delivery_process": process}
                    ).model_dump(),
                    knowledge_refs=refs,
                    engine_lease=engine_lease,
                    execution=execution,
                    executor_lease=executor_lease,
                    model_policy=None if execution else policy,
                    model_policy_revision=None if execution else revision,
                    model_switch=switch,
                    steer_unknown=unknown,
                    quota_resume=resume,
                    prior_workspaces=prior,
                    project_repository=project_repository,
                    difficulty_executors=None if execution else difficulty_executors,
                    git_identity=git_identity,
                    command_guard_enabled=command_guard_enabled,
                    auto_merge=auto_merge,
                    acceptance_enabled=acceptance_enabled,
                    forge_agentic_review_required=forge_review,
                    independent_review_required=indep_required,
                    independent_review_approved_pr=approved_pr,
                    independent_review_approved_head=approved_head,
                    review_before_pr=before_pr,
                    pr_body_refs_only=refs_only,
                )
            remaining = deadline - loop.time()
            try:
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    await sub.next_matching(_became_ready)
            except OverflowedError:
                continue  # missed events: just try to claim again
            except TimeoutError:
                return Response(status_code=status.HTTP_204_NO_CONTENT)


def _became_ready(event: Event) -> bool:
    return event.subject_type == "task" and event.data.get("to") == TaskState.READY


@router.get("/{task_id}")
async def get_task(
    task_id: str, request: Request, db: DbDep, caller: CallerDep
) -> views.TaskRead:
    async with db.snapshot() as snap:
        await require_task_readable(snap.conn, caller, task_id)
        return await views.read_task(
            snap.conn, task_id, snap.now, include_goals=caller.scope is not Scope.WORKER
        )


@router.get("/{task_id}/reviews")
async def get_review_rounds(
    task_id: str, db: DbDep, caller: CallerDep
) -> review_rounds.ReviewRounds:
    """The task's independent review rounds, oldest first (round 1): verdict, reviewed
    head, findings, reviewer model and report artifacts of each `code_review` child.
    Read-only; empty when the task was never reviewed."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        await service.task_row(conn, task_id)  # 404 for an unknown task
        return await review_rounds.review_rounds(conn, task_id)


@router.get("/{task_id}/process")
async def get_process(
    task_id: str, request: Request, db: DbDep, caller: CallerDep
) -> DeliveryProcess:
    """The task's stored delivery process: effective policy with source and revision
    per field, every step with its skip, wait or block reason, and the typed next
    action. Transitions and forge events refresh it; only a task never refreshed is
    read and refreshed here. Unread evidence fails closed."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
    return await task_process.current(db, request.app.state.pr_checker, task_id)


@router.get("/{task_id}/delivery")
async def get_delivery(
    task_id: str, request: Request, db: DbDep, caller: CallerDep
) -> Delivery | None:
    """The state of the task's pull request as the forge shows it (open | merged |
    closed | unknown), when the task names one unambiguously, else null. Read-only:
    a merge flags the task for review and never closes or accepts it."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        task = await service.get_task(conn, task_id)
        return await delivery.delivery_of(conn, request.app.state.pr_checker, task)


@router.get("/{task_id}/cost")
async def get_task_cost(
    task_id: str, db: DbDep, caller: CallerDep, settings: SettingsDep
) -> TaskCost:
    """What the task has spent, in total and per attempt, against its budget (task
    cost 3.2). Estimates; workers only read tasks they have leased."""
    table = pricing.load(settings.pricing_file)
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        return await task_cost.task_cost(conn, task_id, table)


@router.get("/{task_id}/prerequisites")
async def get_prerequisites(
    task_id: str,
    request: Request,
    db: DbDep,
    caller: CallerDep,
    expected_base: str | None = None,
) -> PrerequisitesView:
    """Evidence for each direct dependency: forge-merged on an expected base or a
    listed artifact re-verified, distinguished from task_succeeded. Read-only;
    enforced is always false (task discovery)."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        task = await service.get_task(conn, task_id)
        collected = await prerequisites.collect(
            conn,
            request.app.state.pr_checker,
            task,
            expected_base=expected_base,
        )
    return await prerequisites.evaluate(
        request.app.state.pr_checker,
        request.app.state.artifacts,
        collected,
    )


@router.post("/{task_id}/complete")
async def complete_task(
    task_id: str,
    body: CompleteRequest,
    request: Request,
    db: DbDep,
    agent_id: AgentDep,
    settings: SettingsDep,
) -> Task:
    # The forge is read here, before the write, for a PR the worker did not report.
    search = await pr_binding.find_pr(
        db,
        request.app.state.pr_checker,
        task_id,
        agent_id,
        body.attempt,
    )
    # The facts the gate reads are the stored projection's: store a bind or a first
    # read here, outside the write, and the gate then reads them (no forge read).
    await pr_binding.completion_refresh(
        db,
        request.app.state.pr_checker,
        task_id,
        agent_id,
        body.attempt,
        search,
        body.result,
        settings.model_policy_path,
    )
    gate = await pr_binding.read_gate(
        db, request.app.state.pr_checker, task_id, agent_id, body.attempt, search
    )
    # Likewise the head of a PR the worker named without one, for the review gate.
    forge = await independent_review.completion_forge_read(
        db,
        request.app.state.pr_checker,
        task_id,
        body.result,
        search,
        settings.model_policy_path,
    )
    noop_forge = await pr_binding.noop_forge_read(
        db,
        request.app.state.pr_checker,
        task_id,
        agent_id,
        body.attempt,
        body.result,
    )
    async with db.write() as tx:
        done = await service.complete(
            tx,
            agent_id,
            task_id,
            body.attempt,
            body.result,
            model_policy_path=settings.model_policy_path,
            pr_search=search,
            pr_gate=gate,
            forge=forge,
            noop_forge=noop_forge,
        )
        if body.native_session is not None:
            await quota_resume.record_session(
                tx, agent_id, task_id, body.attempt, body.native_session
            )
    # An approval of a branch held without a PR opens it now (settings 3.14); a
    # failure is retried by the review-settle loop.
    if done.kind == independent_review.CODE_REVIEW_KIND and done.parent_id:
        await pr_open.open_reviewed(db, request.app.state.pr_checker, done.parent_id)
    return done


@router.post("/{task_id}/run-ended")
async def run_ended(
    task_id: str,
    body: RunEndedRequest,
    request: Request,
    db: DbDep,
    agent_id: AgentDep,
    settings: SettingsDep,
) -> RunEnded:
    """The worker surface reports that the run of `attempt` ended without COMPLETE.
    With the task's own PR and head confirmed by a fresh forge read, the server hands
    it to the independent reviewer; otherwise it names why not."""
    forge = await delivery_handoff.forge_read(db, request.app.state.pr_checker, task_id)
    async with db.write() as tx:
        refusal = await delivery_handoff.run_ended(
            tx,
            agent_id,
            task_id,
            body.attempt,
            forge,
            model_policy_path=settings.model_policy_path,
        )
        task = await service.get_task(tx.conn, task_id)
    return RunEnded(handed_off=refusal is None, refusal=refusal, task=task)


@router.post("/{task_id}/progress")
async def report_progress(
    task_id: str,
    body: ProgressRequest,
    request: Request,
    db: DbDep,
    agent_id: AgentDep,
) -> Task:
    """Post a progress note (at most one per 10 s). Also renews the lease. A
    `pr_opened` that names a PR the task did not open is recorded as
    `progress.pr_rejected`, not as the task's PR."""
    rejection = await pr_binding.reported_pr_rejection(
        db,
        request.app.state.pr_checker,
        task_id,
        agent_id,
        body.attempt,
        body.kind,
        body.data,
    )
    async with db.write() as tx:
        return await service.report_progress(
            tx,
            agent_id,
            task_id,
            body.attempt,
            body.message,
            body.percent,
            body.kind,
            body.data,
            pr_rejection=rejection,
        )


@router.post("/{task_id}/log")
async def post_log(
    task_id: str,
    body: LogRequest,
    db: DbDep,
    agent_id: AgentDep,
    token: TokenDep,
) -> log.LogAccepted:
    """Append output lines to the live log of the attempt you hold (agent token).
    Up to 200 lines of 2000 characters (longer ones are cut) and 64 KiB per batch,
    one batch per second per source. Secrets are redacted before storing; the
    batch is published as a `task.log` event and stored in a ring of 2000 lines
    per attempt. Fenced like progress: a stale attempt is 409 `stale_attempt`."""
    async with db.snapshot() as snap:  # refuse cheaply before the costly cleaning
        await log.admit(snap, agent_id, task_id, body.attempt, body.source)
    lines = log.prepare(
        body.lines, (token,) if token else ()
    )  # redaction stays outside the writer
    async with db.write() as tx:
        return await log.append(tx, agent_id, task_id, body.attempt, body.source, lines)


@router.put("/{task_id}/changes")
async def put_changes(
    task_id: str,
    body: changes.ChangesWrite,
    db: DbDep,
    agent_id: AgentDep,
    token: TokenDep,
) -> changes.ChangesAccepted:
    """Replace the diff snapshot of the attempt you hold (agent token), computed in
    the container against the workspace's merge base. At most 384 KiB, 500 files and
    a 256 KiB patch (longer is cut), one snapshot per 5 s. Secrets are redacted
    before storing; the summary is published as a `task.changes` event. Fenced like
    the live log: a stale attempt is 409 `stale_attempt`."""
    async with db.snapshot() as snap:  # refuse cheaply before the costly redaction
        await changes.admit(snap, agent_id, task_id, body.attempt)
    body = changes.prepare(body, (token,) if token else ())
    async with db.write() as tx:
        return await changes.store(tx, agent_id, task_id, body)


@router.post("/{task_id}/command-blocked")
async def post_command_blocked(
    task_id: str,
    body: command_blocked.CommandBlockedWrite,
    db: DbDep,
    agent_id: AgentDep,
    token: TokenDep,
) -> command_blocked.CommandBlockedAccepted:
    """Report a command the guard denied in the attempt you hold (agent token). `rule`
    is one of the guard's closed ids (422 `unknown_rule` otherwise); the reason is
    Argus's own. The command is redacted, cleaned and cut to 200 characters before it
    is stored. Records a `task.command_blocked` event once per `tool_use_id` and at
    most 20 per attempt (`status` says `recorded`, `duplicate` or `dropped`); the task
    is untouched. Fenced like progress: a stale attempt is 409 `stale_attempt`."""
    async with db.snapshot() as snap:  # refuse cheaply before the redaction
        await command_blocked.admit(snap, agent_id, task_id, body)
    async with db.write() as tx:
        return await command_blocked.store(
            tx, agent_id, task_id, body, (token,) if token else ()
        )


@router.get("/{task_id}/changes")
async def get_changes(
    task_id: str,
    db: DbDep,
    caller: CallerDep,
    attempt: Annotated[int | None, Query(ge=0, le=log.MAX_SEQ)] = None,
) -> changes.Changes:
    """The diff snapshot of an attempt (default: the current one); 404 `no_changes`
    when it has none. Workers only read tasks they have leased."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        return await changes.read(conn, task_id, attempt)


@router.post("/{task_id}/steers", status_code=status.HTTP_201_CREATED)
async def create_steer(
    task_id: str, body: steers.SteerCreate, db: DbDep, caller: ManagerDep
) -> steers.Steer:
    """Send an instruction to the attempt in flight. The assignee must report
    the `steer` feature. If the attempt ends first, the message expires, or ends
    `unknown` (it may have been delivered) when a heartbeat had carried it."""
    async with db.write() as tx:
        return await steers.create(tx, task_id, body.message, caller.actor)


@router.get("/{task_id}/steers")
async def list_steers(
    task_id: str,
    db: DbDep,
    _: ManagerDep,
    attempt: Annotated[int | None, Query(ge=0, le=log.MAX_SEQ)] = None,
) -> steers.SteerPage:
    """Steers for one attempt (the current one, when `attempt` is omitted), oldest first."""
    async with db.read() as conn:
        return await steers.list_steers(conn, task_id, attempt)


@router.delete("/{task_id}/steers/{steer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_steer(
    task_id: str, steer_id: str, db: DbDep, caller: ManagerDep
) -> None:
    """Cancel a pending steer. A delivered steer cannot be taken back."""
    async with db.write() as tx:
        await steers.cancel(tx, task_id, steer_id, caller.actor)


@router.get("/{task_id}/log")
async def get_log(
    task_id: str,
    db: DbDep,
    caller: CallerDep,
    attempt: Annotated[int | None, Query(ge=0, le=log.MAX_SEQ)] = None,
    after: Annotated[int | None, Query(ge=0, le=log.MAX_SEQ)] = None,
    limit: Annotated[int, Query(ge=1, le=log.MAX_READ)] = log.DEFAULT_TAIL,
) -> log.LogPage:
    """Log lines of an attempt (default: the current one), oldest first. With
    `after` (a `seq`), the lines after it; without, the newest `limit` lines.
    Workers only read tasks they have leased."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        return await log.read(conn, task_id, attempt, after, limit)


@router.post("/{task_id}/fail")
async def fail_task(
    task_id: str,
    body: FailRequest,
    db: DbDep,
    agent_id: AgentDep,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> Task:
    """Fail the attempt. A `provider_failure` that is a known quota notice of the
    agent's engine account is not a failure: the account is exhausted, the task
    returns to ready (or waits as `awaiting_quota`) and `failures` is unchanged."""
    async with db.write() as tx:
        return await accounts.fail_task(
            tx,
            agent_id,
            task_id,
            body.attempt,
            body.error,
            body.reason,
            secrets,
            timedelta(minutes=settings.account_cooldown_minutes),
            oom_kill=body.oom_kill,
            native_session=body.native_session,
            details=body.details,
        )


@router.post(
    "/{task_id}/attempts/{attempt}/checkpoint", status_code=status.HTTP_204_NO_CONTENT
)
async def report_checkpoint(
    task_id: str,
    attempt: int,
    body: finalization.CheckpointReport,
    db: DbDep,
    agent_id: AgentDep,
) -> None:
    """The worker's checkpoint follow-up for an attempt whose claim has ended. Only
    the agent that held the attempt may report it, and only for that attempt (409
    `not_attempt_holder`, `claim_open`, `checkpoint_closed`)."""
    async with db.write() as tx:
        await finalization.report_checkpoint(tx, agent_id, task_id, attempt, body)


@router.post("/{task_id}/attempts/{attempt}/checkpoint/attest")
async def attest_checkpoint_nothing_to_save(
    task_id: str,
    attempt: int,
    body: finalization.CheckpointAttestation,
    db: DbDep,
    caller: AdminDep,
    request: Request,
) -> finalization.CheckpointAttestationResult:
    """Admin attestation that one ended attempt left no unpublished work when its
    checkpoint step was never reported. Audited with actor and reason; refuses open
    claims (409 `claim_open`), live owners (409 `owner_live`), and attempts that
    already have a recorded checkpoint state (409 `checkpoint_already_recorded`); a
    recorded `failed` state is replaced only with `override_failed: true`, and the
    audit event carries the previous state and detail. A recorded `saved` state is
    replaced only by a resolution, which needs positive published evidence: the
    forge-observed PR is merged and its merge commit equals `published_sha` (409
    `publication_unproven`, `publication_mismatch`, `head_not_recorded`), and the
    node's `resolution` record with its `resolution_digest` names exactly the recorded
    `resolved_checkpoint` (409 `resolution_incomplete`, `resolution_record_mismatch`,
    `resolution_digest_mismatch`, `checkpoint_ref_mismatch`, `checkpoint_not_saved`);
    otherwise 409 `checkpoint_already_recorded`."""
    publication = await finalization.observe_publication(
        db, request.app.state.pr_checker, task_id, body
    )
    async with db.write() as tx:
        return await finalization.attest_nothing_to_save(
            tx, task_id, attempt, body, caller.actor, publication
        )


@router.post("/{task_id}/quota-resume")
async def take_quota_resume(
    task_id: str, body: QuotaResumeTaken, db: DbDep, agent_id: AgentDep
) -> dict[str, bool]:
    """Record what the channel did with the offered session (`resumed`, or a fresh
    `fallback` with the reason). `first` is true once per offered session: send the
    one operator message only then."""
    async with db.write() as tx:
        first = await quota_resume.take(tx, agent_id, task_id, body)
    return {"first": first}


@router.post("/{task_id}/block")
async def block_task(
    task_id: str, body: BlockRequest, db: DbDep, agent_id: AgentDep
) -> Task:
    async with db.write() as tx:
        blocked = await service.block(
            tx,
            agent_id,
            task_id,
            body.attempt,
            body.reason,
            body.error,
            workspace_refused=body.workspace_refused,
        )
        if body.native_session is not None:
            await quota_resume.record_session(
                tx, agent_id, task_id, body.attempt, body.native_session
            )
        return blocked


@router.post("/{task_id}/unblock")
async def unblock_task(
    task_id: str,
    db: DbDep,
    caller: ManagerDep,
    reset_execution_route: bool = False,
    x_argus_goal_cycle: Annotated[
        str | None, Header(min_length=1, max_length=80, include_in_schema=False)
    ] = None,
) -> Task:
    from argus_api.goals import fencing as goal_fencing

    async with db.write() as tx:
        await goal_fencing.check_and_record_release_dispatch(
            tx, caller, x_argus_goal_cycle, task_id=task_id, kind="unblock_task"
        )
        task = await service.unblock(tx, task_id, caller.actor)
        if reset_execution_route:
            await execution_routes.reset(tx, task_id, caller.actor)
            if await independent_review.reroute_review(tx, task_id, caller.actor):
                return await service.get_task(tx.conn, task_id)
        return task


@router.post("/{task_id}/retry")
async def retry_task(
    task_id: str,
    db: DbDep,
    settings: SettingsDep,
    caller: ManagerDep,
    body: RetryOverrides | None = None,
    reset_execution_route: bool = False,
    x_argus_goal_cycle: Annotated[
        str | None, Header(min_length=1, max_length=80, include_in_schema=False)
    ] = None,
) -> Task:
    """Return a `failed` task to `ready` with a fresh window of attempts (409
    `task_not_failed` otherwise). The optional body overrides harness_model,
    executor_model, account_providers, difficulty, deliverable, priority and
    budget_usd in the same transaction, with the edit rules; any other key is 422
    `immutable_field`, an invalid value 422, and a refused retry writes nothing."""
    from argus_api.goals import fencing as goal_fencing

    async with db.write() as tx:
        await goal_fencing.check_and_record_release_dispatch(
            tx, caller, x_argus_goal_cycle, task_id=task_id, kind="retry_task"
        )
        task = await service.retry(
            tx, task_id, caller.actor, body, dsh_enabled=settings.dsh_enabled
        )
        if reset_execution_route:
            await execution_routes.reset(tx, task_id, caller.actor)
        overridden = body.model_fields_set if body else set()
        if (reset_execution_route or overridden & independent_review.ROUTE_FIELDS) and (
            await independent_review.reroute_review(tx, task_id, caller.actor)
        ):
            return await service.get_task(tx.conn, task_id)
        return task


@router.post("/{task_id}/release")
async def release_task(
    task_id: str, body: ReleaseRequest, db: DbDep, caller: ManagerDep
) -> Task:
    """Take a claimed task back from its holder and requeue it without counting a
    failed attempt (orchestrator or admin). 409 `task_not_claimed` in any other
    state, 409 `stale_attempt` when `attempt` is not the current one. The holder's
    next write for that attempt gets 409 and its heartbeat rejects the pair."""
    async with db.write() as tx:
        return await service.release(
            tx, task_id, caller.actor, body.reason, attempt=body.attempt
        )


@router.patch("/{task_id}")
async def edit_task(
    task_id: str,
    body: TaskEdit,
    db: DbDep,
    settings: SettingsDep,
    caller: ManagerDep,
) -> Task:
    """Edit a task's title, spec, acceptance, priority, required capabilities,
    knowledge pins or dependencies (orchestrator or admin). `changes` is a partial
    patch: omitted fields stay, `null` clears. Which fields a state accepts is
    `editable_fields` on the task. Stale `expected_version` is 409 `stale_version`,
    a field the state does not allow 409 `task_not_editable`, an immutable or unknown
    field 422 `immutable_field`; a refused edit writes nothing."""
    async with db.write() as tx:
        return await service.edit_task(
            tx,
            task_id,
            body.changes,
            body.expected_version,
            caller.actor,
            dsh_enabled=settings.dsh_enabled,
        )


@router.get("/{task_id}/continuation")
async def get_continuation(
    task_id: str, db: DbDep, caller: CallerDep
) -> EffectiveContinuation:
    """The continuation contract: phase, known artifacts with provenance, preserved
    WIP, last interruption, checklist with evidence, effective decisions and what
    Argus does not know (`gaps`). Derived from stored facts; unknown is not absent."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        return await service.continuation_of(conn, task_id)


@router.get("/{task_id}/resumability")
async def get_resumability(
    task_id: str,
    db: DbDep,
    caller: CallerDep,
    store: StoreDep,
    expected_attempt: Annotated[int | None, Query(ge=0)] = None,
    expected_version: Annotated[str | None, Query(min_length=1)] = None,
) -> ResumabilityReport:
    """Read-only resumability preflight: attempt/lease state, WIP class, and whether
    shared attachments are currently available (size and SHA-256 re-read). Recorded
    metadata and historical receipts do not prove current availability. Grants
    nothing; never mutates. Optional `expected_attempt` / `expected_version` make a
    mismatch `stale` instead of describing a newer state."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        task = await service.get_task(conn, task_id)
        return await resumability.assess(
            conn,
            task,
            now=utcnow(),
            expected_attempt=expected_attempt,
            expected_version=expected_version,
            store=store,
            manager=is_global_reader(caller),
            read_bound=DEFAULT_READ_BOUND,
        )


@router.patch("/{task_id}/continuation")
async def update_continuation(
    task_id: str, body: ContinuationUpdate, db: DbDep, caller: ManagerDep
) -> Task:
    """Settle continuation facts (orchestrator or admin): phase, artifacts, WIP,
    checklist items and evidence, environment status, retire decisions. Written with
    orchestrator provenance; stale `expected_revision` is 409 `stale_continuation`."""
    async with db.write() as tx:
        return await service.update_continuation(tx, task_id, body, caller.actor)


@router.post("/{task_id}/reconcile-pr")
async def reconcile_pr(
    task_id: str, body: PrBinding, request: Request, db: DbDep, caller: ManagerDep
) -> Task:
    """Bind a pull request the worker opened but never reported (orchestrator or
    admin). The forge must show that PR in the project's repository at exactly
    `head_sha`; it is then recorded as the task's PR artifact and audited. The task's
    state is unchanged and no gate is waived. Replaying the same binding changes
    nothing; another head for a bound PR is 409 `pr_already_bound`."""
    return await pr_binding.bind(
        db, request.app.state.pr_checker, task_id, body, caller.actor
    )


@router.post("/{task_id}/reconcile-delivery-handoff")
async def reconcile_delivery_handoff(
    task_id: str, request: Request, db: DbDep, caller: ManagerDep
) -> dict[str, Any]:
    """Refresh the delivery projection, read the forge, and execute pending server
    dispatches (review handoff or authorized merge requeue). Idempotent."""
    from argus_api.tasks import delivery_dispatch

    outcomes = await delivery_dispatch.reconcile_task(
        db, request.app.state.pr_checker, task_id
    )
    return {"outcomes": outcomes}


@router.post("/{task_id}/reconcile-delivery")
async def reconcile_delivery(
    task_id: str,
    body: DeliveryReconciliation,
    request: Request,
    db: DbDep,
    caller: ManagerDep,
) -> Task:
    """Take a task that failed `deliverable_missing` to review once its bound PR
    merged (orchestrator or admin). `attempt` and `failure_event_id` name the failure;
    the forge must show the PR merged at exactly `head_sha`. The task moves to
    `in_review` with the normal review decision, which still decides; attempts,
    failures and checklist are unchanged. Replays change nothing."""
    return await pr_binding.reconcile_delivery(
        db, request.app.state.pr_checker, task_id, body, caller.actor
    )


@router.post("/{task_id}/observations")
async def observe_task(
    task_id: str, body: ObservationRequest, db: DbDep, agent_id: AgentDep
) -> Task:
    """The holder's runtime reports live observations (artifact state, environment
    readiness, preserved WIP) made outside any transaction. Idempotent; fenced by
    the attempt like every worker write."""
    async with db.write() as tx:
        return await service.observe(tx, agent_id, task_id, body)


@router.get("/{task_id}/recovery")
async def get_task_recovery(
    task_id: str, db: DbDep, caller: ManagerDep, settings: SettingsDep
) -> recovery.TaskRecovery:
    """Per attempt: agent, instance, workspace cleanup ledger rows and the archive
    manifest summary with a `verified` re-hash, plus the task's non-policy artifacts.
    Metadata only; never file bytes."""
    async with db.read() as conn:
        return await recovery.get_recovery(
            conn, task_id, settings.workspace_cleanup_archive_root
        )


@router.get("/{task_id}/workspace-preservations")
async def list_workspace_preservations(
    task_id: str, db: DbDep, caller: ManagerDep
) -> list[workspace_recovery.WorkspacePreservationSummary]:
    """Verified task workspace preservations on this node's recovery store (metadata)."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        root = await workspace_recovery.recovery_root_for_task(conn, task_id)
        return await workspace_recovery.list_for_task(conn, task_id, root)


@router.post("/{task_id}/workspace-preservations")
async def preserve_task_workspace_route(
    task_id: str,
    body: workspace_recovery.WorkspacePreserveRequest,
    db: DbDep,
    caller: AdminDep,
    settings: SettingsDep,
) -> workspace_recovery.WorkspacePreserveResult:
    """Admin: preserve one attempt's task workspace from its instance directory."""
    return await workspace_recovery.preserve(
        db, task_id, body, caller.actor, max_bytes=DEFAULT_MAX_BYTES
    )


@router.get("/{task_id}/attempts")
async def list_attempts(
    task_id: str, db: DbDep, caller: CallerDep
) -> list[TaskAttempt]:
    """The definition each attempt was handed at claim, oldest first."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        return await service.attempt_definitions(conn, task_id)


@router.get("/{task_id}/attempts/summary")
async def list_attempt_summaries(
    task_id: str, db: DbDep, caller: CallerDep
) -> list[TaskAttemptSummary]:
    """The attempt numbers and their unknown-steer counts, oldest first. The
    dashboard strip needs no definitions, so this read stays small."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        return await service.attempt_summaries(conn, task_id)


@router.get("/{task_id}/prior-workspaces")
async def list_prior_workspaces(
    task_id: str, attempt: int, db: DbDep, caller: CallerDep
) -> list[PriorWorkspace]:
    """The claim's `prior_workspaces`, read again for `attempt`: a claimed worker whose
    fence saw an earlier attempt's checkpoint step still unreported re-reads it here
    (task workspace spec 3.7)."""
    async with db.read() as conn:
        await require_task_readable(conn, caller, task_id)
        return await finalization.prior_workspaces(conn, task_id, attempt, utcnow())


@router.get("/{task_id}/route")
async def get_route(task_id: str, db: DbDep, _: ManagerDep) -> route.TaskRoute:
    """Read-only route diagnostic (task models 3.5): state, pins and
    `account_providers`, what the engine role resolves to now, the current attempt's
    evidence (provider, account id, error code, redacted error), per-provider
    accounts with registry status, and the attempt worker's readiness. Gateway
    access and the executor binary are `unknown` unless an attempt reported their
    failure: account availability never proves an agent may use it. No secrets."""
    async with db.snapshot() as snap:
        return await route.diagnose_route(snap.conn, snap.now, task_id)


@router.put("/{task_id}/dependencies")
async def set_dependencies(
    task_id: str, body: DependenciesRequest, db: DbDep, caller: ManagerDep
) -> Task:
    """Replace the dependencies of a task that is still waiting (pending,
    awaiting_approval or ready). A ready task with an unfinished new dependency
    goes back to pending; a pending one whose dependencies all succeeded becomes
    ready. Refuses cycles (422 dependency_cycle) and stale versions (409)."""
    async with db.write() as tx:
        return await service.set_dependencies(
            tx, task_id, body.depends_on, body.expected_version, caller.actor
        )


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, db: DbDep, caller: ManagerDep) -> Task:
    async with db.write() as tx:
        return await service.cancel(tx, task_id, caller.actor)


@router.post("/{task_id}/force-accept")
async def force_accept_task(
    task_id: str,
    body: ForceAcceptRequest,
    request: Request,
    db: DbDep,
    caller: ManagerDep,
    x_argus_goal_cycle: Annotated[
        str | None, Header(min_length=1, max_length=80, include_in_schema=False)
    ] = None,
) -> Task:
    """Owner action: end a non-terminal task as `succeeded` with the disposition
    `force_accepted` and the required reason, skipping review and deliverable
    gates. Releases an active claim without a failure, cancels open decisions and
    review children, and never writes to the forge. A terminal task answers 409
    `task_not_open` and changes nothing."""
    from argus_api.goals import fencing as goal_fencing
    from argus_api.orchestrator import require_not_internal_orchestrator

    goal_fencing.refuse_restricted(x_argus_goal_cycle, action="force_accept_task")

    forge = None
    async with db.read() as conn:
        await require_not_internal_orchestrator(
            conn, caller, action="force_accept_task"
        )
        task = await service.get_task(conn, task_id)
        if task.state not in TERMINAL:
            try:  # the PR as the forge shows it now, for the audit event only
                forge = deliverable.ForgeRead(
                    await delivery.delivery_of(conn, request.app.state.pr_checker, task)
                )
            except Exception:
                forge = None
    async with db.write() as tx:
        return await service.force_accept(
            tx,
            task_id,
            caller.actor,
            body.reason,
            expected_version=body.expected_version,
            forge=forge,
        )


@router.post("/archive")
async def archive_tasks(
    body: BulkArchiveRequest, db: DbDep, caller: ManagerDep
) -> BulkArchiveResult:
    """Archive terminal tasks by state, project and age, answering how many.
    `dry_run` counts without writing, for a confirmation. Non-terminal states
    are refused (422 `state_not_archivable`) before anything changes."""
    async with db.write() as tx:
        count = await service.archive_matching(
            tx,
            caller.actor,
            states=body.states,
            project=body.project,
            older_than_days=body.older_than_days,
            dry_run=body.dry_run,
        )
    return BulkArchiveResult(count=count, dry_run=body.dry_run)


@router.post("/{task_id}/archive")
async def archive_task(task_id: str, db: DbDep, caller: ManagerDep) -> Task:
    """Archive a `succeeded`, `failed` or `cancelled` task; repeating it changes
    nothing. Any other state answers 409 `task_not_terminal` and changes nothing."""
    async with db.write() as tx:
        return await service.archive(tx, task_id, caller.actor)


@router.post("/{task_id}/unarchive")
async def unarchive_task(task_id: str, db: DbDep, caller: AdminDep) -> Task:
    """Return an archived task to listings and totals (admin). Idempotent."""
    async with db.write() as tx:
        return await service.unarchive(tx, task_id, caller.actor)
