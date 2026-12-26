"""Quota exhaustion, auth rejection, task failure failover, and switch tracking."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import aiosqlite
from argus_core.accounts import (
    AuthRejectedReport,
    ExhaustedReport,
    FallbackResult,
    LeaseRole,
    NativeSessionReport,
    quota_exempt,
)
from argus_core.decisions import Audience, DecisionKind
from argus_core.quota import (
    QuotaHit,
    auth_expired_output,
    classify_quota,
    sanitize_notice,
)
from argus_core.tasks import Task

from argus_api.accounts.service._store import (
    DEFAULT_COOLDOWN,
    _lease_on,
    _row,
    log,
    release,
)
from argus_api.accounts.service.selection import (
    _only,
    _prefer_local,
    _ranked,
    _Scope,
    _scope,
    earliest_reset,
)
from argus_api.db import Tx, ts
from argus_api.decisions import store as decision_store
from argus_api.errors import (
    ConflictError,
    NotFoundError,
    ValidationFailedError,
)
from argus_api.events import record
from argus_api.modeltrace import service as modeltrace
from argus_api.secrets import SecretStore
from argus_api.tasks import quota_resume
from argus_api.tasks import service as tasks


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
            kinds=scope.kinds or report.credential_kinds,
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
    """Write `account.auth_rejected` without exhausting or releasing the lease (a
    credential-proxy lease is released: its token must stop working)."""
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
    if held["proxy"]:
        # The credential proxy keeps no lease whose upstream just rejected it; the
        # worker leases again. Other leases stay, as above.
        await release(tx, agent_id, "auth_rejected", report.role)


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
    hit = (
        classify_quota(error, held["provider"], tx.now)
        if held and reason == "provider_failure"
        else None
    )
    pattern = auth_expired_output(error) or (
        "notice" if hit is not None and hit.code == "auth_expired" else None
    )
    if held is not None and pattern:
        await _login_required(
            tx, agent_id, held["id"], task_id, attempt, "stderr", pattern
        )
        if await current(tx.conn, task_id, attempt) is None:
            return await _auth_expired_failover(
                tx, agent_id, task_id, attempt, held, native_session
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
            kinds=scope.kinds,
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
            kinds=scope.kinds,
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
    return await tasks.block(
        tx,
        agent_id,
        task_id,
        attempt,
        tasks.RUNTIME_SWITCH_FAILED,
        note,
        allow_expired=True,
        note="account switch failed; the old runtime did not stop",
    )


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
