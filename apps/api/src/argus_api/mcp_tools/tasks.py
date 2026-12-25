"""Task MCP tools: reads, create/edit, drafts, artifacts, steering and recovery."""

from typing import Any, Literal

from argus_core.continuation import ContinuationUpdate
from argus_core.task_drafts import PublishItem, TaskDraftBody
from argus_core.task_edit import TaskChanges
from argus_core.tasks import Deliverable, ExecutorModel, HarnessModel
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from argus_api.mcp_tools._core import (
    ADMINS,
    ANYONE,
    MANAGERS,
    ArtifactRole,
    QueueState,
    TaskStateArg,
    TaskViewArg,
    _attachment_bytes,
    _call,
    tool,
)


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
    pool has no recovery directory or the task has no worker pool."""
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
    ctx: Context,
    project: str,
    include_done: bool = False,
    goal_id: str | None = None,
) -> dict:
    """A project's task graph in one snapshot: `nodes` (id, title, state, kind,
    priority, block_reason, failed_dependencies, in_goal) and `edges` ({from, to}:
    `to` waits for `from`), at most 500 nodes newest first with their dependencies;
    `truncated` says some were left out. Pass `goal_id` to anchor on one goal's
    linked tasks and their transitive dependencies (ignoring the 7-day done cutoff)."""
    return await _call(
        ctx,
        "GET",
        f"/projects/{project}/task-graph",
        params={"include_done": include_done or None, "goal_id": goal_id},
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


@tool(MANAGERS)
async def get_task_models(ctx: Context, task_id: str) -> dict:
    """Which models ran for a task, per layer (harness vs delegate): every execution
    across attempts with requested/configured/observed model and evidence, plus the
    selection and fallback timeline. An unreported model is null / not_reported."""
    return await _call(ctx, "GET", f"/tasks/{task_id}/models")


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
    """Bind a PR a worker opened without reporting. `repository` is the project's
    `https://host/owner/repo`; `head_sha` is the exact 40-char lowercase head SHA.
    Verified against the forge; records evidence only without changing task state
    (follow with `reconcile_task_delivery` if merged, else `retry_task`). Pass
    `expected_head_sha` to advance an already-bound PR; pass `follow_up_of` (an
    earlier task id) when this task updates an earlier task's PR. Replays are no-ops."""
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
    """Move a task that failed `deliverable_missing` to `in_review` once its PR merged.
    Bind the PR with `reconcile_task_pr` first, and pass the failed `attempt` and
    `failure_event_id`. Verified against the forge; opens/keeps the review decision
    without accepting or changing the checklist. Replays are no-ops."""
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
    goal_id: str | None = None,
    goal_spec_update_version: int | None = None,
    goal_criterion_ids: list[str] | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Create a task. Workers only create subtasks of a task they hold (parent_id;
    project inherited). Orchestrators name a real project (not global). Configured
    repos mount read-only; add repository:write only to push or open PRs (required
    for branch and pr_* deliverables). Omitted deliverable, priority, difficulty,
    required_capabilities and budget_usd inherit defaults; omit difficulty to infer
    (complexity is deprecated; difficulty_source=inferred suggests). Omit provider
    and model pins to follow policy (pinning disables fallback; local/custom
    harness_account takes no harness_model). Pass idempotency_key for safe retries."""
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
    if goal_spec_update_version is not None:
        body["goal_spec_update_version"] = goal_spec_update_version
    if goal_id is not None:
        body["goal_id"] = goal_id
    if goal_criterion_ids is not None:
        body["goal_criterion_ids"] = goal_criterion_ids
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
    return await _call(ctx, "POST", "/tasks", json=body, headers=headers)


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
    """Attach evidence to any task without a lease: pass exactly one of `content`
    (small text) or `content_base64` (binary). Returns metadata (`id`, `sha256`,
    `size`, `source="attachment"`). Manager-only unless `share_with_workers=true`
    (then leased workers can read it as a task input). Optional `expected_sha256`
    verifies decoded bytes before storing. For large files, use
    `scripts/attach_artifact.py` instead."""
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
    """List tasks, newest first, paged (`limit <= 100`). `view="summary"` (default)
    returns state and related ids without spec/result; `view="compact"` is cheapest
    for large scans (id, title, state, attempt, progress, timestamps only);
    `view="detail"` includes truncated spec/result. `assignee` filters to tasks held
    by an agent id; `q` runs case-insensitive literal substring search over title
    and spec (up to 8 terms) and returns `matches` snippets."""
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
    """Partially patch a task's definition: omitted fields are kept, `null` clears
    nullable fields (pins revert to policy; `difficulty` and `deliverable` are not
    clearable). Pass the task's current `version` as `expected_version`. The task's
    `editable_fields` reports what its state permits (e.g. blocked tasks allow
    priority, budget and route pins without releasing or retrying; raising a spent
    budget continues a `budget_exhausted` task). Atomic: returns the updated task
    with its new `version`."""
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
