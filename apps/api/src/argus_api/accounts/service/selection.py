"""Account ranking, local/custom eligibility, lease scoping, and candidate selection."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple
from uuid import uuid4

import aiosqlite
from argus_core.accounts import (
    LOCAL_PROVIDER,
    AccountLease,
    LeaseRole,
    fallback_tier,
    local_lease_settings,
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
from argus_core.tasks import HarnessModel, ModelId
from pydantic import TypeAdapter

from argus_api.accounts.eligibility import LEASE_BLOCK_SQL, engine_pool
from argus_api.accounts.service._store import _disable
from argus_api.db import Tx, ts
from argus_api.engine_choice import EngineChoice, required_credential
from argus_api.events import record
from argus_api.secrets import SecretStore, ref_name
from argus_api.tasks import service as tasks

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


async def _prefer_local(tx: Tx, task_id: str, role: LeaseRole) -> bool:
    """Does this task rank the local model first? Only a trivial task, only for the
    engine role (task complexity spec 3); never a restriction, just the order."""
    return role == "engine" and await tasks.prefers_local(tx.conn, task_id)


class _Scope(NamedTuple):
    """Where a task's lease may land: `providers` (None: any the runtime applies), the
    one `account` (a harness account pin), the pin `choice` behind them, and the
    credential `kinds` the task accepts (None: any)."""

    providers: list[str] | None
    account: str | None
    choice: EngineChoice | None
    kinds: tuple[str, ...] | None = None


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
    row = await tasks.task_row(tx.conn, task_id)
    required = required_credential(row)
    kinds = None if required is None else (required,)
    if role == "engine":
        choice = await tasks.engine_choice_for(
            tx.conn, tx.now, row, agent_id, runtime_providers
        )
        restriction, account = choice.providers, choice.account
    elif role == "executor" and (p := await tasks.executor_provider(tx.conn, task_id)):
        restriction = [p]
    else:
        restriction = None
    if runtime_providers is None or restriction is None:
        return _Scope(runtime_providers, account, choice, kinds)
    return _Scope(
        [p for p in runtime_providers if p in restriction], account, choice, kinds
    )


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
    prefer: OrchestratorPreference | None = None,
    fallback_to_engine: bool = False,
    proxy: bool = False,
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
    reuse = reuse_held and role == "executor" and not proxy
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
            held = AccountLease(
                lease_id=row["mine"],
                account_id=row["id"],
                name=row["name"],
                provider=row["provider"],
                kind=row["kind"],
                role="engine",
                credential=credential,
                settings=_settings(row, "engine", credential),
            )
            if proxy:
                from argus_api.accounts.service.leasing import (
                    _require_openai_proxy_routing,
                )

                _require_openai_proxy_routing(held, proxy=True)
            return held
        if row["state"] == "exhausted":  # reset time passed; recover() has not run yet
            await tx.conn.execute(
                "UPDATE accounts SET state = 'available', exhausted_until = NULL,"
                " updated_at = ? WHERE id = ?",
                (ts(tx.now), row["id"]),
            )
        lease_id = str(uuid4())
        await tx.conn.execute(
            "INSERT INTO account_leases (id, account_id, agent_id, providers, leased_at,"
            " role, proxy) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                lease_id,
                row["id"],
                agent_id,
                json.dumps(runtime_providers or []),
                ts(tx.now),
                role,
                int(proxy and row["provider"] != LOCAL_PROVIDER),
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
        leased = AccountLease(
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
        if proxy:
            from argus_api.accounts.service.leasing import _require_openai_proxy_routing

            _require_openai_proxy_routing(leased, proxy=True)
        return leased
    return None


def _local_model_eligible(
    row: aiosqlite.Row,
    credential: dict[str, Any],
    *,
    runtime: str,
    local_served_models: Mapping[str, tuple[str, ...] | None] | None,
    prefer: OrchestratorPreference | None = None,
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
