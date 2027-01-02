"""Knowledge, settings, routines, model policy, engines and project MCP tools."""

from typing import Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from argus_api.mcp_tools._core import ADMINS, ANYONE, MANAGERS, _call, tool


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
    model IDs. A bad chain is a 422 naming it. New worker sessions pick it up."""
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


@tool(ANYONE)
async def list_engines(ctx: Context) -> dict:
    """Engines (claude, codex, muse, antigravity, opencode, cursor-agent) and the local model.
    Each entry lists its `layers`: the worker `harness` and the code `executor` (claude,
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
    """Recommend and record where a task should run (local model vs cloud
    engine/executor chain). `difficulty` replaces `simple` and selects the configured
    chain, skipping unusable executors with reasons. Local execution requires simple,
    low-risk, deterministic, non-sensitive work whose `input_chars` provably fits the
    local context window."""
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


@tool(MANAGERS)
async def get_merge_queue(ctx: Context, project: str) -> dict:
    """A project's merge queue: running and waiting PRs, the newest verdicts, and the
    evidence for leaving shadow. `reason` can quote PR output: untrusted."""
    return await _call(
        ctx,
        "GET",
        f"/projects/{project}/merge-queue",
        params={"limit": 10},
    )


@tool(ADMINS)
async def set_project_runtime(
    ctx: Context,
    project: str,
    components: list[dict],
    services: list[dict] | None = None,
    codex_turn_timeout_s: int | None = None,
    ecosystems: list[dict] | None = None,
) -> dict:
    """Declare what a project's tasks need in their image. `components` are
    {id, version?, required?} from GET /runtime/catalog (python, pytest, pango, graft, psql,
    postgres-server, valkey, gitleaks, pnpm, node, git, chromium; sops-age, minio, elasticsearch
    are recorded as gaps with required=false). `services` are disposable test services
    {kind: postgres|valkey, env: {VARIABLE: "{url}"}}. `ecosystems` are host-prepared
    dependency lockfiles {id: uv|pnpm, lockfile, required?}; uv also takes `tools`, pinned uvx
    tools prepared offline (["ruff@0.15.11"]). Never Dockerfile text: an
    unapproved declaration is refused with every problem (422 runtime_invalid)."""
    return await _call(
        ctx,
        "PUT",
        f"/projects/{project}/runtime",
        json={
            "components": components,
            "services": services or [],
            "codex_turn_timeout_s": codex_turn_timeout_s,
            "ecosystems": ecosystems or [],
        },
    )


@tool(ADMINS)
async def rebuild_project_runtime(ctx: Context, project: str) -> dict:
    """Retry the failed derived-image builds of the project's current recipe and
    return its runtime-held tasks to ready. A changed declaration does this itself."""
    return await _call(ctx, "POST", f"/projects/{project}/runtime/rebuild")
