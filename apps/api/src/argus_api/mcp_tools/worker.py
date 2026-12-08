"""Worker-only MCP tools: claims, heartbeats, reporting, leases and leave."""

from datetime import datetime
from typing import Any, Literal

from argus_core.continuation import ChecklistReport, ObservationRequest
from mcp.server.mcpserver import Context
from pydantic import BaseModel

from argus_api.mcp_tools._core import WORKERS, ArtifactRole, _call, tool


class Lease(BaseModel):
    task_id: str
    attempt: int
    activity_at: datetime | None = None


class Runtime(BaseModel):
    worker_version: str | None = None
    engine: str | None = None
    executor: str | None = None
    features: list[str] = []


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
    """Report which models ran for your attempt across `harness` (agent runtime) and
    `delegate` (CLI implementer) layers. Each execution needs a unique `key`, `layer`,
    `state` (selected|running|succeeded|failed|cancelled), optional model/account/timing
    fields (omit `started_at` if never started) and `evidence`
    (reported_by_runtime|cli_output|provider_response; never claim `observed_model`
    from config). Each selection records `key`, `layer`, `kind`, `reason_code`,
    `explanation` and from/to fields. Re-sending a key completes it without
    overwriting. Never include credentials or prompts."""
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
    """Ask for a scope, cost or permission decision you cannot make yourself. Your
    claim stays paused until answered; the answer arrives as a steer and is recorded
    in clarifications. Never ask whether to run a gate, accept a partial result or
    verify merged work. For a missing tool, credential or service, set
    `category="assistance"` and name `resource` (routed to the orchestrator)."""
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


@tool(WORKERS)
async def leave(ctx: Context) -> dict:
    """End your identity cleanly (when drained or shutting down). Any task you still
    hold is released for someone else."""
    return await _call(ctx, "POST", "/agents/me/leave")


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
