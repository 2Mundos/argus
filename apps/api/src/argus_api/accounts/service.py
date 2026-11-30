"""Account registry, leasing, exhaustion fallback, and usage (worker lifecycle 3.9).

The database holds the registry and leases; credentials come from the secret
store and are only ever handed to the agent holding a lease.
"""

import json
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NamedTuple
from uuid import uuid4

import aiosqlite
from argus_core import claude_auth
from argus_core.accounts import (
    LOCAL_PROVIDER,
    REPOSITORY_PROVIDERS,
    Account,
    AccountCreate,
    AccountLease,
    AccountUpdate,
    AuthRejectedReport,
    CredentialState,
    ExhaustedReport,
    FallbackResult,
    LeaseRole,
    NativeSessionReport,
    ProvisionalUsageReport,
    QuotaWindow,
    Usage,
    UsageReport,
    fallback_tier,
    local_lease_settings,
    quota_exempt,
    role_accepts,
)
from argus_core.custom_accounts import (
    PROVIDER as CUSTOM_PROVIDER,
)
from argus_core.custom_accounts import (
    CustomConfig,
    LeaseSettings,
    lease_settings,
    serves_role,
)
from argus_core.decisions import Audience, DecisionKind
from argus_core.quota import (
    QuotaHit,
    auth_expired_output,
    classify_quota,
    sanitize_notice,
)
from argus_core.tasks import HarnessModel, ModelId, Task
from pydantic import TypeAdapter

from argus_api.accounts import usage
from argus_api.accounts.eligibility import LEASE_BLOCK_SQL, engine_pool
from argus_api.accounts.local_health import HEALTH_REASONS
from argus_api.config import is_dsh_enabled
from argus_api.db import Tx, ts
from argus_api.decisions import store as decision_store
from argus_api.disk_guard import DiskGuard
from argus_api.engine_choice import EngineChoice
from argus_api.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationFailedError,
)
from argus_api.events import record
from argus_api.modeltrace import service as modeltrace
from argus_api.secrets import SecretStore, ref_name
from argus_api.tasks import cost as task_cost
from argus_api.tasks import quota_resume
from argus_api.tasks import service as tasks

log = logging.getLogger(__name__)
DEFAULT_COOLDOWN = timedelta(hours=1)
NO_ACCOUNT = "no_account"  # the lease error code; tasks wait as `awaiting_quota`


class NoAccountError(ConflictError):
    code = NO_ACCOUNT


# -- registry ------------------------------------------------------------------------


def credential_state(
    account: Account, store: SecretStore, now: datetime
) -> CredentialState | None:
    """present / missing / expired from the in-memory secret store, with no provider
    call. Only Claude documents carry an `expiresAt`; None for repository and local
    accounts, which hold no model credential."""
    if account.provider in REPOSITORY_PROVIDERS or account.provider == LOCAL_PROVIDER:
        return None
    name = ref_name(account.secret_ref)
    doc = store.get(name) if name else None
    if doc is None:
        return CredentialState(state="missing")
    expires = (
        claude_auth.stored_expiry(doc) if account.provider == "anthropic" else None
    )
    if expires is not None and expires <= now:
        return CredentialState(state="expired", expires_at=expires)
    return CredentialState(state="present", expires_at=expires)


def with_credential(
    accounts: list[Account], store: SecretStore, now: datetime
) -> list[Account]:
    return [
        a.model_copy(
            update={
                "credential": credential_state(a, store, now),
                "admin_key": _admin_key_state(a, store),
            }
        )
        for a in accounts
    ]


def is_cursor_key_account(provider: str, kind: str) -> bool:
    return provider == "cursor" and kind == "api_key"


def _admin_key_state(account: Account, store: SecretStore) -> str | None:
    """present / missing for a Cursor API-key account; never the key."""
    if account.admin_key is None:
        return None
    present = account.admin_key == "present" and store.get(
        admin_secret_name(account.id)
    )
    return "present" if present else "missing"


def admin_secret_name(account_id: str) -> str:
    return f"cursor-admin-{account_id}"


async def set_admin_key(tx: Tx, account_id: str, actor: str) -> None:
    """Point the account at its admin secret (`cursor-admin-<id>`), or clear it."""
    row = await _row(tx.conn, account_id)
    if not is_cursor_key_account(row["provider"], row["kind"]):
        raise ValidationFailedError("an admin key belongs to a Cursor API-key account")
    await tx.conn.execute(
        "UPDATE accounts SET admin_secret_ref = ?, updated_at = ? WHERE id = ?",
        (f"sops:{admin_secret_name(account_id)}", ts(tx.now), account_id),
    )
    await record(tx, actor, "account", account_id, "account.admin_key_set")


async def clear_admin_key(tx: Tx, account_id: str, actor: str) -> str | None:
    """Forget the admin key; returns the secret name to delete."""
    row = await _row(tx.conn, account_id)
    ref = row["admin_secret_ref"]
    if ref is None:
        return None
    await tx.conn.execute(
        "UPDATE accounts SET admin_secret_ref = NULL, updated_at = ? WHERE id = ?",
        (ts(tx.now), account_id),
    )
    await tx.conn.execute(
        "DELETE FROM account_quota WHERE account_id = ? AND source = 'polled'",
        (account_id,),
    )
    await record(tx, actor, "account", account_id, "account.admin_key_cleared")
    return ref_name(ref)


async def get_account(
    conn: aiosqlite.Connection, account_id: str, now: datetime
) -> Account:
    async with conn.execute(
        _SELECT + " WHERE a.id = :id",
        {"since": ts(now - timedelta(days=1)), "id": account_id},
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"account not found: {account_id}")
    return await _to_account(conn, row, now)


async def list_accounts(conn: aiosqlite.Connection, now: datetime) -> list[Account]:
    async with conn.execute(
        _SELECT + " ORDER BY a.provider, a.priority DESC, a.name",
        {"since": ts(now - timedelta(days=1))},
    ) as cur:
        rows = await cur.fetchall()
    return [await _to_account(conn, r, now) for r in rows]


async def create_account(
    tx: Tx,
    account_id: str,
    body: AccountCreate,
    secret_ref: str,
    actor: str,
    store: SecretStore,
) -> Account:
    name = ref_name(secret_ref)
    missing = name is None or store.get(name) is None
    now = ts(tx.now)
    await tx.conn.execute(
        "INSERT INTO accounts (id, name, provider, kind, secret_ref, priority, max_leases,"
        " state, disabled_reason, auto_disabled, labels, created_at, updated_at,"
        " token_limits, config) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            account_id,
            body.name,
            body.provider,
            body.kind,
            secret_ref,
            body.priority,
            body.max_leases,
            "disabled" if missing else "available",
            f"secret not found: {secret_ref}" if missing else None,
            int(missing),
            json.dumps(body.labels),
            now,
            now,
            json.dumps(body.token_limits) if body.token_limits else None,
            body.config.model_dump_json() if body.config else None,
        ),
    )
    await record(
        tx, actor, "account", account_id, "account.created", {"provider": body.provider}
    )
    if not missing:
        await release_waiting_tasks(tx)
    return await get_account(tx.conn, account_id, tx.now)


async def update_account(
    tx: Tx, account_id: str, body: AccountUpdate, actor: str
) -> Account:
    row = await _row(tx.conn, account_id)
    fields: dict[str, Any] = {}
    if body.name is not None and body.name != row["name"]:
        async with tx.conn.execute(
            "SELECT 1 FROM accounts WHERE name = ?", (body.name,)
        ) as cur:
            if await cur.fetchone():
                raise ConflictError(
                    f"an account named {body.name!r} already exists", code="name_taken"
                )
        fields["name"] = body.name
    if body.priority is not None:
        fields["priority"] = body.priority
    if "max_leases" in body.model_fields_set:
        fields["max_leases"] = body.max_leases
    if body.labels is not None:
        fields["labels"] = json.dumps(body.labels)
    if "billing_day" in body.model_fields_set:
        fields["billing_day"] = body.billing_day
    if "token_limits" in body.model_fields_set:
        fields["token_limits"] = (
            json.dumps(body.token_limits) if body.token_limits else None
        )
    if body.config is not None:
        if row["provider"] != CUSTOM_PROVIDER:
            raise ValidationFailedError("config applies to custom accounts only")
        fields["config"] = body.config.model_dump_json()
    if body.enabled is False and row["state"] != "disabled":
        fields |= {
            "state": "disabled",
            "disabled_reason": f"disabled by {actor}",
            "exhausted_until": None,
            "auto_disabled": 0,
        }
    elif body.enabled is True and row["state"] == "disabled":
        fields |= {"state": "available", "disabled_reason": None, "auto_disabled": 0}
    if fields:
        fields["updated_at"] = ts(tx.now)
        assignments = ", ".join(f"{k} = ?" for k in fields)
        await tx.conn.execute(
            f"UPDATE accounts SET {assignments} WHERE id = ?",  # noqa: S608 - code-controlled keys
            (*fields.values(), account_id),
        )
        await record(
            tx,
            actor,
            "account",
            account_id,
            "account.updated",
            {"fields": sorted(fields)},
        )
        if fields.get("state") == "available":
            await release_waiting_tasks(tx)
    return await get_account(tx.conn, account_id, tx.now)


async def delete_account(
    tx: Tx, account_id: str, confirm_name: str, actor: str
) -> str | None:
    """Remove an account and its ended leases. Usage rows are detached
    (`account_id` and `role` cleared) so finished attempts keep their outcome
    (account usage 3.10) and show in Cost as unattributed. `confirm_name` must
    be the account's current name, so a stale or wrong target is refused; an
    account with an active lease is refused.

    Returns the name of the Argus-generated secret that is now unreferenced and
    should be removed by the caller, or None. The secret store is not part of
    this SQL transaction; the caller coordinates the two."""
    row = await _row(tx.conn, account_id)
    if confirm_name != row["name"]:
        raise ConflictError(
            "confirmation does not match the account's current name",
            code="name_mismatch",
        )
    async with tx.conn.execute(
        "SELECT count(*) FROM account_leases WHERE account_id = ? AND released_at IS NULL",
        (account_id,),
    ) as cur:
        active = (await cur.fetchone() or (0,))[0]
    if active:
        raise ConflictError(
            f"account has {active} active lease(s); wait for release or disable it",
            code="account_in_use",
        )
    # Detach, do not delete: attempt outcomes stay for coverage and Cost.
    await tx.conn.execute(
        "UPDATE account_usage SET account_id = NULL, role = NULL WHERE account_id = ?",
        (account_id,),
    )
    await tx.conn.execute(
        "DELETE FROM account_leases WHERE account_id = ?", (account_id,)
    )
    await tx.conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    # Only an entry Argus generated (`account-*`) and no other account still
    # references; an operator-managed ref, or one a sibling uses, stays.
    secret = ref_name(row["secret_ref"])
    async with tx.conn.execute(
        "SELECT count(*) FROM accounts WHERE secret_ref = ?", (row["secret_ref"],)
    ) as cur:
        shared = (await cur.fetchone() or (0,))[0]
    removable = (
        secret if secret and secret.startswith("account-") and not shared else None
    )
    await record(
        tx,
        actor,
        "account",
        account_id,
        "account.deleted",
        {
            "name": row["name"],
            "provider": row["provider"],
            "secret_removed": removable is not None,
        },
    )
    return removable


async def reconcile_secrets(tx: Tx, store: SecretStore) -> None:
    """Disable accounts whose secret is missing; re-enable the ones Argus disabled
    for that reason once it is back. Runs at startup and after a reload."""
    async with tx.conn.execute("SELECT * FROM accounts") as cur:
        rows = await cur.fetchall()
    for row in rows:
        name = ref_name(row["secret_ref"])
        present = name is not None and store.get(name) is not None
        if not present and row["state"] != "disabled":
            await _disable(tx, row["id"], f"secret not found: {row['secret_ref']}")
        elif (
            present
            and row["state"] == "disabled"
            and row["auto_disabled"]
            # An unhealthy local model is only brought back by its own probe.
            and not (row["disabled_reason"] or "").startswith(HEALTH_REASONS)
        ):
            await tx.conn.execute(
                "UPDATE accounts SET state = 'available', disabled_reason = NULL,"
                " auto_disabled = 0, updated_at = ? WHERE id = ?",
                (ts(tx.now), row["id"]),
            )
            await record(tx, "system", "account", row["id"], "account.available")
    await release_waiting_tasks(tx)


# -- leasing ---------------------------------------------------------------------------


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
    prefer: "OrchestratorPreference | None" = None,
    credential_kinds: Sequence[str] | None = None,
    runtime: str = "worker",
    local_served_models: Mapping[str, tuple[str, ...] | None] | None = None,
    dsh_enabled: bool | None = None,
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
    (builtin-orchestrator spec 3.4)."""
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
    return result


ORCHESTRATOR_MODEL_KEY = "orchestrator.model"


# Providers `orchestrator.model` names directly, with an optional model that
# replaces the account's own (internal-orchestrator spec 3.1).
ACCOUNT_MODEL_PROVIDERS = (LOCAL_PROVIDER, CUSTOM_PROVIDER)
_MODEL_ID: TypeAdapter[str] = TypeAdapter(ModelId)


@dataclass(frozen=True)
class OrchestratorPreference:
    provider: str
    model: str | None
    # True: the model goes on `settings` (and a local credential), not `model`.
    account_model: bool = False

    def apply(self, leased: AccountLease) -> AccountLease:
        """The lease as the preferred provider serves it: only the returned copy
        changes, never the stored account."""
        if self.model is None:
            return leased
        if not self.account_model:
            return leased.model_copy(update={"model": self.model})
        update: dict[str, Any] = {}
        if leased.settings is not None:
            update["settings"] = leased.settings.model_copy(
                update={"model": self.model}
            )
        if leased.provider == LOCAL_PROVIDER:
            update["credential"] = {**leased.credential, "model": self.model}
        return leased.model_copy(update=update)


def orchestrator_preference(value: object) -> OrchestratorPreference | None:
    """`orchestrator.model` as a preference: `<engine>/<model>` with a harness
    engine (`claude`, `codex`), or `local` / `custom` with an optional `/<model>`.
    Anything else is no preference (ordinary ranking)."""
    if not isinstance(value, str):
        return None
    head, _, model = value.partition("/")
    if head in ACCOUNT_MODEL_PROVIDERS:
        try:
            model = _MODEL_ID.validate_python(model) if model else ""
        except ValueError:
            return None
        return OrchestratorPreference(head, model or None, account_model=True)
    try:
        pin = HarnessModel.model_validate({"engine": head, "model": model})
    except ValueError:
        return None
    return OrchestratorPreference(pin.provider, pin.model)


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
) -> tuple[Task | None, AccountLease | None]:
    """Claim a task and, when the agent holds no engine lease, reserve its account
    in the same transaction: a task is only claimed when an account leases for it
    now, so a claim never ends in a lease failure. An agent that already holds an
    engine lease keeps it (the worker re-checks the fit)."""
    manages_accounts = await tasks.manages_accounts(tx.conn)
    held_eligible = await _held_engine_eligible(
        tx, agent_id, store, local_served_models
    )
    reserve = bool(runtime_providers) and manages_accounts and not held_eligible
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
        return task, None
    if selected is not None:
        selection, engine, _executor = selected
        await execution_routes.snapshot(tx, task.id, task.attempt, selection)
        return task, engine
    if not reserve:
        await _note_held(tx, agent_id, task, runtime_providers)
        return task, None
    leased = await lease(
        tx,
        agent_id,
        runtime_providers or [],
        store,
        task_id=task.id,
        attempt=task.attempt,
        runtime="worker",
        local_served_models=local_served_models,
    )
    return task, leased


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


async def exhausted(
    tx: Tx,
    agent_id: str,
    account_id: str,
    report: ExhaustedReport,
    store: SecretStore,
    cooldown: timedelta = DEFAULT_COOLDOWN,
) -> FallbackResult:
    """The agent hit a quota on its leased account: mark it exhausted, then fall
    back to the best remaining usable account of any provider (priority order, no
    preference for the previous provider). With nothing left, a steer-capable
    assignee pauses in place; others block as `awaiting_quota`. A next account
    ends the attempt cleanly (no mid-attempt credential swap). The task keeps
    its attempt and failures either way.

    Without a task (the internal orchestrator's engine; the route checks who may)
    nothing narrows the fallback, nothing is blocked, and the failover event is on
    the agent."""
    held = await _lease_on(tx.conn, agent_id, account_id, report.role)
    if held is None:
        raise ConflictError(
            f"agent {agent_id} does not hold a lease on account {account_id}",
            code="not_leased",
        )
    task_id = report.task_id
    attempt = report.attempt
    if task_id is not None and attempt is not None:
        from argus_api.tasks.execution_routes import current

        if await current(tx.conn, task_id, attempt) is not None:
            raise ConflictError(
                "stop the runtime and report a complete execution route advance",
                code="execution_report_required",
            )
    # Fence before any write: a stale claim must not exhaust anything. An expired
    # one may, as for `fail`: the quota was hit while the lease still held.
    if task_id is not None and attempt is not None:
        await tasks.check_lease(tx, task_id, attempt, agent_id, allow_expired=True)
    async with tx.conn.execute(
        "SELECT provider FROM accounts WHERE id = ?", (account_id,)
    ) as cur:
        account_row = await cur.fetchone()
    if account_row is None or account_row["provider"] not in report.runtime_providers:
        raise ConflictError(
            "the exhausted account provider must be declared in runtime_providers",
            code="provider_not_declared",
        )
    role = held["role"]
    reason = sanitize_notice(report.reason)
    detail = _reset_detail(
        report.until,
        report.reset_status,
        report.reset_text,
        report.source,
        report.reason_code,
    )
    previous, reset_at = await _mark_exhausted(
        tx, agent_id, account_id, report.until, reason, cooldown, detail
    )
    if report.reason_code == "auth_expired":
        await _login_required(
            tx,
            agent_id,
            account_id,
            task_id,
            attempt,
            report.source or "structured",
            role=role,
        )
    if task_id is None:
        scope = _Scope(report.runtime_providers, None, None)
        prefer_local = False
    else:
        scope = await _scope(tx, task_id, role, report.runtime_providers, agent_id)
        prefer_local = await _prefer_local(tx, task_id, role)
    allowed = scope.providers
    next_candidate = _only(
        await _ranked(
            tx,
            agent_id,
            role,
            allowed,
            prefer_local=prefer_local,
            kinds=report.credential_kinds,
        ),
        scope.account,
    )
    # Pause in place when nothing remains and the assignee can take a resume
    # steer: keep the account lease and the claim (session continuity 3.2).
    from argus_api.tasks import pause as task_pause
    from argus_api.tasks import steers

    pause_in_place = False
    if (
        not next_candidate
        and task_id is not None
        and attempt is not None
        and report.reason_code != "auth_expired"
    ):
        async with tx.conn.execute(
            "SELECT a.runtime FROM tasks t JOIN agents a ON a.id = t.assignee_agent_id"
            " WHERE t.id = ?",
            (task_id,),
        ) as cur:
            agent = await cur.fetchone()
        pause_in_place = agent is not None and steers.accepts(agent["runtime"])

    if not pause_in_place:
        await release(tx, agent_id, "exhausted", role)
    # The switch itself happens at the next claim, through a lease bound to it.
    await _failover(
        tx,
        agent_id,
        task_id,
        attempt,
        previous,
        next_candidate[0]["name"] if next_candidate else None,
        reason,
        account_id,
        next_candidate[0]["id"] if next_candidate else None,
        detail | {"reset_at": reset_at},
    )
    if next_candidate:
        # End the attempt cleanly; no mid-attempt credential swap (3.3 / 3.5).
        if task_id is not None and attempt is not None:
            await tasks.pause_for_quota(
                tx, agent_id, task_id, attempt, reason, wait=False
            )
            if report.native_session is not None:
                await quota_resume.record_session(
                    tx, agent_id, task_id, attempt, report.native_session, "quota"
                )
        return FallbackResult(
            lease=None,
            next_account_id=next_candidate[0]["id"],
            next_account_name=next_candidate[0]["name"],
            next_provider=next_candidate[0]["provider"],
        )
    if task_id is None or attempt is None:
        return FallbackResult(
            lease=None, earliest_reset=await earliest_reset(tx, role, allowed)
        )
    if pause_in_place:
        await task_pause.set_pause(
            tx, agent_id, task_id, attempt, "quota", account_id=account_id
        )
        return FallbackResult(
            lease=None,
            earliest_reset=await earliest_reset(tx, role, allowed),
            paused=True,
            pause_reason="quota",
        )
    await tasks.pause_for_quota(tx, agent_id, task_id, attempt, reason, wait=True)
    if report.native_session is not None:
        await quota_resume.record_session(
            tx, agent_id, task_id, attempt, report.native_session, "quota"
        )
    return FallbackResult(
        lease=None,
        earliest_reset=await earliest_reset(tx, role, allowed),
        task_blocked=True,
    )


_AUTH_REJECTED_REASONS = {
    "openai": "OpenAI/Codex authentication expired",
    "anthropic": "Claude authentication failed",
    "copilot": "The executor CLI rejected the account credential",
    "google": "The executor CLI rejected the account credential",
}


async def auth_rejected(
    tx: Tx,
    agent_id: str,
    account_id: str,
    report: AuthRejectedReport,
) -> None:
    """Write `account.auth_rejected` without exhausting or releasing the lease."""
    held = await _lease_on(tx.conn, agent_id, account_id, report.role)
    if held is None:
        raise ConflictError(
            f"agent {agent_id} does not hold a lease on account {account_id}",
            code="not_leased",
        )
    if report.task_id is not None and report.attempt is not None:
        await tasks.check_lease(tx, report.task_id, report.attempt, agent_id)
    async with tx.conn.execute(
        "SELECT provider FROM accounts WHERE id = ?", (account_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"account not found: {account_id}")
    await _record_auth_rejected(
        tx,
        agent_id,
        account_id,
        report.task_id,
        report.attempt,
        report.role,
        report.source,
        _AUTH_REJECTED_REASONS.get(row["provider"], "authentication rejected"),
    )


async def _record_auth_rejected(
    tx: Tx,
    agent_id: str,
    account_id: str,
    task_id: str | None,
    attempt: int | None,
    role: LeaseRole,
    source: str | None,
    reason: str,
) -> None:
    await record(
        tx,
        f"agent:{agent_id}",
        "account",
        account_id,
        "account.auth_rejected",
        {
            "task_id": task_id,
            "attempt": attempt,
            "role": role,
            "source": source or "structured",
            "reason": reason,
        },
    )


async def fail_task(
    tx: Tx,
    agent_id: str,
    task_id: str,
    attempt: int,
    error: str,
    reason: str,
    store: SecretStore,
    cooldown: timedelta = DEFAULT_COOLDOWN,
    *,
    oom_kill: bool = False,
    native_session: NativeSessionReport | None = None,
    details: list[str] | None = None,
) -> Task:
    """`POST /tasks/{id}/fail`. A `provider_failure` whose error is a known quota
    notice of the provider the agent's engine account belongs to is not a task
    failure: the account is exhausted, the agent moves to the next one, and the task
    returns to `ready` (or waits as `awaiting_quota` when nothing is left) with
    `failures` unchanged. Anything else fails the attempt as before."""
    if reason == tasks.RUNTIME_SWITCH_FAILED:
        return await _switch_failed(tx, agent_id, task_id, attempt, error)
    from argus_api.tasks.execution_routes import current

    if (
        reason in {"quota", "account_unavailable", "provider_failure"}
        and await current(tx.conn, task_id, attempt) is not None
    ):
        raise ConflictError(
            "explicit execution routes require a fenced report after stopping",
            code="execution_report_required",
        )
    held = None
    if reason in {"provider_failure", "session_lost"}:
        async with tx.conn.execute(
            "SELECT l.providers, a.id, a.name, a.provider FROM account_leases l"
            " JOIN accounts a ON a.id = l.account_id WHERE l.agent_id = ?"
            " AND l.role = 'engine' AND l.released_at IS NULL",
            (agent_id,),
        ) as cur:
            held = await cur.fetchone()
    if held is not None and (pattern := auth_expired_output(error)):
        await _login_required(
            tx, agent_id, held["id"], task_id, attempt, "stderr", pattern
        )
        if await current(tx.conn, task_id, attempt) is None:
            return await _auth_expired_failover(
                tx, agent_id, task_id, attempt, held, native_session
            )
    hit = (
        classify_quota(error, held["provider"], tx.now)
        if held and reason == "provider_failure"
        else None
    )
    if held is None or hit is None:
        task = await tasks.fail(
            tx,
            agent_id,
            task_id,
            attempt,
            error,
            reason,
            oom_kill=oom_kill,
            details=details,
        )
        # A confirmed container exit can resume the same conversation next time
        # (quota resume spec 3.2); a stall or `agent_ended` cannot name one.
        if native_session is not None and reason == "session_lost":
            await quota_resume.record_session(
                tx, agent_id, task_id, attempt, native_session, "session_lost"
            )
        return task
    await tasks.check_lease(tx, task_id, attempt, agent_id, allow_expired=True)
    detail = _hit_detail(
        hit, "structured" if error.lstrip().startswith("{") else "notice"
    )
    previous, reset_at = await _mark_exhausted(
        tx, agent_id, held["id"], hit.until, hit.reason, cooldown, detail
    )
    scope = await _scope(
        tx, task_id, "engine", json.loads(held["providers"]) or None, agent_id
    )
    # No lease here: the next claim leases (bound to it) and the channel applies it.
    next_candidate = _only(
        await _ranked(
            tx,
            agent_id,
            "engine",
            scope.providers,
            prefer_local=await _prefer_local(tx, task_id, "engine"),
        ),
        scope.account,
    )
    from argus_api.tasks import pause as task_pause
    from argus_api.tasks import steers

    pause_in_place = False
    if not next_candidate:
        async with tx.conn.execute(
            "SELECT a.runtime FROM tasks t JOIN agents a ON a.id = t.assignee_agent_id"
            " WHERE t.id = ?",
            (task_id,),
        ) as cur:
            agent = await cur.fetchone()
        pause_in_place = agent is not None and steers.accepts(agent["runtime"])
    if not pause_in_place:
        await release(tx, agent_id, "exhausted", "engine")
    await _failover(
        tx,
        agent_id,
        task_id,
        attempt,
        previous,
        next_candidate[0]["name"] if next_candidate else None,
        hit.reason,
        held["id"],
        next_candidate[0]["id"] if next_candidate else None,
        detail | {"reset_at": reset_at},
    )
    if pause_in_place:
        return await task_pause.set_pause(
            tx, agent_id, task_id, attempt, "quota", account_id=held["id"]
        )
    task = await tasks.pause_for_quota(
        tx, agent_id, task_id, attempt, hit.reason, wait=not next_candidate
    )
    if native_session is not None:
        await quota_resume.record_session(
            tx, agent_id, task_id, attempt, native_session, "quota"
        )
    return await tasks.get_task(tx.conn, task.id)


async def _login_required(
    tx: Tx,
    agent_id: str,
    account_id: str,
    task_id: str | None,
    attempt: int | None,
    source: str,
    pattern: str | None = None,
    role: LeaseRole = "engine",
) -> None:
    """The account's provider login expired (failure classes 3.6): the durable
    exclusion is `account.auth_rejected` (the derived `auth_rejected` lease block),
    `account.auth_expired` is the audit event, and one open notice per account asks
    a human to renew the login. Names and the matched pattern only; no token."""
    row = await _row(tx.conn, account_id)
    await _record_auth_rejected(
        tx,
        agent_id,
        account_id,
        task_id,
        attempt,
        role,
        source,
        _AUTH_REJECTED_REASONS.get(row["provider"], "authentication expired"),
    )
    await record(
        tx,
        f"agent:{agent_id}",
        "account",
        account_id,
        "account.auth_expired",
        {"task_id": task_id, "attempt": attempt, "pattern": pattern},
    )
    if await decision_store.open_ids(tx.conn, "account", account_id):
        return
    await decision_store.open_decision(
        tx,
        subject_type="account",
        subject_id=account_id,
        kind=DecisionKind.POLICY,
        question=(
            f"The login of account {row['name']} has expired. Renew it, or replace"
            " its credential, then mark the account available."
        ),
        options=["approve", "reject"],
        audience=Audience.HUMAN,
        requested_by="system",
        payload={"reason": "auth_expired"},
    )


async def _auth_expired_failover(
    tx: Tx,
    agent_id: str,
    task_id: str,
    attempt: int,
    held: aiosqlite.Row,
    native_session: NativeSessionReport | None,
) -> Task:
    """An expired login ended the attempt, which is not the task's fault: release the
    lease, send the task back to `ready` (or `awaiting_quota` when no other account
    can serve it) with `failures` unchanged. The blocked account is no candidate for
    the next claim."""
    await tasks.check_lease(tx, task_id, attempt, agent_id, allow_expired=True)
    await release(tx, agent_id, "auth_expired", "engine")
    scope = await _scope(
        tx, task_id, "engine", json.loads(held["providers"]) or None, agent_id
    )
    next_candidate = _only(
        await _ranked(
            tx,
            agent_id,
            "engine",
            scope.providers,
            prefer_local=await _prefer_local(tx, task_id, "engine"),
        ),
        scope.account,
    )
    note = f"login of account {held['name']} expired"
    task = await tasks.pause_for_quota(
        tx,
        agent_id,
        task_id,
        attempt,
        note,
        wait=not next_candidate,
        reason="auth_expired",
    )
    if native_session is not None:
        await quota_resume.record_session(
            tx, agent_id, task_id, attempt, native_session, "auth_expired"
        )
    await _failover(
        tx,
        agent_id,
        task_id,
        attempt,
        held["name"],
        next_candidate[0]["name"] if next_candidate else None,
        note,
        held["id"],
        next_candidate[0]["id"] if next_candidate else None,
        {"reason_code": "auth_expired", "source": "log"},
    )
    return await tasks.get_task(tx.conn, task.id)


async def mark_available(tx: Tx, account_id: str, actor: str) -> None:
    """Clear a login block by hand (`account.auth_cleared`), make an exhausted
    account available again, close the account's open notice and wake the tasks
    that waited for an account (including in-place quota pauses). A disabled
    account stays disabled."""
    from argus_api.tasks import pause as task_pause

    await _row(tx.conn, account_id)  # NotFoundError for an unknown id
    await tx.conn.execute(
        "UPDATE accounts SET state = 'available', exhausted_until = NULL,"
        " updated_at = ? WHERE id = ? AND state = 'exhausted'",
        (ts(tx.now), account_id),
    )
    await record(tx, actor, "account", account_id, "account.auth_cleared", {})
    await decision_store.cancel_open(tx, "account", account_id)
    await task_pause.clear_quota_pauses(tx, account_id, cleared_by="account_available")
    await release_waiting_tasks(tx)


async def _switch_failed(
    tx: Tx, agent_id: str, task_id: str, attempt: int, error: str
) -> Task:
    """The old runtime did not stop, so the new account was never applied: drop the
    engine lease, record it, and block the task without spending an attempt."""
    await tasks.check_lease(tx, task_id, attempt, agent_id, allow_expired=True)
    async with tx.conn.execute(
        "SELECT a.id, a.name FROM account_leases l JOIN accounts a"
        " ON a.id = l.account_id WHERE l.agent_id = ? AND l.role = 'engine'"
        " AND l.released_at IS NULL",
        (agent_id,),
    ) as cur:
        held = await cur.fetchone()
    note = sanitize_notice(error)
    from argus_api.tasks.execution_routes import current

    if await current(tx.conn, task_id, attempt) is None:
        await release(tx, agent_id, "switch_failed", "engine")
    # Explicit tuples retain their capacity until the old runtime is confirmed
    # stopped or the existing dead-agent reaper revokes it. A failed stop must
    # not free capacity for another concurrent run.
    await record(
        tx,
        f"agent:{agent_id}",
        "task",
        task_id,
        "account.switch_failed",
        {
            "attempt": attempt,
            "account": held["name"] if held else None,
            "error": note,
        },
    )
    return await tasks.block_switch_failed(tx, agent_id, task_id, attempt, note)


async def switch_applied(
    tx: Tx, agent_id: str, task_id: str, attempt: int, account_id: str
) -> None:
    """The channel applied the leased account and recycled the runtime: the failover
    trail of that attempt turns from `pending` to `applied`."""
    await tasks.check_lease(tx, task_id, attempt, agent_id)
    row = await _row(tx.conn, account_id)
    await record(
        tx,
        f"agent:{agent_id}",
        "task",
        task_id,
        "account.switch_applied",
        {"attempt": attempt, "account": row["name"]},
    )


async def mark_awaiting_quota(
    tx: Tx, agent_id: str, capabilities: list[str], runtime_providers: list[str]
) -> list[str]:
    """The agent found no usable account, so it never claims. Mark the `ready` tasks
    it could have claimed as `awaiting_quota` (refill time shown from the exhausted
    accounts). Refused while any account is usable: nobody can park work by asking."""
    if not runtime_providers:
        raise ValidationFailedError("runtime_providers must be non-empty")
    if await _ranked(tx, agent_id, "engine", runtime_providers):
        raise ConflictError("a usable account exists", code="account_available")
    return await tasks.await_quota_ready(tx, agent_id, capabilities)


async def _mark_exhausted(
    tx: Tx,
    agent_id: str,
    account_id: str,
    until: datetime | None,
    reason: str,
    cooldown: timedelta,
    detail: dict[str, Any] | None = None,
) -> tuple[str, datetime | None]:
    """Exhaust the account until the reported reset (else the cooldown); never
    shorten an existing mark. Returns the account name and the mark it now has
    (None for a quota-exempt account). The event says whether the time was the
    provider's (`until_kind: stated`) or the cooldown.

    A quota-exempt provider (the local model) has no limit to hit: the report is
    recorded and the account stays as it is, available or not by its own probe."""
    row = await _row(tx.conn, account_id)
    if quota_exempt(row["provider"]):
        await record(
            tx,
            f"agent:{agent_id}",
            "account",
            account_id,
            "account.exhausted",
            {"until": None, "reason": reason, "quota_exempt": True} | (detail or {}),
        )
        return row["name"], None
    stated = bool(until and until > tx.now)
    new = until if until and stated else tx.now + cooldown
    current = row["exhausted_until"]
    if (
        row["state"] == "exhausted"
        and current
        and datetime.fromisoformat(current) > new
    ):
        new = datetime.fromisoformat(current)
    await tx.conn.execute(
        "UPDATE accounts SET state = 'exhausted', exhausted_until = ?, updated_at = ?"
        " WHERE id = ? AND state != 'disabled'",
        (ts(new), ts(tx.now), account_id),
    )
    await record(
        tx,
        f"agent:{agent_id}",
        "account",
        account_id,
        "account.exhausted",
        {
            "until": new.isoformat(),
            "until_kind": "stated" if stated else "cooldown",
            "reason": reason,
        }
        | (detail or {}),
    )
    return row["name"], new


async def _failover(
    tx: Tx,
    agent_id: str,
    task_id: str | None,
    attempt: int | None,
    from_name: str,
    to_name: str | None,
    reason: str,
    from_id: str,
    to_id: str | None,
    detail: dict[str, Any] | None = None,
) -> None:
    """The visible record of an account switch: an event on the task and one
    structured log line. Names only; no credential ever reaches either. `outcome`
    is `switched` (another account is ranked; applied at the next claim, `apply`
    pending) or `awaiting_quota` (none left)."""
    reset_at = (detail or {}).get("reset_at")
    data = {
        "from": from_name,
        "to": to_name,
        "reason": sanitize_notice(reason, 500),
        "task_id": task_id,
        "attempt": attempt,
        "outcome": "switched" if to_id else "awaiting_quota",
        "apply": "pending" if to_id else "not_needed",
        **{k: v for k, v in (detail or {}).items() if k != "reset_at"},
        "reset_at": reset_at.isoformat() if reset_at else None,
    }
    if task_id is None or attempt is None:
        # The internal orchestrator's engine: no task to put the event on.
        await record(
            tx, f"agent:{agent_id}", "agent", agent_id, "account.failover", data
        )
    else:
        await record(tx, f"agent:{agent_id}", "task", task_id, "account.failover", data)
    if to_id is not None and task_id is not None and attempt is not None:
        # a switch happened (model observability 3.4)
        await modeltrace.record_account_switch(
            tx, agent_id, task_id, attempt, from_id, to_id, reason
        )
    log.info(
        "account_failover %s",
        json.dumps({"event": "account_failover", **data}),
        extra={"event": "account_failover", **data},
    )


async def release(
    tx: Tx, agent_id: str, reason: str, role: LeaseRole | None = None
) -> None:
    """End the agent's active leases: one role, or all of them. A freed slot wakes
    as many quota-waiting tasks as can now be served (`tasks.wake_waiting`), except
    when the lease is only being `replaced` by a new one in the same call."""
    cur = await tx.conn.execute(
        "UPDATE account_leases SET released_at = ?, release_reason = ?"
        " WHERE agent_id = ? AND released_at IS NULL AND (? IS NULL OR role = ?)",
        (ts(tx.now), reason, agent_id, role, role),
    )
    if cur.rowcount and reason != "replaced":
        await tasks.wake_waiting(tx)


async def earliest_reset(
    tx: Tx, role: LeaseRole, runtime_providers: list[str] | None
) -> datetime | None:
    if role == "engine" and runtime_providers is None:
        return (await engine_pool(tx.conn, None)).next_reset
    async with tx.conn.execute(
        "SELECT provider, config, exhausted_until FROM accounts"
        " WHERE state = 'exhausted' AND exhausted_until IS NOT NULL"
    ) as cur:
        rows = await cur.fetchall()
    marks = [
        datetime.fromisoformat(r["exhausted_until"])
        for r in rows
        if role_accepts(role, r["provider"], runtime_providers) and _serves(r, role)
    ]
    return min(marks, default=None)


def _reset_detail(
    until: datetime | None,
    status: str | None,
    text: str | None,
    source: str | None,
    code: str | None,
) -> dict[str, Any]:
    """The provenance of a report: why it counts, and whether its reset time is the
    provider's (`stated`), unplaceable (`ambiguous`) or missing (`absent`)."""
    return {
        "reason_code": code or "quota_exhausted",
        "reset_status": status or ("stated" if until else "absent"),
        "reset_text": sanitize_notice(text, 120) if text else None,
        "source": source or "notice",
    }


def _hit_detail(hit: QuotaHit, source: str) -> dict[str, Any]:
    return _reset_detail(hit.until, hit.reset_status, hit.reset_text, source, hit.code)


async def recover(tx: Tx) -> list[str]:
    """Exhausted accounts past their reset become available; waiting tasks resume
    and in-place quota pauses on those accounts wake with a resume steer."""
    from argus_api.tasks import pause as task_pause

    async with tx.conn.execute(
        "SELECT id FROM accounts WHERE state = 'exhausted' AND exhausted_until <= ?",
        (ts(tx.now),),
    ) as cur:
        ids = [r["id"] for r in await cur.fetchall()]
    for account_id in ids:
        await tx.conn.execute(
            "UPDATE accounts SET state = 'available', exhausted_until = NULL,"
            " updated_at = ? WHERE id = ?",
            (ts(tx.now), account_id),
        )
        await record(tx, "system", "account", account_id, "account.available")
        await task_pause.clear_quota_pauses(tx, account_id)
    # A passed check or an accepted run lifts the login block by itself; its notice
    # is moot then.
    async with tx.conn.execute(
        "SELECT DISTINCT d.subject_id FROM decisions d JOIN accounts a"  # noqa: S608
        " ON a.id = d.subject_id WHERE d.state = 'open' AND d.subject_type = 'account'"
        f" AND ({LEASE_BLOCK_SQL}) IS NULL"
    ) as cur:
        moot = [r["subject_id"] for r in await cur.fetchall()]
    for account_id in moot:
        await decision_store.cancel_open(tx, "account", account_id)
    if ids or moot:
        await release_waiting_tasks(tx)
    return ids


async def sync_local_health(
    tx: Tx, health: Mapping[str, tuple[bool | None, str]]
) -> list[str]:
    """Each local account's own probe is its only availability signal (they have
    no quota and no credential to lose; local harness spec, "Health per account"):
    `health` maps an account id to (healthy, reason). An unhealthy one is disabled
    with its reason; a healthy one brings back exactly an account Argus disabled
    for a health reason. Not probed (`None`, or absent) changes nothing. The probes
    ran before the transaction: no network call happens in here."""
    if not health:
        return []
    async with tx.conn.execute(
        "SELECT id, state, auto_disabled, disabled_reason FROM accounts"
        " WHERE provider = ?",
        (LOCAL_PROVIDER,),
    ) as cur:
        rows = list(await cur.fetchall())
    changed: list[str] = []
    woke = False
    for row in rows:
        healthy, reason = health.get(row["id"], (None, ""))
        if healthy is None:
            continue
        ours = row["auto_disabled"] and (row["disabled_reason"] or "").startswith(
            HEALTH_REASONS
        )
        if not healthy and row["state"] != "disabled":
            await _disable(tx, row["id"], reason[:500])
            changed.append(row["id"])
        elif not healthy and ours and row["disabled_reason"] != reason[:500]:
            # Still down, for another reason: keep the reason current, no event.
            await tx.conn.execute(
                "UPDATE accounts SET disabled_reason = ? WHERE id = ?",
                (reason[:500], row["id"]),
            )
        elif healthy and row["state"] == "disabled" and ours:
            await tx.conn.execute(
                "UPDATE accounts SET state = 'available', disabled_reason = NULL,"
                " auto_disabled = 0, updated_at = ? WHERE id = ?",
                (ts(tx.now), row["id"]),
            )
            await record(tx, "system", "account", row["id"], "account.available")
            changed.append(row["id"])
            woke = True
    if woke:
        await release_waiting_tasks(tx)
    return changed


async def release_waiting_tasks(tx: Tx) -> list[str]:
    """Unblock tasks waiting for quota (`awaiting_quota`, or the older `no_account`)
    when an account becomes usable: as many as the accounts can serve now, highest
    priority first (`tasks.wake_waiting`). Also wake in-place quota pauses whose
    `pause_account_id` is available again. Whichever agent claims one leases
    afresh; one that still finds nothing parks it again without spending an
    attempt."""
    from argus_api.tasks import pause as task_pause

    async with tx.conn.execute(
        "SELECT DISTINCT t.pause_account_id FROM tasks t"
        " JOIN accounts a ON a.id = t.pause_account_id"
        " WHERE t.state = 'claimed' AND t.pause_reason = 'quota'"
        " AND a.state = 'available' ORDER BY t.pause_account_id"
    ) as cur:
        for row in await cur.fetchall():
            await task_pause.clear_quota_pauses(tx, row[0])
    return await tasks.wake_waiting(tx)


# -- usage and credentials -----------------------------------------------------------------


async def record_usage(
    tx: Tx, account_id: str, agent_id: str, report: UsageReport
) -> None:
    """One engine run on an account the agent holds (account usage 3.2 / 3.10)."""
    await _row(tx.conn, account_id)
    if await _lease_on(tx.conn, agent_id, account_id) is None:
        raise ForbiddenError("only an agent holding a lease may report its usage")
    attempt = await usage.resolve_attempt(
        tx.conn, agent_id, report.task_id, report.attempt
    )
    fields = report.model_dump(exclude={"task_id", "rate_limits", "attempt"})
    await usage.insert_usage(
        tx,
        account_id,
        agent_id,
        report.task_id,
        attempt=attempt,
        **fields,
    )
    await task_cost.after_usage(tx, report.task_id)
    if report.rate_limits:
        await usage.upsert_quota(
            tx, account_id, report.rate_limits, "reported", f"agent:{agent_id}"
        )


async def record_provisional_usage(
    tx: Tx, account_id: str, agent_id: str, report: ProvisionalUsageReport
) -> None:
    """A running executor's usage so far (task cost 3.8), from the claim's holder."""
    await _row(tx.conn, account_id)
    if await _lease_on(tx.conn, agent_id, account_id) is None:
        raise ForbiddenError("only an agent holding a lease may report its usage")
    await tasks.check_lease(tx, report.task_id, report.attempt, agent_id)
    if await usage.upsert_provisional(tx, account_id, agent_id, report):
        await task_cost.after_usage(tx, report.task_id)


async def secret_name_for_update(
    conn: aiosqlite.Connection, account_id: str, agent_id: str | None
) -> str:
    """The secret an agent (holding a lease on this account) or an admin
    (`agent_id=None`) may overwrite, e.g. with refreshed OAuth tokens."""
    row = await _row(conn, account_id)
    if agent_id is not None and await _lease_on(conn, agent_id, account_id) is None:
        raise ForbiddenError("only the agent holding a lease may update its credential")
    name = ref_name(row["secret_ref"])
    if name is None:
        raise ConflictError(f"account {account_id} has no writable secret reference")
    return name


async def credential_renewed(
    tx: Tx, account_id: str, kind: str, mode: str, actor: str
) -> None:
    """The account's credential was replaced by an admin. Name, priority, leases,
    labels and enabled/disabled state stay; the derived kind follows the new
    credential. The event names the credential's type, never a value."""
    row = await _row(tx.conn, account_id)
    await tx.conn.execute(
        "UPDATE accounts SET kind = ?, updated_at = ? WHERE id = ?",
        (kind, ts(tx.now), account_id),
    )
    # The old credential's probe outcome says nothing about the new one.
    await tx.conn.execute(
        "DELETE FROM account_quota_probe WHERE account_id = ?", (account_id,)
    )
    await record(
        tx,
        actor,
        "account",
        account_id,
        "account.credential_renewed",
        {"mode": mode, "kind_changed": row["kind"] != kind},
    )
    # A new credential ends a login block (the event is what clears it).
    await decision_store.cancel_open(tx, "account", account_id)
    await release_waiting_tasks(tx)


async def disable_for_write_failure(tx: Tx, account_id: str, error: str) -> None:
    """A refreshed credential that cannot be persisted must not be silently kept."""
    await _disable(tx, account_id, f"credential write failed: {error}", auto=False)


# -- internals -----------------------------------------------------------------------------


async def _prefer_local(tx: Tx, task_id: str, role: LeaseRole) -> bool:
    """Does this task rank the local model first? Only a trivial task, only for the
    engine role (task complexity spec 3); never a restriction, just the order."""
    return role == "engine" and await tasks.prefers_local(tx.conn, task_id)


class _Scope(NamedTuple):
    """Where a task's lease may land: `providers` (None: any the runtime applies), the
    one `account` (a harness account pin) and the pin `choice` behind them."""

    providers: list[str] | None
    account: str | None
    choice: EngineChoice | None


async def _scope(
    tx: Tx,
    task_id: str,
    role: LeaseRole,
    runtime_providers: list[str] | None,
    agent_id: str,
) -> _Scope:
    """`runtime_providers` cut down for the task: for the engine role the effective
    set `tasks.engine_choice` decides (stored `account_providers`, narrowed to a
    usable pinned harness provider or account: a preference, task models spec
    3.2-3.4), for the executor role its pinned executor's provider; the restriction
    only narrows, never widens. An empty result means no account is eligible."""
    choice = None
    account = None
    if role == "engine":
        row = await tasks.task_row(tx.conn, task_id)
        choice = await tasks.engine_choice_for(
            tx.conn, tx.now, row, agent_id, runtime_providers
        )
        restriction, account = choice.providers, choice.account
    elif role == "executor" and (p := await tasks.executor_provider(tx.conn, task_id)):
        restriction = [p]
    else:
        restriction = None
    if runtime_providers is None or restriction is None:
        return _Scope(runtime_providers, account, choice)
    return _Scope([p for p in runtime_providers if p in restriction], account, choice)


def _only(rows: list[aiosqlite.Row], account_id: str | None) -> list[aiosqlite.Row]:
    """The ranked candidates cut down to the pinned account, when there is one."""
    return rows if account_id is None else [r for r in rows if r["id"] == account_id]


async def _note_switch(
    tx: Tx, agent_id: str, task_id: str, attempt: int, scope: _Scope, leased: Any
) -> None:
    """Record the fallback when the lease landed away from an unusable pin."""
    if scope.choice is not None and scope.choice.reason:
        await tasks.record_model_switch(
            tx,
            task_id,
            attempt,
            agent_id,
            scope.choice.reason,
            {
                "id": leased["id"],
                "name": leased["name"],
                "provider": leased["provider"],
            },
        )


async def _try_lease(
    tx: Tx,
    agent_id: str,
    store: SecretStore,
    role: LeaseRole,
    runtime_providers: list[str] | None,
    *,
    reuse_held: bool = False,
    prefer_local: bool = False,
    only_account: str | None = None,
    exclude: Collection[str] = (),
    kinds: Sequence[str] | None = None,
    runtime: str = "worker",
    local_served_models: Mapping[str, tuple[str, ...] | None] | None = None,
    prefer: "OrchestratorPreference | None" = None,
    fallback_to_engine: bool = False,
) -> AccountLease | None:
    """The best usable account for `role` across every provider: cloud before the
    local model (the reverse with `prefer_local`, whose fallback is the cloud in this
    same call), then priority, the least leased, and provider/name/id so ties are
    deterministic. Skips
    disabled, still-exhausted, full (`max_leases`) and credential-less accounts.

    With `reuse_held` (executor role), an account the agent already holds as its
    engine stays a candidate even at `max_leases`, and winning returns that
    engine lease as is (no second row, no extra slot).

    With `only_account` (a task's harness account pin, task models spec 3.4) that
    account is the only candidate: when it cannot serve, nothing is leased. `exclude`
    removes accounts a caller already rejected, so it can ask for the next best."""
    reuse = reuse_held and role == "executor"
    candidates = await _ranked(
        tx,
        agent_id,
        role,
        runtime_providers,
        reuse=reuse,
        prefer_local=prefer_local,
        kinds=kinds,
        fallback_to_engine=fallback_to_engine,
    )
    candidates = [r for r in _only(candidates, only_account) if r["id"] not in exclude]
    for row in candidates:
        name = ref_name(row["secret_ref"])
        credential = store.get(name) if name else None
        if credential is None:
            await _disable(tx, row["id"], f"secret not found: {row['secret_ref']}")
            continue
        if not _local_model_eligible(
            row,
            credential,
            runtime=runtime,
            local_served_models=local_served_models,
            prefer=prefer,
        ):
            continue
        if reuse and row["mine"] is not None:
            return AccountLease(
                lease_id=row["mine"],
                account_id=row["id"],
                name=row["name"],
                provider=row["provider"],
                kind=row["kind"],
                role="engine",
                credential=credential,
                settings=_settings(row, "engine", credential),
            )
        if row["state"] == "exhausted":  # reset time passed; recover() has not run yet
            await tx.conn.execute(
                "UPDATE accounts SET state = 'available', exhausted_until = NULL,"
                " updated_at = ? WHERE id = ?",
                (ts(tx.now), row["id"]),
            )
        lease_id = str(uuid4())
        await tx.conn.execute(
            "INSERT INTO account_leases (id, account_id, agent_id, providers, leased_at,"
            " role) VALUES (?, ?, ?, ?, ?, ?)",
            (
                lease_id,
                row["id"],
                agent_id,
                json.dumps(runtime_providers or []),
                ts(tx.now),
                role,
            ),
        )
        await record(
            tx,
            f"agent:{agent_id}",
            "account",
            row["id"],
            "account.leased",
            {"agent_id": agent_id, "role": role},
        )
        return AccountLease(
            lease_id=lease_id,
            account_id=row["id"],
            name=row["name"],
            provider=row["provider"],
            kind=row["kind"],
            role=role,
            credential=credential,
            settings=_settings(
                row, role, credential, fallback_to_engine=fallback_to_engine
            ),
        )
    return None


def _local_model_eligible(
    row: aiosqlite.Row,
    credential: dict[str, Any],
    *,
    runtime: str,
    local_served_models: Mapping[str, tuple[str, ...] | None] | None,
    prefer: "OrchestratorPreference | None" = None,
) -> bool:
    """Unknown discovery preserves the previous selection behavior; known model
    lists must contain the model this runtime will actually receive."""
    if row["provider"] != LOCAL_PROVIDER:
        return True
    if local_served_models is None or row["id"] not in local_served_models:
        return True
    served = local_served_models[row["id"]]
    if served is None:
        return True
    if not served:
        return False
    model = credential.get("model")
    if runtime == "api" and prefer and prefer.provider == LOCAL_PROVIDER:
        model = prefer.model or model
    return model in served if isinstance(model, str) and model else True


def _serves(
    row: aiosqlite.Row, role: LeaseRole, *, fallback_to_engine: bool = False
) -> bool:
    """A custom account with no model for `role` cannot serve it (only that role),
    unless `fallback_to_engine` is enabled (the `dsh` executor route)."""
    config = CustomConfig.model_validate_json(row["config"]) if row["config"] else None
    return serves_role(
        row["provider"], config, role, fallback_to_engine=fallback_to_engine
    )


def _settings(
    row: aiosqlite.Row,
    role: LeaseRole,
    credential: dict | None = None,
    *,
    fallback_to_engine: bool = False,
) -> LeaseSettings | None:
    """Where and how to call a custom or local account, for the role it is leased in."""
    if row["provider"] == CUSTOM_PROVIDER and row["config"]:
        return lease_settings(
            CustomConfig.model_validate_json(row["config"]),
            role,
            fallback_to_engine=fallback_to_engine,
        )
    if row["provider"] == LOCAL_PROVIDER and credential is not None:
        return local_lease_settings(credential)
    return None


async def _ranked(
    tx: Tx,
    agent_id: str,
    role: LeaseRole,
    runtime_providers: list[str] | None,
    *,
    reuse: bool = False,
    prefer_local: bool = False,
    kinds: Sequence[str] | None = None,
    fallback_to_engine: bool = False,
) -> list[aiosqlite.Row]:
    """The usable accounts for `role` in lease order (cloud before the local
    model, or the reverse with `prefer_local`, then priority, least leased, then provider/name/id). An exhausted
    account past its reset is usable."""
    async with tx.conn.execute(
        "SELECT a.*, (SELECT count(*) FROM account_leases l WHERE l.account_id = a.id"  # noqa: S608
        "  AND l.released_at IS NULL) AS active,"
        " (SELECT id FROM account_leases l WHERE l.account_id = a.id"
        "  AND l.agent_id = ? AND l.role = 'engine' AND l.released_at IS NULL) AS mine"
        " FROM accounts a WHERE (a.state = 'available'"
        "  OR (a.state = 'exhausted' AND a.exhausted_until <= ?))"
        f" AND {LEASE_BLOCK_SQL} IS NULL",
        (agent_id, ts(tx.now)),
    ) as cur:
        rows = await cur.fetchall()
    return sorted(
        (
            r
            for r in rows
            if role_accepts(role, r["provider"], runtime_providers)
            and _serves(r, role, fallback_to_engine=fallback_to_engine)
            and (kinds is None or r["kind"] in kinds)
            and (
                (reuse and r["mine"] is not None)
                or r["max_leases"] is None
                or r["active"] < r["max_leases"]
            )
        ),
        key=lambda r: (
            fallback_tier(r["provider"], prefer_local=prefer_local),
            -r["priority"],
            r["active"],
            r["provider"],
            r["name"],
            r["id"],
        ),
    )


async def _disable(tx: Tx, account_id: str, reason: str, *, auto: bool = True) -> None:
    await tx.conn.execute(
        "UPDATE accounts SET state = 'disabled', disabled_reason = ?, exhausted_until = NULL,"
        " auto_disabled = ?, updated_at = ? WHERE id = ?",
        (reason, int(auto), ts(tx.now), account_id),
    )
    await record(
        tx, "system", "account", account_id, "account.disabled", {"reason": reason}
    )


async def _lease_on(
    conn: aiosqlite.Connection,
    agent_id: str,
    account_id: str,
    role: LeaseRole | None = None,
) -> aiosqlite.Row | None:
    """The agent's active lease on this account (of `role`, or any role)."""
    async with conn.execute(
        "SELECT * FROM account_leases WHERE agent_id = ? AND account_id = ?"
        " AND released_at IS NULL AND (? IS NULL OR role = ?)",
        (agent_id, account_id, role, role),
    ) as cur:
        return await cur.fetchone()


async def _row(conn: aiosqlite.Connection, account_id: str) -> aiosqlite.Row:
    async with conn.execute(
        "SELECT * FROM accounts WHERE id = ?", (account_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"account not found: {account_id}")
    return row


_USAGE = (
    "coalesce(sum(u.input_tokens), 0), coalesce(sum(u.output_tokens), 0),"
    " coalesce(sum(u.cached_input_tokens), 0), coalesce(sum(u.cost_usd), 0.0),"
    " count(*), coalesce(sum(u.measurement = 'not_reported'), 0),"
    " coalesce(sum(u.measurement = 'measured'), 0)"
)


def _usage_sql(since: str) -> str:
    """Totals, plus unmeasured reasons and runs by role, of the account's rows
    (`since` is "" or a `u.at > :since` filter). Constant fragments only."""
    where = f" AND u.at > {since}" if since else ""
    grouped = (
        "(SELECT json_group_object(k, n) FROM (SELECT coalesce(u.{col}, 'unknown')"  # noqa: S608
        " AS k, count(*) AS n FROM account_usage u WHERE u.account_id = a.id{more}"
        + where
        + " GROUP BY k))"
    )
    return (
        "(SELECT json_array("  # noqa: S608
        + _USAGE
        + ", "
        + grouped.format(
            col="unmeasured_reason", more=" AND u.measurement = 'not_reported'"
        )
        + ", "
        + grouped.format(col="role", more="")
        + ") FROM account_usage u WHERE u.account_id = a.id"
        + where
        + ")"
    )


# Auth-health evidence (account-usage.spec.md 3.5), correlated on `a.id`; each is one
# seek on its partial index from migration 0060.
LAST_ACCEPTED_SQL = (
    "(SELECT max(u.at) FROM account_usage u WHERE u.account_id = a.id"
    " AND u.measurement = 'measured' AND u.output_tokens > 0)"
)
LAST_REJECTED_SQL = (
    "(SELECT max(e.at) FROM events e WHERE e.subject_type = 'account'"
    " AND e.subject_id = a.id AND e.kind = 'account.auth_rejected')"
)

_SELECT = (  # constant fragments only
    "SELECT a.*,"  # noqa: S608
    " (SELECT count(*) FROM account_leases l WHERE l.account_id = a.id"
    "  AND l.released_at IS NULL) AS active_leases,"
    " " + _usage_sql(":since") + " AS usage_24h,"
    " " + _usage_sql("") + " AS usage_total,"
    " (SELECT json_group_array(json_object('window', q.window,"
    "  'window_minutes', q.window_minutes, 'used_percent', q.used_percent,"
    "  'resets_at', q.resets_at, 'exhausted_until', q.exhausted_until,"
    "  'observed_at', q.observed_at, 'source', q.source))"
    "  FROM (SELECT * FROM account_quota WHERE account_id = a.id"
    "   ORDER BY window_minutes IS NULL, window_minutes, window) q) AS quota,"
    " " + LAST_ACCEPTED_SQL + " AS last_accepted_at,"
    " " + LAST_REJECTED_SQL + " AS last_rejected_at,"
    " " + LEASE_BLOCK_SQL + " AS lease_block"
    " FROM accounts a"
)


def _counts(raw: dict | str | None) -> dict[str, int]:
    # A JSON object that crossed a subquery boundary comes back as text.
    return (json.loads(raw) if isinstance(raw, str) else raw) or {}


def _usage(raw: str) -> Usage:
    i, o, cached, cost, runs, unmeasured, measured, reasons, roles = json.loads(raw)
    return Usage(
        input_tokens=i,
        output_tokens=o,
        cached_input_tokens=cached,
        cost_usd=cost,
        runs=runs,
        unmeasured_runs=unmeasured,
        measured_runs=measured,
        unmeasured_reasons=_counts(reasons),
        runs_by_role=_counts(roles),
    )


async def _to_account(
    conn: aiosqlite.Connection, row: aiosqlite.Row, now: datetime
) -> Account:
    data = dict(row)
    data["labels"] = json.loads(data["labels"])
    data["usage_24h"] = _usage(data["usage_24h"])
    data["usage_total"] = _usage(data["usage_total"])
    data["quota"] = json.loads(data["quota"])
    data["credit"] = await usage.get_credit(conn, data["id"], data["provider"])
    data["quota_status"] = await usage.quota_status(
        conn, data, [QuotaWindow.model_validate(q) for q in data["quota"]], now
    )
    data["token_limits"] = (
        json.loads(data["token_limits"]) if data["token_limits"] else None
    )
    data["config"] = json.loads(data["config"]) if data["config"] else None
    data["admin_key"] = (
        ("present" if data.get("admin_secret_ref") else "missing")
        if is_cursor_key_account(data["provider"], data["kind"])
        else None
    )
    for key in ("last_accepted_at", "last_rejected_at"):
        raw = data.get(key)
        data[key] = datetime.fromisoformat(raw) if raw else None
    return Account.model_validate(data)
