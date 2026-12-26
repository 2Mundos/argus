"""Account lease acquisition and task claiming."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

import aiosqlite
from argus_core.accounts import (
    LOCAL_PROVIDER,
    AccountKind,
    AccountLease,
    LeaseRole,
    ProxyDelivery,
)
from argus_core.codex_auth import CodexAuthError, resolve_chatgpt_workspace_id
from argus_core.custom_accounts import (
    PROVIDER as CUSTOM_PROVIDER,
)
from argus_core.tasks import Task

from argus_api.accounts.service._store import (
    NoAccountError,
    note_attempt_account,
    release,
)
from argus_api.accounts.service.selection import (
    OrchestratorPreference,
    _local_model_eligible,
    _note_switch,
    _only,
    _prefer_local,
    _ranked,
    _Scope,
    _scope,
    _settings,
    _try_lease,
    earliest_reset,
)
from argus_api.config import is_dsh_enabled
from argus_api.db import Tx
from argus_api.disk_guard import DiskGuard
from argus_api.errors import (
    ConflictError,
    ValidationFailedError,
)
from argus_api.proxy.tokens import TokenMinter
from argus_api.secrets import SecretStore, ref_name
from argus_api.tasks import service as tasks


def _codex_workspace_for_proxy(credential: dict[str, Any]) -> str:
    try:
        return resolve_chatgpt_workspace_id(credential)
    except CodexAuthError as exc:
        raise ConflictError(str(exc), code="codex_workspace_routing") from exc


async def held_engine_account_lease(
    tx: Tx, agent_id: str, store: SecretStore
) -> AccountLease | None:
    """The agent's active engine lease as an `AccountLease`, if any."""
    async with tx.conn.execute(
        "SELECT l.id AS lease_id, a.* FROM account_leases l"
        " JOIN accounts a ON a.id = l.account_id"
        " WHERE l.agent_id = ? AND l.role = 'engine' AND l.released_at IS NULL"
        " LIMIT 1",
        (agent_id,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    name = ref_name(row["secret_ref"])
    credential = store.get(name) if name else None
    if credential is None:
        return None
    return AccountLease(
        lease_id=row["lease_id"],
        account_id=row["id"],
        name=row["name"],
        provider=row["provider"],
        kind=row["kind"],
        role="engine",
        credential=credential,
        settings=_settings(row, "engine", credential),
    )


async def finish_proxy_claim_leases(
    tx: Tx,
    agent_id: str,
    store: SecretStore,
    engine_lease: AccountLease | None,
    executor_lease: AccountLease | None,
    minter: TokenMinter,
    proxy_base: str,
) -> tuple[AccountLease | None, AccountLease | None]:
    """Proxy-deliver engine and executor leases for a claim in the caller's write tx."""
    engine = engine_lease
    if engine is None:
        engine = await held_engine_account_lease(tx, agent_id, store)

    async def one(lease: AccountLease | None) -> AccountLease | None:
        if lease is None or lease.provider == LOCAL_PROVIDER:
            return lease
        await tx.conn.execute(
            "UPDATE account_leases SET proxy = 1 WHERE id = ? AND released_at IS NULL",
            (lease.lease_id,),
        )
        return await delivered(tx.conn, lease, minter, proxy_base)

    return await one(engine), await one(executor_lease)


def _require_openai_proxy_routing(leased: AccountLease, *, proxy: bool) -> None:
    """Fail before committing a proxy lease when Codex routing cannot be resolved."""
    if not proxy:
        return
    if leased.provider == "openai" and leased.kind == AccountKind.SUBSCRIPTION:
        _codex_workspace_for_proxy(leased.credential)


async def lease(
    tx: Tx,
    agent_id: str,
    runtime_providers: list[str],
    store: SecretStore,
    role: LeaseRole = "engine",
    *,
    reuse_held: bool = False,
    task_id: str | None,
    attempt: int | None,
    prefer: OrchestratorPreference | None = None,
    credential_kinds: Sequence[str] | None = None,
    runtime: str = "worker",
    local_served_models: Mapping[str, tuple[str, ...] | None] | None = None,
    dsh_enabled: bool | None = None,
    proxy: bool = False,
) -> AccountLease:
    """Lease the best usable account for `role`, ranked globally by priority (then
    least leased, then name); the local model is a tier below every cloud account,
    so it serves only when none of them can, unless the task is trivial, which tries
    it first and takes the cloud in the same call when it cannot serve. `runtime_providers` is only what the
    runtime can technically apply, never an order or allowlist. An agent holds one lease per
    role (`engine`: its harness; `executor`: a delegated CLI; `repository`); a new
    lease replaces the previous one of the same role. Raises NoAccountError.

    Without `task_id` (the internal orchestrator's engine; the route checks who may)
    no task narrows the providers. `prefer` (its `orchestrator.model`) is tried
    first on its own provider; when that cannot serve, the plain ranking applies.
    A lease on the preferred provider carries the preferred `model`.
    `credential_kinds` narrows eligibility to those kinds, never the order
    (builtin-orchestrator spec 3.4). With `proxy` the lease row is marked for the
    credential proxy (`delivered` swaps the credential for a token); a `local`
    account has no secret and is never proxied."""
    if not runtime_providers:
        raise ValidationFailedError("runtime_providers must be non-empty")
    pin = None
    if task_id is None or attempt is None:
        scope = _Scope(runtime_providers, None, None)
        prefer_local = False
    else:
        from argus_api.tasks.execution_routes import current

        if await current(tx.conn, task_id, attempt) is not None and role in {
            "engine",
            "executor",
        }:
            raise ConflictError(
                "execution chain leases are delivered atomically with the claim",
                code="execution_lease_owned",
            )
        await tasks.check_lease(tx, task_id, attempt, agent_id)
        if role == "executor":
            pin = await tasks.executor_pin(tx.conn, task_id)
            if (
                pin is not None
                and pin.executor == "dsh"
                and not is_dsh_enabled(dsh_enabled)
            ):
                raise ValidationFailedError(
                    "dsh executor is disabled (set ARGUS_DSH_ENABLED=true on the API to enable)",
                    code="dsh_disabled",
                )
        scope = await _scope(tx, task_id, role, runtime_providers, agent_id)
        prefer_local = await _prefer_local(tx, task_id, role)
    fallback_to_engine = (
        role == "executor" and pin is not None and pin.executor == "dsh"
    )
    allowed = scope.providers
    credential_kinds = scope.kinds or credential_kinds
    await release(tx, agent_id, "replaced", role)
    result = None
    if prefer is not None and allowed is not None and prefer.provider in allowed:
        result = await _try_lease(
            tx,
            agent_id,
            store,
            role,
            [prefer.provider],
            kinds=credential_kinds,
            runtime=runtime,
            local_served_models=local_served_models,
            prefer=prefer,
            fallback_to_engine=fallback_to_engine,
            proxy=proxy,
        )
        if result is not None:
            result = prefer.apply(result)
    if result is None:
        result = await _try_lease(
            tx,
            agent_id,
            store,
            role,
            allowed,
            reuse_held=reuse_held,
            prefer_local=prefer_local,
            only_account=scope.account,
            kinds=credential_kinds,
            runtime=runtime,
            local_served_models=local_served_models,
            prefer=prefer,
            fallback_to_engine=fallback_to_engine,
            proxy=proxy,
        )
    if result is None:
        reset = await earliest_reset(tx, role, allowed)
        pinned = (
            pin.provider
            if pin is not None
            else (
                await tasks.executor_provider(tx.conn, task_id)
                if role == "executor" and task_id is not None
                else None
            )
        )
        model_note = (
            " (account must configure an executor or engine model)"
            if fallback_to_engine and pinned == CUSTOM_PROVIDER
            else ""
        )
        raise NoAccountError(
            f"no usable {role} account"
            + (
                f": the task's pinned executor needs provider {pinned}{model_note}"
                if pinned
                else ""
            )
            + (f"; earliest reset at {reset.isoformat()}" if reset else ""),
        )
    if task_id is not None and attempt is not None:
        await _note_switch(
            tx,
            agent_id,
            task_id,
            attempt,
            scope,
            {"id": result.account_id, "name": result.name, "provider": result.provider},
        )
    if role == "engine" and task_id is not None and attempt is not None:
        await note_attempt_account(tx, task_id, attempt, agent_id)
    _require_openai_proxy_routing(result, proxy=proxy)
    return result


async def _held_engine_eligible(
    tx: Tx,
    agent_id: str,
    store: SecretStore,
    local_served_models: Mapping[str, tuple[str, ...] | None] | None,
) -> bool:
    async with tx.conn.execute(
        "SELECT a.id, a.provider, a.secret_ref FROM account_leases l"
        " JOIN accounts a ON a.id = l.account_id WHERE l.agent_id = ?"
        " AND l.role = 'engine' AND l.released_at IS NULL LIMIT 1",
        (agent_id,),
    ) as cur:
        row = await cur.fetchone()
    if row is None or row["provider"] != LOCAL_PROVIDER:
        return row is not None
    name = ref_name(row["secret_ref"])
    credential = store.get(name) if name else None
    return bool(
        credential
        and _local_model_eligible(
            row,
            credential,
            runtime="worker",
            local_served_models=local_served_models,
        )
    )


async def _lease_available(
    tx: Tx,
    agent_id: str,
    task: aiosqlite.Row,
    runtime_providers: list[str],
    store: SecretStore,
    local_served_models: Mapping[str, tuple[str, ...] | None] | None = None,
) -> bool:
    """Would `lease` give this task an engine account now? The same narrowing,
    ranking and credential test, without writing."""
    scope = await _scope(tx, task["id"], "engine", runtime_providers, agent_id)
    ranked = _only(
        await _ranked(
            tx,
            agent_id,
            "engine",
            scope.providers,
            prefer_local=await _prefer_local(tx, task["id"], "engine"),
            kinds=scope.kinds,
        ),
        scope.account,
    )
    return any(
        (name := ref_name(r["secret_ref"]))
        and (credential := store.get(name))
        and _local_model_eligible(
            r, credential, runtime="worker", local_served_models=local_served_models
        )
        for r in ranked
    )


async def claim(
    tx: Tx,
    agent_id: str,
    capabilities: list[str],
    runtime_providers: list[str] | None,
    store: SecretStore,
    *,
    default_timeout_s: int = 0,
    disk_guard: DiskGuard | None = None,
    local_served_models: Mapping[str, tuple[str, ...] | None] | None = None,
    dsh_enabled: bool | None = None,
    proxy: bool = False,
    proxy_minter: TokenMinter | None = None,
    proxy_base: str | None = None,
) -> tuple[Task | None, AccountLease | None, AccountLease | None]:
    """Claim a task and, when the agent holds no engine lease, reserve its account
    in the same transaction: a task is only claimed when an account leases for it
    now, so a claim never ends in a lease failure. An agent that already holds an
    engine lease keeps it (the worker re-checks the fit).

    With `proxy_minter` and `proxy_base`, proxy delivery runs in the same write
    transaction (reserved, held, and execution-chain leases)."""
    manages_accounts = await tasks.manages_accounts(tx.conn)
    held_eligible = await _held_engine_eligible(
        tx, agent_id, store, local_served_models
    )
    reserve = bool(runtime_providers) and manages_accounts and not held_eligible
    if proxy:
        held = await held_engine_account_lease(tx, agent_id, store)
        if held is not None:
            _require_openai_proxy_routing(held, proxy=True)
    from argus_api.tasks import execution_routes

    selected = None

    async def admit_execution(tx: Tx, row: aiosqlite.Row) -> bool:
        nonlocal selected
        policy = await execution_routes.resolve(tx.conn, row)
        if policy is None or policy.bypass:
            return False
        selected = await execution_routes.reserve(
            tx,
            row,
            policy,
            agent_id,
            runtime_providers or [],
            capabilities,
            store,
            local_served_models,
            dsh_enabled=dsh_enabled,
            proxy=proxy,
        )
        return selected is not None

    async def can_lease(tx: Tx, task: aiosqlite.Row) -> bool:
        return await _lease_available(
            tx, agent_id, task, runtime_providers or [], store, local_served_models
        )

    task = await tasks.claim(
        tx,
        agent_id,
        capabilities,
        default_timeout_s=default_timeout_s,
        runtime_providers=runtime_providers,
        can_lease=can_lease if reserve else None,
        execution_admission=admit_execution,
        disk_guard=disk_guard,
    )
    if task is None:
        return task, None, None
    engine_lease: AccountLease | None
    executor_lease: AccountLease | None = None
    if selected is not None:
        selection, engine_lease, executor_lease = selected
        await execution_routes.snapshot(tx, task.id, task.attempt, selection)
    elif not reserve:
        await _note_held(tx, agent_id, task, runtime_providers)
        engine_lease = None
    else:
        engine_lease = await lease(
            tx,
            agent_id,
            runtime_providers or [],
            store,
            task_id=task.id,
            attempt=task.attempt,
            runtime="worker",
            local_served_models=local_served_models,
            proxy=proxy,
        )
    # Chain and held leases are not taken by `lease`; the claim records them too.
    await note_attempt_account(tx, task.id, task.attempt, agent_id)
    if proxy and proxy_minter is not None and proxy_base is not None:
        engine_lease, executor_lease = await finish_proxy_claim_leases(
            tx,
            agent_id,
            store,
            engine_lease,
            executor_lease,
            proxy_minter,
            proxy_base,
        )
    return task, engine_lease, executor_lease


async def _note_held(
    tx: Tx, agent_id: str, task: Task, runtime_providers: list[str] | None
) -> None:
    """The caller keeps the engine account it holds: when that account is a valid
    fallback for a pin that cannot serve, record the model switch (the channel keeps
    the account instead of leasing afresh)."""
    if not runtime_providers or not await tasks.manages_accounts(tx.conn):
        return
    async with tx.conn.execute(
        "SELECT a.id, a.name, a.provider FROM account_leases l JOIN accounts a"
        " ON a.id = l.account_id WHERE l.agent_id = ? AND l.role = 'engine'"
        " AND l.released_at IS NULL",
        (agent_id,),
    ) as cur:
        held = await cur.fetchone()
    if held is None:
        return
    scope = await _scope(tx, task.id, "engine", runtime_providers, agent_id)
    if scope.choice is not None and scope.choice.fits(held["provider"], held["id"]):
        await _note_switch(tx, agent_id, task.id, task.attempt, scope, held)


async def delivered(
    conn: aiosqlite.Connection,
    leased: AccountLease,
    minter: TokenMinter,
    proxy_base: str,
) -> AccountLease:
    """`leased` as the worker receives it: for a proxy lease the opaque token and the
    proxy base URL replace the credential (and a `custom` account's own `base_url`),
    so no raw secret leaves Argus. An Anthropic subscription lease gets no base URL:
    it is CONNECT only (credential-proxy spec 3.2). Any other lease is returned
    unchanged."""
    async with conn.execute(
        "SELECT proxy, agent_id FROM account_leases WHERE id = ?", (leased.lease_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None or not row["proxy"]:
        return leased
    base = f"http://{proxy_base}/proxy"
    settings = leased.settings
    route = {"anthropic": f"{base}/anthropic", "openai": f"{base}/openai"}.get(
        leased.provider
    )
    if leased.provider == "anthropic" and leased.kind == AccountKind.SUBSCRIPTION:
        # With HTTPS_PROXY also set, Claude Code sends an http base URL to the proxy
        # in absolute form, which the reverse routes answer 404.
        route = None
    if leased.provider == CUSTOM_PROVIDER and settings is not None:
        # The proxy forwards the path after the lease id to the account's origin,
        # so the account's own base path stays part of the client's base URL.
        prefix = urlsplit(settings.base_url).path.rstrip("/")
        route = f"{base}/custom/{leased.lease_id}{prefix}"
    if settings is not None and route is not None:
        settings = settings.model_copy(update={"base_url": route})
    agent_id = row["agent_id"]
    connect_password = minter.connect_password(agent_id)
    connect_url = f"http://{agent_id}:{connect_password}@{proxy_base}"
    public_cred: dict = {}
    if leased.provider == "openai" and leased.kind == AccountKind.SUBSCRIPTION:
        public_cred["chatgpt_workspace_id"] = _codex_workspace_for_proxy(
            leased.credential
        )
    return leased.model_copy(
        update={
            "credential": public_cred,
            "settings": settings,
            "proxy": ProxyDelivery(
                token=minter.mint(leased.lease_id),
                base_url=route,
                connect_url=connect_url,
                connect_password=connect_password,
            ),
        }
    )
