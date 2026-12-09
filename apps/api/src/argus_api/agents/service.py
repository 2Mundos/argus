"""Agent registration, heartbeats, draining, and loss (worker lifecycle 3.4)."""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import aiosqlite
from argus_core.agents import (
    LIVE,
    LOST_AFTER_S,
    Agent,
    AgentRegister,
    AgentRuntime,
    AgentState,
    BootstrapTokenCreate,
)
from argus_core.tasks import EXECUTOR_PROVIDERS, HARNESS_PROVIDERS

from argus_api.accounts import service as accounts
from argus_api.agents.tokens import (
    AGENT_PREFIX,
    BOOTSTRAP_PREFIX,
    hash_token,
    new_token,
)
from argus_api.db import Tx, ts
from argus_api.errors import (
    ConflictError,
    NotFoundError,
    UnauthorizedError,
    ValidationFailedError,
)
from argus_api.events import record
from argus_api.tasks import service as tasks
from argus_api.tasks import steers
from argus_api.tasks.service import RejectedLease, RenewedLease
from argus_api.tasks.steers import SteerNotice

log = logging.getLogger(__name__)

_ARCHIVABLE = frozenset({AgentState.LOST, AgentState.GONE})


# -- reads -------------------------------------------------------------------------


async def get_agent(conn: aiosqlite.Connection, agent_id: str) -> Agent:
    async with conn.execute(_SELECT + " WHERE a.id = ?", (agent_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"agent not found: {agent_id}")
    return (await _with_model(conn, [_to_agent(row)]))[0]


async def list_agents(
    conn: aiosqlite.Connection,
    *,
    state: AgentState | None = None,
    archived: bool = False,
) -> list[Agent]:
    where = ["a.archived_at IS NOT NULL" if archived else "a.archived_at IS NULL"]
    params: list[Any] = []
    if state is not None:
        where.append("a.state = ?")
        params.append(state)
    sql = _SELECT + " WHERE " + " AND ".join(where)
    async with conn.execute(sql + " ORDER BY a.created_at DESC, a.id", params) as cur:
        agents = [_to_agent(r) for r in await cur.fetchall()]
    return await _with_model(conn, agents)


async def archive_matching(
    tx: Tx,
    actor: str,
    *,
    states: list[AgentState],
    older_than_days: int,
    limit: int,
    dry_run: bool = False,
) -> int:
    """Archive up to `limit` unarchived agents in `states` (lost/gone only) whose
    `ended_at` is older than `older_than_days`. Writes no event and touches no
    task or lease. With `dry_run` nothing is written; either way the count is of
    rows that match now (oldest `ended_at` first)."""
    del actor  # kept for call-site parity with task archive; no event is written
    if bad := sorted({s.value for s in states if s not in _ARCHIVABLE}):
        raise ValidationFailedError(
            f"only lost and gone agents can be archived, not {', '.join(bad)}",
            code="state_not_archivable",
        )
    cutoff = ts(tx.now - timedelta(days=older_than_days))
    placeholders = ",".join("?" * len(states))
    async with tx.conn.execute(
        f"SELECT id FROM agents WHERE state IN ({placeholders})"  # noqa: S608
        " AND archived_at IS NULL AND ended_at < ?"
        " ORDER BY ended_at ASC, id LIMIT ?",
        [*states, cutoff, limit],
    ) as cur:
        ids = [r["id"] for r in await cur.fetchall()]
    if not dry_run and ids:
        stamp = ts(tx.now)
        await tx.conn.executemany(
            "UPDATE agents SET archived_at = ? WHERE id = ?",
            [(stamp, agent_id) for agent_id in ids],
        )
    return len(ids)


# -- registration --------------------------------------------------------------------


@dataclass(frozen=True)
class IssuedToken:
    token: str
    expires_at: datetime


async def create_bootstrap_token(
    tx: Tx, body: BootstrapTokenCreate, actor: str
) -> IssuedToken:
    token = new_token(BOOTSTRAP_PREFIX)
    expires_at = tx.now + timedelta(seconds=body.ttl_s)
    await tx.conn.execute(
        "INSERT INTO tokens (id, token_hash, kind, role, instance_id, created_by,"
        " created_at, expires_at) VALUES (?, ?, 'bootstrap', ?, ?, ?, ?, ?)",
        (
            str(uuid4()),
            hash_token(token),
            body.role,
            body.instance_id,
            actor,
            ts(tx.now),
            ts(expires_at),
        ),
    )
    return IssuedToken(token, expires_at)


@dataclass(frozen=True)
class Registration:
    agent: Agent
    token: str


async def register(
    tx: Tx, body: AgentRegister, *, token_ttl_s: int = 7 * 24 * 3600
) -> Registration:
    """Redeem a one-time bootstrap token for a new agent identity and token."""
    async with tx.conn.execute(
        "SELECT * FROM tokens WHERE token_hash = ? AND kind = 'bootstrap'",
        (hash_token(body.bootstrap_token),),
    ) as cur:
        boot = await cur.fetchone()
    if (
        boot is None
        or boot["revoked_at"] is not None
        or boot["used_at"] is not None
        or boot["expires_at"] <= ts(tx.now)
    ):
        raise UnauthorizedError("bootstrap token is unknown, used, expired, or revoked")

    agent_id = str(uuid4())
    now = ts(tx.now)
    agent_expires = ts(tx.now + timedelta(seconds=token_ttl_s))
    await tx.conn.execute(
        "INSERT INTO agents (id, name, role, instance_id, capabilities, state,"
        " last_heartbeat_at, created_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
        (
            agent_id,
            body.name or agent_id[:8],
            boot["role"],
            boot["instance_id"],
            json.dumps(sorted(set(body.capabilities))),
            now,
            now,
        ),
    )
    await tx.conn.execute(
        "UPDATE tokens SET used_at = ? WHERE id = ?", (now, boot["id"])
    )
    token = new_token(AGENT_PREFIX)
    await tx.conn.execute(
        "INSERT INTO tokens (id, token_hash, kind, role, agent_id, instance_id,"
        " created_by, created_at, expires_at) VALUES (?, ?, 'agent', ?, ?, ?, ?, ?, ?)",
        (
            str(uuid4()),
            hash_token(token),
            boot["role"],
            agent_id,
            boot["instance_id"],
            f"bootstrap:{boot['id']}",
            now,
            agent_expires,
        ),
    )
    await record(
        tx,
        f"agent:{agent_id}",
        "agent",
        agent_id,
        "agent.registered",
        {"role": boot["role"], "instance_id": boot["instance_id"]},
    )
    return Registration(await get_agent(tx.conn, agent_id), token)


# -- liveness ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Heartbeat:
    state: AgentState
    renewed: list[RenewedLease]
    rejected: list[RejectedLease]
    steers: list[SteerNotice]


async def heartbeat(
    tx: Tx,
    agent_id: str,
    leases: list[tasks.Lease],
    runtime: AgentRuntime | None = None,
    steer_acks: list[str] | None = None,
    *,
    token_ttl_s: int = 7 * 24 * 3600,
) -> Heartbeat:
    """Refresh the agent and renew the leases it lists, in one transaction. A
    reported `runtime` replaces the last one; without it the last one stays.

    Each lease is `(task_id, attempt)`, `(task_id, attempt, activity_at)` or
    `(task_id, attempt, activity_at, observation)`.
    `steer_acks` are steers the worker has injected. Pending steers are returned
    only for leases renewed here (task steering spec 3.4)."""
    state = await _live_state(tx.conn, agent_id)
    await tx.conn.execute(
        "UPDATE agents SET last_heartbeat_at = ?,"
        " runtime = coalesce(?, runtime) WHERE id = ?",
        (
            ts(tx.now),
            runtime.model_dump_json() if runtime is not None else None,
            agent_id,
        ),
    )
    await _slide_agent_token(tx, agent_id, token_ttl_s)
    renewed, rejected = await tasks.renew(tx, agent_id, leases)
    await steers.acknowledge(tx, agent_id, steer_acks or [])
    pending = await steers.pending_for(
        tx, [(item.task_id, item.attempt) for item in renewed]
    )
    return Heartbeat(state, renewed, rejected, pending)


async def _slide_agent_token(tx: Tx, agent_id: str, token_ttl_s: int) -> None:
    """Extend expires_at when less than half the TTL remains (security-hardening)."""
    async with tx.conn.execute(
        "SELECT id, expires_at FROM tokens WHERE agent_id = ? AND kind = 'agent'"
        " AND revoked_at IS NULL",
        (agent_id,),
    ) as cur:
        row = await cur.fetchone()
    if row is None or row["expires_at"] is None:
        return
    expires = datetime.fromisoformat(row["expires_at"])
    remaining = (expires - tx.now).total_seconds()
    if remaining < token_ttl_s / 2:
        await tx.conn.execute(
            "UPDATE tokens SET expires_at = ? WHERE id = ?",
            (ts(tx.now + timedelta(seconds=token_ttl_s)), row["id"]),
        )


async def drain(tx: Tx, agent_id: str, actor: str) -> Agent:
    state = await _live_state(tx.conn, agent_id)
    if state is AgentState.ACTIVE:
        await tx.conn.execute(
            "UPDATE agents SET state = 'draining' WHERE id = ?", (agent_id,)
        )
        await record(tx, actor, "agent", agent_id, "agent.draining")
    return await get_agent(tx.conn, agent_id)


async def leave(tx: Tx, agent_id: str) -> Agent:
    """Clean exit. Any task still held is expired, as if its lease ran out, unless
    the agent was draining: an operator asked it to go, so the task is released
    without counting a failure (3.4)."""
    state = await _live_state(tx.conn, agent_id)
    release = "drain" if state is AgentState.DRAINING else None
    await _end(
        tx, agent_id, AgentState.GONE, "left", f"agent:{agent_id}", release=release
    )
    return await get_agent(tx.conn, agent_id)


async def mark_lost(tx: Tx, failed: list[str] | None = None) -> list[str]:
    """Mark live agents whose heartbeat is older than LOST_AFTER_S as lost.

    Each agent is ended atomically in its own savepoint; with `failed`, one that
    cannot be ended is rolled back alone, logged and appended there (3.4).
    When Argus was down past three reaper passes, the loss event carries
    `detected_late_s` (stall visibility)."""
    cutoff = ts(tx.now - timedelta(seconds=LOST_AFTER_S))
    async with tx.conn.execute(
        "SELECT id, last_heartbeat_at FROM agents"
        " WHERE state IN ('active', 'draining')"
        " AND last_heartbeat_at < ? ORDER BY id",
        (cutoff,),
    ) as cur:
        rows = await cur.fetchall()
    lost: list[str] = []
    for row in rows:
        agent_id = row["id"]
        deadline = datetime.fromisoformat(row["last_heartbeat_at"]) + timedelta(
            seconds=LOST_AFTER_S
        )
        late = int((tx.now - deadline).total_seconds())
        detected_late_s = late if late > tasks.LATE_DETECT_AFTER_S else None
        reason = "heartbeat timeout"
        if detected_late_s is not None:
            mins = max(1, round(detected_late_s / 60))
            reason = (
                f"heartbeat timeout; detected {mins} min late (Argus was not running)"
            )
        try:
            async with tx.savepoint():
                await _end(
                    tx,
                    agent_id,
                    AgentState.LOST,
                    reason,
                    "system",
                    detected_late_s=detected_late_s,
                )
        except Exception:
            if failed is None:
                raise
            log.exception("could not mark agent %s lost", agent_id)
            failed.append(agent_id)
            continue
        lost.append(agent_id)
    return lost


async def end_instance(
    tx: Tx,
    instance_id: str,
    reason: str,
    *,
    release: str | None = None,
    actor: str = "system",
) -> list[str]:
    """An instance is going away: its live agents are lost (tokens revoked) and its
    unused bootstrap tokens revoked, in this transaction. Their tasks are released
    with reason `release`, or `recycle` when the instance was draining (an operator
    ended it, 3.4); otherwise they expire as failures."""
    if release is None:
        async with tx.conn.execute(
            "SELECT draining FROM instances WHERE id = ?", (instance_id,)
        ) as cur:
            row = await cur.fetchone()
        release = "recycle" if row is not None and row["draining"] else None
    async with tx.conn.execute(
        "SELECT id FROM agents WHERE instance_id = ? AND state IN ('active', 'draining')"
        " ORDER BY id",
        (instance_id,),
    ) as cur:
        ids = [r["id"] for r in await cur.fetchall()]
    for agent_id in ids:
        await _end(tx, agent_id, AgentState.LOST, reason, actor, release=release)
    await tx.conn.execute(
        "UPDATE tokens SET revoked_at = ? WHERE revoked_at IS NULL AND kind = 'bootstrap'"
        " AND used_at IS NULL AND instance_id = ?",
        (ts(tx.now), instance_id),
    )
    return ids


async def _end(
    tx: Tx,
    agent_id: str,
    state: AgentState,
    reason: str,
    actor: str,
    *,
    release: str | None = None,
    detected_late_s: int | None = None,
) -> None:
    """End an identity: give up its tasks and revoke its credentials atomically.

    With `release` its tasks are released (no failure counted), else expired.
    Revocation covers the agent's tokens and every unused bootstrap token of its
    instance, so a lost instance can never register a replacement identity.
    """
    async with tx.conn.execute(
        "SELECT instance_id FROM agents WHERE id = ?", (agent_id,)
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    instance_id = row["instance_id"]
    now = ts(tx.now)
    await tx.conn.execute(
        "UPDATE agents SET state = ?, ended_at = ?, end_reason = ? WHERE id = ?",
        (state, now, reason, agent_id),
    )
    await tx.conn.execute(
        "UPDATE tokens SET revoked_at = ? WHERE revoked_at IS NULL AND (agent_id = ?"
        " OR (? IS NOT NULL AND kind = 'bootstrap' AND used_at IS NULL"
        " AND instance_id = ?))",
        (now, agent_id, instance_id, instance_id),
    )
    released = (
        await tasks.release_agent_tasks(tx, agent_id, actor, release) if release else []
    )
    released += await tasks.expire_agent_leases(tx, agent_id)
    await accounts.release(tx, agent_id, state)
    data: dict[str, Any] = {
        "reason": reason,
        "instance_id": instance_id,
        "released_tasks": released,
    }
    if detected_late_s is not None:
        data["detected_late_s"] = detected_late_s
    await record(
        tx,
        actor,
        "agent",
        agent_id,
        f"agent.{state}",
        data,
    )


async def _live_state(conn: aiosqlite.Connection, agent_id: str) -> AgentState:
    async with conn.execute(
        "SELECT state FROM agents WHERE id = ?", (agent_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"agent not found: {agent_id}")
    state = AgentState(row["state"])
    if state not in LIVE:
        raise ConflictError(
            f"agent {agent_id} is {state}; this identity cannot be used again",
            code=f"agent_{state}",
        )
    return state


_SELECT = (
    "SELECT a.*, (SELECT count(*) FROM tasks t WHERE t.state = 'claimed'"
    " AND t.assignee_agent_id = a.id) AS claimed_tasks,"
    " (SELECT min(t.quiet_at) FROM tasks t WHERE t.state = 'claimed'"
    " AND t.assignee_agent_id = a.id AND t.quiet_at IS NOT NULL) AS quiet_since,"
    " (SELECT min(t.paused_at) FROM tasks t WHERE t.state = 'claimed'"
    " AND t.assignee_agent_id = a.id AND t.pause_reason IS NOT NULL) AS paused_since,"
    " (SELECT t.project FROM tasks t WHERE t.state = 'claimed'"
    " AND t.assignee_agent_id = a.id"
    " ORDER BY t.updated_at DESC, t.id LIMIT 1) AS current_project"
    " FROM agents a"
)


async def _with_model(conn: aiosqlite.Connection, agents: list[Agent]) -> list[Agent]:
    """Fill `provider`/`model` from each agent's latest model run, delegate
    layer first (then harness), in one query for the whole list. The model is
    the observed one when reported, else configured, else requested."""
    if not agents:
        return agents
    placeholders = ",".join("?" * len(agents))
    sql = (
        "SELECT agent_id, layer, engine, executor, provider,"  # noqa: S608
        " requested_model, configured_model, observed_model FROM ("
        " SELECT e.*, ROW_NUMBER() OVER (PARTITION BY e.agent_id, e.layer"
        " ORDER BY coalesce(e.started_at, e.recorded_at) DESC, e.rowid DESC) AS rn"
        f" FROM model_executions e WHERE e.agent_id IN ({placeholders}))"
        " WHERE rn = 1"
    )
    async with conn.execute(sql, [a.id for a in agents]) as cur:
        latest: dict[str, dict[str, aiosqlite.Row]] = {}
        for row in await cur.fetchall():
            latest.setdefault(row["agent_id"], {})[row["layer"]] = row
    for agent in agents:
        layers = latest.get(agent.id, {})
        for layer in ("delegate", "harness"):
            row = layers.get(layer)
            if row is None:
                continue
            model = (
                row["observed_model"]
                or row["configured_model"]
                or row["requested_model"]
            )
            provider = row["provider"]
            if provider is None:
                if layer == "delegate" and row["executor"] in EXECUTOR_PROVIDERS:
                    provider = EXECUTOR_PROVIDERS[row["executor"]]
                elif layer == "harness" and row["engine"] in HARNESS_PROVIDERS:
                    provider = HARNESS_PROVIDERS[row["engine"]]
            if model is None and provider is None:
                continue
            agent.provider = provider
            agent.model = model
            agent.model_observed = row["observed_model"] is not None
            break
    return agents


def _to_agent(row: aiosqlite.Row) -> Agent:
    data: dict[str, Any] = dict(row)
    data["capabilities"] = json.loads(data["capabilities"])
    data["runtime"] = json.loads(data["runtime"]) if data.get("runtime") else None
    return Agent.model_validate(data)
