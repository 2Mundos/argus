import logging
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite
from argus_core import (
    claude_auth,
    codex_auth,
    copilot_auth,
    cursor_auth,
    custom_accounts,
    google_auth,
    muse_auth,
)
from argus_core.accounts import (
    LOCAL_PROVIDER,
    REPOSITORY_PROVIDERS,
    Account,
    AccountCreate,
    AccountLease,
    AccountUpdate,
    AdminKeyUpdate,
    AuthRejectedReport,
    AwaitingQuotaRequest,
    AwaitingQuotaResult,
    CredentialUpdate,
    ExhaustedReport,
    FallbackResult,
    LeaseRequest,
    LeaseRole,
    LocalAccountUpdate,
    LocalDetection,
    LocalTestRequest,
    LocalTestResult,
    ProvisionalUsageReport,
    QuotaRefresh,
    UsageReport,
    UsageSeries,
    local_credential_problem,
)
from argus_core.cost import CostReport, CostWindow
from fastapi import APIRouter, Query, Request, status
from pydantic import BaseModel, Field

from argus_api.accounts import (
    cost,
    custom,
    google_refresh,
    local_detect,
    local_health,
    pricing,
    service,
    usage,
)
from argus_api.db import utcnow
from argus_api.deps import (
    AdminDep,
    AgentDep,
    CallerDep,
    DbDep,
    ManagerDep,
    SecretsDep,
    SettingsDep,
)
from argus_api.errors import (
    ConflictError,
    DomainError,
    ForbiddenError,
    ValidationFailedError,
)
from argus_api.events import record
from argus_api.orchestrator import SYSTEM_MARKER, agent_system_pool
from argus_api.secrets import SecretStoreError, ref_name
from argus_api.settings import service as settings_service
from argus_api.tasks import service as tasks

log = logging.getLogger(__name__)

router = APIRouter(prefix="/accounts", tags=["accounts"])


def check_credential(provider: str, credential: dict | None) -> tuple[str, str] | None:
    """Validate a provider's login document; returns the (kind, mode) it implies,
    or None for providers whose documents are not checked. Errors name fields,
    never values."""
    if credential is None:
        return None
    try:
        if provider == claude_auth.PROVIDER:
            found = claude_auth.validate(credential)
        elif provider == codex_auth.PROVIDER:
            found = codex_auth.validate(credential)
        elif provider == cursor_auth.PROVIDER:
            found = cursor_auth.validate(credential)
        elif provider == copilot_auth.PROVIDER:
            found = copilot_auth.validate(credential)
        elif provider == google_auth.PROVIDER:
            found = google_auth.validate(credential)
        elif provider == muse_auth.PROVIDER:
            found = muse_auth.validate(credential)
        elif provider == custom_accounts.PROVIDER:
            custom_accounts.validate_credential(credential)
            return "api_key", "api_key"
        elif provider == LOCAL_PROVIDER:
            # The same rule on every path: no unchecked URL (local harness spec).
            if problem := local_credential_problem(credential):
                raise ValidationFailedError(f"invalid local credential: {problem}")
            return "api_key", "endpoint"
        else:
            if not credential:
                raise ValidationFailedError(
                    f"invalid {provider} credential: must be a non-empty JSON object"
                )
            return None
    except (
        claude_auth.ClaudeAuthError,
        codex_auth.CodexAuthError,
        copilot_auth.CopilotAuthError,
        cursor_auth.CursorAuthError,
        custom_accounts.CustomAccountError,
        google_auth.GoogleAuthError,
        muse_auth.MuseAuthError,
    ) as exc:
        raise ValidationFailedError(f"invalid {provider} credential: {exc}") from None
    return found.kind, found.mode


def _health(request: Request) -> local_health.LocalHealth:
    return request.app.state.local_health


async def _presented(
    request: Request, conn: aiosqlite.Connection, listed: list[Account]
) -> list[Account]:
    """Accounts as read: credential state, and a local account's `local` view
    (from memory: no network call on a read)."""
    secrets = request.app.state.secrets
    out = service.with_credential(listed, secrets, utcnow())
    if not any(a.provider == LOCAL_PROVIDER for a in out):
        return out
    views = await local_health.views(
        conn,
        secrets,
        _health(request),
        request.app.state.settings.model_policy_path,
    )
    return [a.model_copy(update={"local": views.get(a.id)}) for a in out]


@router.get("")
async def list_accounts(request: Request, db: DbDep, _: ManagerDep) -> list[Account]:
    async with db.read() as conn:
        listed = await service.list_accounts(conn, utcnow())
        return await _presented(request, conn, listed)


@router.get("/usage")
async def account_usage(
    db: DbDep,
    _: ManagerDep,
    start: Annotated[datetime, Query(alias="from")],
    end: Annotated[datetime | None, Query(alias="to")] = None,
    bucket: Literal["hour", "day"] = "day",
    tz: str = "UTC",
    account_id: str | None = None,
) -> UsageSeries:
    """Reported tokens per account over [from, to), bucketed in the viewer's
    timezone (account usage 3.5). Buckets with no rows are measured zeros."""
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationFailedError(f"unknown timezone: {tz}") from None
    end = end or utcnow()
    if start.tzinfo is None or end.tzinfo is None:
        raise ValidationFailedError("from and to need a UTC offset")
    if start >= end:
        raise ValidationFailedError("from must be before to")
    async with db.read() as conn:
        if account_id is None:
            ids = [a.id for a in await service.list_accounts(conn, utcnow())]
        else:
            ids = [(await service.get_account(conn, account_id, utcnow())).id]
        accounts = await usage.series(conn, start, end, bucket, zone, ids)
    return UsageSeries(start=start, end=end, bucket=bucket, tz=tz, accounts=accounts)


@router.get("/cost")
async def account_cost(
    db: DbDep,
    _: ManagerDep,
    settings: SettingsDep,
    window: CostWindow = "24h",
    tz: str = "UTC",
) -> CostReport:
    """Tokens and estimated cost per account, project and day over the window
    ending now (cost view 3.3). Read only."""
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationFailedError(f"unknown timezone: {tz}") from None
    table = pricing.load(settings.pricing_file)
    async with db.read() as conn:
        return await cost.report(conn, utcnow(), window, tz, zone, table)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_account(
    body: AccountCreate,
    request: Request,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
) -> Account:
    """Register an account. A `credential` is written to the SOPS file first
    (as `account-<id>`); the registry row only ever holds the reference."""
    account_id = str(uuid4())
    if body.provider in REPOSITORY_PROVIDERS:
        raise ValidationFailedError(
            f"{body.provider} tokens are project integrations now: add one in Setup →"
            " Integrations (kind forge)",
            code="forge_provider_moved",
        )
    if body.provider == copilot_auth.PROVIDER and body.credential is None:
        raise ValidationFailedError(
            "invalid copilot credential: the token must be validated at registration"
        )
    if body.provider == google_auth.PROVIDER and body.credential is None:
        raise ValidationFailedError(
            "invalid google credential: the credential must be validated at registration"
        )
    if body.provider == muse_auth.PROVIDER and body.credential is None:
        raise ValidationFailedError(
            "invalid muse credential: the credential must be validated at registration"
        )
    if body.provider == custom_accounts.PROVIDER and body.credential is None:
        raise ValidationFailedError(
            "invalid custom credential: give the api_key as credential"
        )
    if checked := check_credential(body.provider, body.credential):
        body = body.model_copy(update={"kind": checked[0]})
    secret_ref = body.secret_ref
    if body.credential is not None:
        name = f"account-{account_id}"
        await secrets.put(name, body.credential)
        secret_ref = f"sops:{name}"
    assert secret_ref is not None
    async with db.write() as tx:
        account = await service.create_account(
            tx, account_id, body, secret_ref, caller.actor, secrets
        )
    request.app.state.quota.request(account_id)  # the first reading, in the background
    return account


class CodexLoginStart(BaseModel):
    name: str | None = Field(default=None, max_length=100)


class CodexLogin(BaseModel):
    """A dedicated Codex login in progress. The code and link are shown only
    while `pending`, only to the token that started it."""

    login_id: str
    state: str
    verification_url: str | None
    user_code: str | None
    expires_in_s: int
    account_id: str | None
    error: str | None


@router.post("/codex-login", status_code=status.HTTP_201_CREATED)
async def start_codex_login(
    body: CodexLoginStart, request: Request, caller: AdminDep
) -> CodexLogin:
    """Start the official client's device-code login for a new `openai` account
    (codex accounts spec 3). On success the account appears in the registry."""
    manager = request.app.state.codex_login
    return CodexLogin(**await manager.start(caller.token_id, caller.actor, body.name))


@router.get("/codex-login/{login_id}")
async def get_codex_login(
    login_id: str, request: Request, caller: AdminDep
) -> CodexLogin:
    return CodexLogin(**request.app.state.codex_login.get(login_id, caller.token_id))


@router.delete("/codex-login/{login_id}")
async def cancel_codex_login(
    login_id: str, request: Request, caller: AdminDep
) -> CodexLogin:
    return CodexLogin(
        **await request.app.state.codex_login.cancel(login_id, caller.token_id)
    )


class ClaudeLoginStart(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    renew_account_id: str | None = Field(default=None, max_length=64)


class ClaudeLoginCode(BaseModel):
    """The code the sign-in page shows. Sensitive: never echoed or logged."""

    code: str


class ClaudeLogin(BaseModel):
    """A dedicated Claude login in progress. The link is shown only while
    `pending`, only to the token that started it."""

    login_id: str
    state: str
    phase: str | None
    attempts: int
    max_attempts: int
    refusal: str | None
    url: str | None
    expires_in_s: int
    account_id: str | None
    error: str | None


@router.post("/claude-login", status_code=status.HTTP_201_CREATED)
async def start_claude_login(
    body: ClaudeLoginStart, request: Request, caller: AdminDep
) -> ClaudeLogin:
    """Start the official client's `setup-token` login for a new `anthropic`
    account, or to renew `renew_account_id` (claude accounts spec 3)."""
    manager = request.app.state.claude_login
    return ClaudeLogin(
        **await manager.start(
            caller.token_id, caller.actor, body.name, body.renew_account_id
        )
    )


@router.get("/claude-login/{login_id}")
async def get_claude_login(
    login_id: str, request: Request, caller: AdminDep
) -> ClaudeLogin:
    return ClaudeLogin(**request.app.state.claude_login.get(login_id, caller.token_id))


@router.post("/claude-login/{login_id}/code")
async def send_claude_login_code(
    login_id: str, body: ClaudeLoginCode, request: Request, caller: AdminDep
) -> ClaudeLogin:
    """Hand the sign-in page's code to the waiting client, once."""
    return ClaudeLogin(
        **await request.app.state.claude_login.submit_code(
            login_id, caller.token_id, body.code
        )
    )


@router.delete("/claude-login/{login_id}")
async def cancel_claude_login(
    login_id: str, request: Request, caller: AdminDep
) -> ClaudeLogin:
    return ClaudeLogin(
        **await request.app.state.claude_login.cancel(login_id, caller.token_id)
    )


class GoogleLoginStart(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    renew_account_id: str | None = Field(default=None, max_length=64)


class GoogleLoginCode(BaseModel):
    """The authorization code (or callback URL) the sign-in page ends on.
    Sensitive: never echoed or logged."""

    code: str


class GoogleLogin(BaseModel):
    """A dedicated Google login in progress. The link is shown only while
    `pending`, only to the token that started it."""

    login_id: str
    state: str
    phase: str | None
    url: str | None
    expires_in_s: int
    account_id: str | None
    error: str | None


@router.post("/google-login", status_code=status.HTTP_201_CREATED)
async def start_google_login(
    body: GoogleLoginStart, request: Request, caller: AdminDep
) -> GoogleLogin:
    """Start the official client's `agy login` for a new `google` account, or
    to renew `renew_account_id` (google accounts spec 3)."""
    manager = request.app.state.google_login
    return GoogleLogin(
        **await manager.start(
            caller.token_id, caller.actor, body.name, body.renew_account_id
        )
    )


@router.get("/google-login/{login_id}")
async def get_google_login(
    login_id: str, request: Request, caller: AdminDep
) -> GoogleLogin:
    return GoogleLogin(**request.app.state.google_login.get(login_id, caller.token_id))


@router.post("/google-login/{login_id}/code")
async def send_google_login_code(
    login_id: str, body: GoogleLoginCode, request: Request, caller: AdminDep
) -> GoogleLogin:
    """Hand the sign-in page's code to the waiting client, once."""
    return GoogleLogin(
        **await request.app.state.google_login.submit_code(
            login_id, caller.token_id, body.code
        )
    )


@router.delete("/google-login/{login_id}")
async def cancel_google_login(
    login_id: str, request: Request, caller: AdminDep
) -> GoogleLogin:
    return GoogleLogin(
        **await request.app.state.google_login.cancel(login_id, caller.token_id)
    )


@router.get("/{account_id}")
async def get_account(
    account_id: str, request: Request, db: DbDep, _: ManagerDep
) -> Account:
    async with db.read() as conn:
        found = await service.get_account(conn, account_id, utcnow())
        return (await _presented(request, conn, [found]))[0]


@router.put("/{account_id}/local")
async def update_local_account(
    account_id: str,
    body: LocalAccountUpdate,
    request: Request,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
) -> Account:
    """Change a local account's worker endpoint, API endpoint, model or context
    window; `null` clears an optional field (local harness spec, "Editor"). The
    answer carries a fresh discovery (no inference), so a model the server no
    longer lists shows as a stale model warning."""
    health = _health(request)
    await local_health.update(db, secrets, health, account_id, body, caller.actor)
    await local_health.refresh(db, secrets, health, account_id)
    return await get_account(account_id, request, db, caller)


@router.post("/{account_id}/local/test")
async def test_local_account(
    account_id: str,
    body: LocalTestRequest,
    request: Request,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> LocalTestResult:
    """Test a local account from the Argus API process against its own API
    endpoint: discovery always; a short completion only with `inference`, and a
    tool-call completion on the built-in orchestrator's model only with
    `tool_calling` (local harness spec, "Admin test"). Three separate statuses;
    discovery never marks the other two passed."""
    return await local_health.run_test(
        db,
        secrets,
        _health(request),
        settings.model_policy_path,
        account_id,
        body,
        caller.actor,
    )


@router.post("/{account_id}/quota/refresh")
async def refresh_quota(
    account_id: str, request: Request, db: DbDep, _: ManagerDep
) -> QuotaRefresh:
    """Read the provider's quota now (account usage 3.3), for any account that has a
    read-only source. At most once per account per 5 minutes; never refreshes the
    credential. The answer carries the outcome (with a `code` when not updated) and
    the figures now stored; an account with no source answers `skipped` and why."""
    async with db.read() as conn:
        await service.get_account(conn, account_id, utcnow())
    return await request.app.state.quota.refresh(account_id)


async def _custom_account(
    request: Request, db: DbDep, account_id: str
) -> tuple[custom_accounts.CustomConfig, str | None]:
    """The account's config and (if stored) key; 422 for any other provider."""
    async with db.read() as conn:
        account = await service.get_account(conn, account_id, utcnow())
    if account.config is None:
        raise ValidationFailedError("not a custom account")
    name = ref_name(account.secret_ref)
    stored = request.app.state.secrets.get(name) if name else None
    key = stored.get("api_key") if isinstance(stored, dict) else None
    return account.config, key if isinstance(key, str) else None


@router.post("/{account_id}/probe")
async def probe_custom_account(
    account_id: str, request: Request, db: DbDep, _: AdminDep
) -> custom.CustomProbe:
    """Readiness of a custom account: `GET {base_url}/models` with its key (custom
    accounts spec 3). Returns the model ids as suggestions; never the key, and
    only a fixed reason, never upstream text."""
    config, key = await _custom_account(request, db, account_id)
    if key is None:
        return custom.CustomProbe(status="failed", reason="credential not found")
    return await custom.probe(
        config, key, getattr(request.app.state, "custom_transport", None)
    )


@router.get("/{account_id}/models/{author}/{slug}/endpoints")
async def custom_model_endpoints(
    account_id: str,
    author: str,
    slug: str,
    request: Request,
    db: DbDep,
    _: ManagerDep,
) -> custom_accounts.ModelEndpoints:
    """The hosts serving an OpenRouter model, with quantization, context and price,
    for the routing pickers (custom accounts spec 3). Proxied; `author` and `slug`
    are validated as one path segment each."""
    config, _key = await _custom_account(request, db, account_id)
    return await custom.model_endpoints(
        config, author, slug, getattr(request.app.state, "custom_transport", None)
    )


@router.patch("/{account_id}")
async def update_account(
    account_id: str, body: AccountUpdate, db: DbDep, caller: AdminDep
) -> Account:
    async with db.write() as tx:
        return await service.update_account(tx, account_id, body, caller.actor)


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    account_id: str,
    confirm_name: str,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
) -> None:
    """Delete an account and, if nothing else references it, its Argus-generated
    credential. `confirm_name` must equal the current name; `409 account_in_use`
    while a lease is active.

    SOPS and SQLite cannot commit together. The secret is removed inside the SQL
    transaction, so a store failure rolls the rows back; if the commit then fails
    after the secret is gone, the exact prior value is written back (compensation,
    best effort: if that write also fails the error names the entry, never a value)."""
    removed: str | None = None
    prior: dict | None = None
    try:
        async with db.write() as tx:
            removed = await service.delete_account(
                tx, account_id, confirm_name, caller.actor
            )
            if removed is not None:
                prior = secrets.get(removed)
                await secrets.delete(removed)
    except BaseException:
        if removed is not None and prior is not None and secrets.get(removed) is None:
            try:
                await secrets.put(removed, prior)
            except SecretStoreError:
                raise SecretStoreError(
                    f"account delete failed and secret {removed!r} could not be"
                    " restored; recover it from the secrets file backup",
                    code="secret_restore_failed",
                ) from None
        raise
    await secrets.delete(service.admin_secret_name(account_id))  # no-op without one


@router.post("/local/detect")
async def detect_local_models(request: Request, _: AdminDep) -> LocalDetection:
    """Model servers already running on this node: `GET /v1/models` on 127.0.0.1
    and host.docker.internal at 11434 (Ollama), 1234 (LM Studio) and 8080
    (llama.cpp, Strata). No credential is sent and nothing is stored
    (builtin-orchestrator spec 3.11)."""
    return await local_detect.detect(
        getattr(request.app.state, "local_detect_transport", None),
        in_container=_health(request).container,
    )


@router.post("/lease")
async def lease_account(
    request: Request,
    body: LeaseRequest,
    db: DbDep,
    agent_id: AgentDep,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> AccountLease:
    """Lease the best usable account and deliver its credential to a claimed task.

    `runtime_providers` is required and states what the runtime can apply. The
    caller must hold the live claim identified by `task_id` and `attempt`; only the
    internal orchestrator may leave them out, for its engine (internal orchestrator
    spec 3.1). One active lease per role; `409 no_account` when none is usable. A `local` lease
    whose credential names no `context_tokens` carries the window the local model's
    probe measured, so the harness can compact in time (local harness spec, "Harness orchestrates only").
    A `local` lease names the endpoint of the runtime holding it: the API endpoint
    for a built-in agent, the worker endpoint otherwise (local harness spec, "One
    endpoint per runtime")."""
    proxy_base = settings.credential_proxy_client_addr
    proxy = body.credential_delivery == "proxy"
    if proxy and (settings.credential_proxy_bind is None or proxy_base is None):
        raise ConflictError(
            "the credential proxy is disabled (set ARGUS_CREDENTIAL_PROXY_BIND on"
            " the API to enable it)",
            code="credential_proxy_disabled",
        )
    local_served_models = await local_health.served_models_for_leases(
        db, secrets, _health(request)
    )
    if google_auth.PROVIDER in body.runtime_providers:
        await google_refresh.refresher_for(request.app.state).refresh_for_lease(
            db, secrets
        )
    async with db.write() as tx:
        prefer = None
        if body.task_id is None:
            await _require_orchestrator_engine(tx.conn, agent_id, body.role)
            prefer = service.orchestrator_preference(
                (
                    await settings_service.get_setting(
                        tx.conn,
                        settings.model_policy_path,
                        settings_service.GLOBAL,
                        service.ORCHESTRATOR_MODEL_KEY,
                    )
                ).value
            )
        runtime = await local_health.agent_runtime(tx.conn, agent_id)
        leased = await service.lease(
            tx,
            agent_id,
            body.runtime_providers,
            secrets,
            body.role,
            reuse_held=body.reuse_held,
            task_id=body.task_id,
            attempt=body.attempt,
            prefer=prefer,
            credential_kinds=body.credential_kinds,
            runtime=runtime,
            local_served_models=local_served_models,
            dsh_enabled=settings.dsh_enabled,
            proxy=proxy,
        )
        if proxy:
            assert proxy_base is not None  # refused above
            leased = await service.delivered(
                tx.conn,
                leased,
                request.app.state.credential_proxy.tokens,
                proxy_base,
            )
    return await local_health.deliver(_health(request), leased, runtime)


async def _require_orchestrator_engine(
    conn: aiosqlite.Connection, agent_id: str, role: str
) -> None:
    """Only the internal orchestrator's engine may lease or report with no task
    (internal orchestrator spec 3.1); anyone else must name its live claim."""
    if role != "engine" or await agent_system_pool(conn, agent_id) != SYSTEM_MARKER:
        raise ValidationFailedError("task_id and attempt are required")


@router.post("/release", status_code=status.HTTP_204_NO_CONTENT)
async def release_account(
    db: DbDep, agent_id: AgentDep, role: LeaseRole | None = None
) -> None:
    """End the agent's leases: one `role`, or all of them."""
    async with db.write() as tx:
        await service.release(tx, agent_id, "released", role)


@router.post("/awaiting-quota")
async def awaiting_quota(
    body: AwaitingQuotaRequest, db: DbDep, agent_id: AgentDep
) -> AwaitingQuotaResult:
    """The agent could not lease an account and so cannot claim: park the ready tasks
    it could have taken as `awaiting_quota`. `409 account_available` if one is usable."""
    async with db.write() as tx:
        ids = await service.mark_awaiting_quota(
            tx, agent_id, body.capabilities, body.runtime_providers
        )
        return AwaitingQuotaResult(
            task_ids=ids,
            refill_at=await service.earliest_reset(
                tx, "engine", body.runtime_providers
            ),
        )


class CredentialRefreshUnavailableError(DomainError):
    status = 503
    code = "credential_refresh_unavailable"


class CredentialRefreshRequest(BaseModel):
    """Ask for the current credential of an account the caller holds, mid-lease."""

    task_id: str
    attempt: int = Field(ge=1)
    role: Literal["engine", "executor"] = "executor"
    # The executor saw the provider reject the token although its expiry is not
    # near: refresh anyway (at most once per cooldown window).
    force: bool = False


@router.post("/{account_id}/credential/refresh")
async def refresh_leased_credential(
    account_id: str,
    body: CredentialRefreshRequest,
    request: Request,
    db: DbDep,
    agent_id: AgentDep,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> AccountLease:
    """Return a current credential for an account the caller still leases.

    The delivery at claim/lease time is a snapshot: a task that outlives the
    token's remaining life would otherwise keep presenting an expired one on
    later invocations. Fenced by the live claim and the live lease (released,
    revoked or superseded -> 409). Google OAuth only; a failed refresh fails
    closed with a non-secret code (`credential_refresh_rejected`: renew the
    account; `credential_refresh_unavailable`: retry after the cooldown), never
    with the stale credential."""

    async def held_now() -> tuple[aiosqlite.Row, aiosqlite.Row]:
        async with db.snapshot() as snap:
            await tasks.check_lease(snap, body.task_id, body.attempt, agent_id)
            held = await service._lease_on(snap.conn, agent_id, account_id, body.role)
            if held is None:
                raise ConflictError(
                    f"agent {agent_id} does not hold a lease on account {account_id}",
                    code="not_leased",
                )
            return held, await service._row(snap.conn, account_id)

    _, row = await held_now()
    if row["provider"] != google_auth.PROVIDER:
        raise ValidationFailedError("credential refresh supports google accounts only")
    outcome = await google_refresh.refresher_for(request.app.state).refresh_account(
        db, secrets, account_id, force=body.force
    )
    if outcome == "permanent":
        raise ConflictError(
            "google OAuth refresh token rejected; renew the account in Argus",
            code="credential_refresh_rejected",
        )
    if outcome in {"transient", "throttled"}:
        raise CredentialRefreshUnavailableError(
            "google OAuth refresh did not succeed; retry after the cooldown"
        )
    # Re-check: the lease or claim may have ended while refreshing.
    held, row = await held_now()
    name = ref_name(row["secret_ref"])
    credential = secrets.get(name) if name else None
    if credential is None:
        raise ConflictError("account credential missing", code="credential_missing")
    refreshed = AccountLease(
        lease_id=held["id"],
        account_id=account_id,
        name=row["name"],
        provider=row["provider"],
        kind=row["kind"],
        role=body.role,
        credential=credential,
    )
    if not held["proxy"]:
        return refreshed
    proxy_base = settings.credential_proxy_client_addr
    if settings.credential_proxy_bind is None or proxy_base is None:
        raise ConflictError(
            "the credential proxy is disabled", code="credential_proxy_disabled"
        )
    proxy_svc = getattr(request.app.state, "credential_proxy", None)
    if proxy_svc is not None:
        proxy_svc.resolver.evict_where(account_id=account_id)
    async with db.read() as conn:
        return await service.delivered(
            conn,
            refreshed,
            request.app.state.credential_proxy.tokens,
            proxy_base,
        )


@router.post("/{account_id}/mark-available", status_code=status.HTTP_204_NO_CONTENT)
async def mark_available(account_id: str, db: DbDep, caller: AdminDep) -> None:
    """Clear a login block (an expired provider login) by hand, make an exhausted
    account available and close its notice. A disabled account stays disabled."""
    async with db.write() as tx:
        await service.mark_available(tx, account_id, caller.actor)


@router.post("/{account_id}/exhausted")
async def report_exhausted(
    account_id: str,
    body: ExhaustedReport,
    db: DbDep,
    agent_id: AgentDep,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> FallbackResult:
    """Mark a leased account exhausted and return fallback metadata only.

    The caller must hold the live claim identified by `task_id` and `attempt`;
    `runtime_providers` controls which fallback metadata may be returned. Obtain
    any next credential through `/accounts/lease`."""
    async with db.write() as tx:
        if body.task_id is None:
            await _require_orchestrator_engine(tx.conn, agent_id, body.role)
        return await service.exhausted(
            tx,
            agent_id,
            account_id,
            body,
            secrets,
            cooldown=timedelta(minutes=settings.account_cooldown_minutes),
        )


@router.post("/{account_id}/auth-rejected", status_code=status.HTTP_204_NO_CONTENT)
async def report_auth_rejected(
    account_id: str,
    body: AuthRejectedReport,
    db: DbDep,
    agent_id: AgentDep,
) -> None:
    """Record `account.auth_rejected` for a held account without exhausting it."""
    async with db.write() as tx:
        if body.task_id is None:
            await _require_orchestrator_engine(tx.conn, agent_id, body.role)
        await service.auth_rejected(tx, agent_id, account_id, body)


@router.post("/{account_id}/usage", status_code=status.HTTP_204_NO_CONTENT)
async def report_usage(
    account_id: str, body: UsageReport, db: DbDep, agent_id: AgentDep
) -> None:
    async with db.write() as tx:
        await service.record_usage(tx, account_id, agent_id, body)


@router.post("/{account_id}/usage/provisional", status_code=status.HTTP_204_NO_CONTENT)
async def report_provisional_usage(
    account_id: str, body: ProvisionalUsageReport, db: DbDep, agent_id: AgentDep
) -> None:
    async with db.write() as tx:
        await service.record_provisional_usage(tx, account_id, agent_id, body)


@router.put("/{account_id}/admin-key", status_code=status.HTTP_204_NO_CONTENT)
async def put_admin_key(
    account_id: str,
    request: Request,
    body: AdminKeyUpdate,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
) -> None:
    """Store a Cursor team Admin API key for a Cursor API-key account. Write-only:
    no read model returns it, and it is never leased (account usage 3.3)."""
    async with db.read() as conn:
        account = await service.get_account(conn, account_id, utcnow())
    if not service.is_cursor_key_account(account.provider, account.kind):
        raise ValidationFailedError("an admin key belongs to a Cursor API-key account")
    await secrets.put(
        service.admin_secret_name(account_id),
        {"kind": "cursor_admin_key", "api_key": body.api_key},
    )
    async with db.write() as tx:
        await service.set_admin_key(tx, account_id, caller.actor)
    request.app.state.quota.request(account_id)  # the first reading


@router.delete("/{account_id}/admin-key", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin_key(
    account_id: str, db: DbDep, caller: AdminDep, secrets: SecretsDep
) -> None:
    """Forget the admin key (the way back); the login and its lease are untouched."""
    async with db.write() as tx:
        name = await service.clear_admin_key(tx, account_id, caller.actor)
    if name is not None:
        await secrets.delete(name)


@router.put("/{account_id}/credential", status_code=status.HTTP_204_NO_CONTENT)
async def update_credential(
    account_id: str,
    request: Request,
    body: CredentialUpdate,
    db: DbDep,
    caller: CallerDep,
    secrets: SecretsDep,
) -> None:
    """Replace the credential (e.g. refreshed OAuth tokens). Allowed for the agent
    holding a lease on the account, or an admin. If it cannot be persisted, the
    account is disabled rather than left with a token that would be lost.

    An agent must also hold the live task claim named by `task_id` and `attempt`,
    checked before the store write (no transaction spans the store's I/O)."""
    if caller.agent_id is None and caller.scope != "admin":
        raise ForbiddenError("requires the leasing agent or an admin")
    async with db.read() as conn:
        name = await service.secret_name_for_update(conn, account_id, caller.agent_id)
        account = await service.get_account(conn, account_id, utcnow())
    if account.provider in REPOSITORY_PROVIDERS:
        raise ValidationFailedError(
            f"{account.provider} tokens are project integrations now; this moved"
            " account can only be deleted",
            code="forge_provider_moved",
        )
    if caller.agent_id is not None and account.provider == copilot_auth.PROVIDER:
        raise ForbiddenError("a copilot credential is replaced by an admin only")
    if caller.agent_id is not None and account.provider == google_auth.PROVIDER:
        raise ForbiddenError("a google credential is replaced by an admin only")
    if caller.agent_id is not None:
        if body.task_id is None or body.attempt is None:
            raise ValidationFailedError("task_id and attempt are required")
        async with db.write() as tx:
            await tasks.check_lease(tx, body.task_id, body.attempt, caller.agent_id)
    checked = check_credential(account.provider, body.credential)
    if caller.agent_id is not None:
        prior = secrets.get(name)
        if prior is None or _credential_shape(prior) != _credential_shape(
            body.credential
        ):
            raise ValidationFailedError(
                "an agent may rotate only the same credential document shape"
            )
        if checked is not None and checked[0] != account.kind:
            raise ValidationFailedError(
                "credential kind cannot change during agent rotation"
            )
    try:
        await secrets.put(name, body.credential)
    except SecretStoreError as exc:
        async with db.write() as tx:
            await service.disable_for_write_failure(tx, account_id, exc.message)
        raise
    proxy_svc = getattr(request.app.state, "credential_proxy", None)
    if proxy_svc is not None:
        proxy_svc.resolver.evict_where(account_id=account_id)
    if checked and caller.agent_id is None:
        # An admin renewal: the kind follows the credential, nothing else changes.
        async with db.write() as tx:
            await service.credential_renewed(tx, account_id, *checked, caller.actor)
        request.app.state.quota.request(account_id)  # read the renewed login's quota
    elif caller.agent_id is not None:
        async with db.write() as tx:
            await record(
                tx,
                f"agent:{caller.agent_id}",
                "account",
                account_id,
                "account.credential_rotated",
                {"source": "agent_rotation"},
            )


def _credential_shape(value: object) -> object:
    """Describe nested key structure and JSON value types without retaining values."""
    if isinstance(value, dict):
        return {key: _credential_shape(child) for key, child in sorted(value.items())}
    if isinstance(value, list):
        return [_credential_shape(child) for child in value]
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__
