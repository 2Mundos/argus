"""Fleet, pool, instance, account and workspace-cleanup MCP tools."""

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field

from argus_api.mcp_tools._core import ADMINS, MANAGERS, _call, tool


@tool(MANAGERS)
async def get_agent_models(ctx: Context, agent_id: str) -> dict:
    """A worker's latest model per layer and its recent runs, with evidence."""
    return await _call(ctx, "GET", f"/agents/{agent_id}/models")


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
    it again. `env` merges (null removes a key). Name, target, runtime are fixed;
    `nanoclaw` options belong to the nanoclaw runtime. A `worker` pool stays at
    desired_replicas 0 (409 worker_launch_host_only)."""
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
    zero and wait for termination first. Removes terminated instance rows. For a
    `worker` pool, `argus worker remove` on the host stops the process."""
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
