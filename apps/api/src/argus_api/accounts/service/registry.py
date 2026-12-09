"""Account CRUD, credentials, admin keys, usage recording, recovery, and local health."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import aiosqlite
from argus_core import claude_auth
from argus_core.accounts import (
    LOCAL_PROVIDER,
    REPOSITORY_PROVIDERS,
    Account,
    AccountCreate,
    AccountUpdate,
    CredentialState,
    ProvisionalUsageReport,
    UsageReport,
)
from argus_core.custom_accounts import (
    PROVIDER as CUSTOM_PROVIDER,
)

from argus_api.accounts import usage
from argus_api.accounts.eligibility import LEASE_BLOCK_SQL
from argus_api.accounts.local_health import HEALTH_REASONS
from argus_api.accounts.service._store import (
    _SELECT,
    _disable,
    _lease_on,
    _row,
    _to_account,
    is_cursor_key_account,
    release_waiting_tasks,
)
from argus_api.db import Tx, ts
from argus_api.decisions import store as decision_store
from argus_api.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationFailedError,
)
from argus_api.events import record
from argus_api.secrets import SecretStore, ref_name
from argus_api.tasks import cost as task_cost
from argus_api.tasks import service as tasks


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
