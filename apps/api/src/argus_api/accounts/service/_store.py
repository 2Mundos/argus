"""Shared constants, errors, row helpers, lease release, and account SQL projections."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

import aiosqlite
from argus_core.accounts import (
    Account,
    LeaseRole,
    QuotaWindow,
    Usage,
)
from argus_core.custom_accounts import CustomConfig

from argus_api.accounts import usage
from argus_api.accounts.eligibility import LEASE_BLOCK_SQL
from argus_api.db import Tx, ts
from argus_api.errors import (
    ConflictError,
    NotFoundError,
)
from argus_api.events import record
from argus_api.tasks import service as tasks

log = logging.getLogger("argus_api.accounts.service")

DEFAULT_COOLDOWN = timedelta(hours=1)

LEASE_RELEASED = "account.lease_released"  # only for proxy leases
NO_ACCOUNT = "no_account"  # the lease error code; tasks wait as `awaiting_quota`


class NoAccountError(ConflictError):
    code = NO_ACCOUNT


def is_cursor_key_account(provider: str, kind: str) -> bool:
    return provider == "cursor" and kind == "api_key"


async def release_repository_leases(
    tx: Tx,
    agent_id: str,
    reason: str,
    actor: str | None = None,
) -> None:
    """End any active proxy-delivered repository lease held by `agent_id` and emit
    `account.lease_released` so the credential proxy evicts it at commit."""
    async with tx.conn.execute(
        "SELECT id, integration_id FROM repository_leases"
        " WHERE agent_id = ? AND released_at IS NULL",
        (agent_id,),
    ) as found:
        rows = list(await found.fetchall())
    if not rows:
        return
    await tx.conn.execute(
        "UPDATE repository_leases SET released_at = ?, release_reason = ?"
        " WHERE agent_id = ? AND released_at IS NULL",
        (ts(tx.now), reason, agent_id),
    )
    who = actor or f"agent:{agent_id}"
    for row in rows:
        await record(
            tx,
            who,
            "integration",
            row["integration_id"],
            LEASE_RELEASED,
            {"lease_id": row["id"], "agent_id": agent_id, "reason": reason},
        )


async def release(
    tx: Tx,
    agent_id: str,
    reason: str,
    role: LeaseRole | None = None,
    *,
    proxy_only: bool = False,
) -> None:
    """End the agent's active leases: one role, or all of them (`proxy_only`: just
    the credential-proxy ones, whose token must die with the task). A freed slot wakes
    as many quota-waiting tasks as can now be served (`tasks.wake_waiting`), except
    when the lease is only being `replaced` by a new one in the same call."""
    async with tx.conn.execute(
        "SELECT id, account_id FROM account_leases WHERE agent_id = ? AND proxy = 1"
        " AND released_at IS NULL AND (? IS NULL OR role = ?)",
        (agent_id, role, role),
    ) as found:
        proxied = await found.fetchall()
    cur = await tx.conn.execute(
        "UPDATE account_leases SET released_at = ?, release_reason = ?"
        " WHERE agent_id = ? AND released_at IS NULL AND (? IS NULL OR role = ?)"
        " AND (? = 0 OR proxy = 1)",
        (ts(tx.now), reason, agent_id, role, role, int(proxy_only)),
    )
    # The credential proxy evicts on this event (it names the lease), so a token
    # stops working as the release commits.
    for row in proxied:
        await record(
            tx,
            f"agent:{agent_id}",
            "account",
            row["account_id"],
            LEASE_RELEASED,
            {"lease_id": row["id"], "agent_id": agent_id, "reason": reason},
        )
    if role is None:
        await release_repository_leases(tx, agent_id, reason)
    if cur.rowcount and reason != "replaced":
        await tasks.wake_waiting(tx)


async def note_attempt_account(
    tx: Tx, task_id: str, attempt: int, agent_id: str
) -> None:
    """Record the engine account `agent_id` holds as the one selected for this attempt
    (model observability spec 3.7), in the caller's write transaction. Idempotent per
    lease; a later lease of the same attempt (failover) appends a row. Selection
    evidence only: ids, names and provider; the configured model is the task's pin or
    the custom account's engine model, never a worker report."""
    async with tx.conn.execute(
        "SELECT l.id, l.leased_at, a.id AS account_id, a.name, a.provider, a.config,"
        " (SELECT id FROM task_attempts WHERE task_id = ? AND attempt = ?"
        "  ORDER BY id DESC LIMIT 1) AS task_attempt_id,"
        " (SELECT harness_model FROM tasks WHERE id = ?) AS pin"
        " FROM account_leases l JOIN accounts a ON a.id = l.account_id"
        " WHERE l.agent_id = ? AND l.role = 'engine' AND l.released_at IS NULL",
        (task_id, attempt, task_id, agent_id),
    ) as cur:
        held = await cur.fetchone()
    if held is None or held["task_attempt_id"] is None:
        return
    model = json.loads(held["pin"])["model"] if held["pin"] else None
    if model is None and held["config"]:
        model = CustomConfig.model_validate_json(held["config"]).engine.model
    await tx.conn.execute(
        "INSERT OR IGNORE INTO attempt_accounts (task_id, task_attempt_id, attempt,"
        " lease_id, account_id, account_name, provider, role, configured_model,"
        " leased_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'engine', ?, ?)",
        (
            task_id,
            held["task_attempt_id"],
            attempt,
            held["id"],
            held["account_id"],
            held["name"],
            held["provider"],
            model,
            held["leased_at"],
        ),
    )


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
