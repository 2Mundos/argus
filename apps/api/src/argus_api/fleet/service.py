"""Pools, scaling, and instance reads (worker lifecycle 3.5)."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite
from argus_core.agents import AgentRuntime
from argus_core.auth import Scope
from argus_core.decisions import Audience, DecisionKind
from argus_core.execution_chains import (
    EXECUTION_CAPABILITIES,
    WORKER_EXECUTION_CAPABILITIES,
)
from argus_core.fleet import (
    REDACTED,
    CapabilityDrift,
    Fact,
    FactSource,
    InspectedInstance,
    Instance,
    InstanceAgent,
    InstanceRuntime,
    Pool,
    PoolInspection,
    PoolPatch,
    PoolUpsert,
    RuntimeKind,
)

from argus_api.accounts import service as accounts
from argus_api.config import Settings
from argus_api.db import Tx, ts
from argus_api.decisions import store as decisions
from argus_api.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationFailedError,
)
from argus_api.events import record
from argus_api.fleet import policy
from argus_api.fleet.runtimes import (
    WORKER_LAUNCH_HOST_ONLY,
    WORKER_LAUNCH_HOST_ONLY_MESSAGE,
)

_CONFIG_FIELDS = (
    "env",
    "cpus",
    "memory_mb",
    "allow_mutable_images",
    "docker",
    "kubernetes",
    "worker",
    "template",
)


def require_not_worker_launch(runtime: str, desired_replicas: int = 1) -> None:
    """Refuse asking `create_worker` to initialize a brand-new `worker` pool
    from scratch; once initialized, the host supervisor reconciles its replicas
    (host-worker-supervisor.spec.md)."""
    if runtime == RuntimeKind.WORKER and desired_replicas > 0:
        raise ConflictError(
            WORKER_LAUNCH_HOST_ONLY_MESSAGE, code=WORKER_LAUNCH_HOST_ONLY
        )


async def get_pool(conn: aiosqlite.Connection, name: str) -> Pool:
    try:
        async with conn.execute(_POOL_SELECT + " WHERE p.name = ?", (name,)) as cur:
            row = await cur.fetchone()
    except sqlite3.OperationalError as exc:
        if "host_supervisors" not in str(exc):
            raise
        async with conn.execute(
            _POOL_SELECT_LEGACY + " WHERE p.name = ?", (name,)
        ) as cur:
            row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"pool not found: {name}")
    return _to_pool(row)


async def list_pools(conn: aiosqlite.Connection) -> list[Pool]:
    try:
        async with conn.execute(_POOL_SELECT + " ORDER BY p.name") as cur:
            return [_to_pool(r) for r in await cur.fetchall()]
    except sqlite3.OperationalError as exc:
        if "host_supervisors" not in str(exc):
            raise
        async with conn.execute(_POOL_SELECT_LEGACY + " ORDER BY p.name") as cur:
            return [_to_pool(r) for r in await cur.fetchall()]


async def upsert_pool(
    tx: Tx,
    name: str,
    body: PoolUpsert,
    actor: str,
    *,
    system: str | None = None,
) -> Pool:
    """Write a pool. `system` is set only on insert (internal orchestrator); an
    existing system pool keeps its marker and refuses a conflicting value."""
    existing = (
        await get_pool(tx.conn, name) if await _pool_exists(tx.conn, name) else None
    )
    if existing is not None and existing.system is not None:
        if system is not None and system != existing.system:
            raise ConflictError(
                f"pool {name!r} is a system pool ({existing.system})",
                code="system_pool",
            )
        system = existing.system
        # System pools: only image may change through the normal upsert path
        # used by patch; desired is set by enable.
    if REDACTED in body.env.values():
        # A redacted read round-tripped would overwrite the real value.
        raise ValidationFailedError(
            "env holds the redaction sentinel; send the real values, or omit"
            " the keys to keep them",
            code="redacted_env",
        )
    config = json.dumps({f: getattr(body, f) for f in _CONFIG_FIELDS}, default=_dump)
    now = ts(tx.now)
    await tx.conn.execute(
        "INSERT INTO pools (name, target, runtime, image, capabilities,"
        " agents_per_instance, desired_replicas, max_replicas, config, system,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (name) DO UPDATE SET target = excluded.target,"
        " runtime = excluded.runtime, image = excluded.image,"
        " capabilities = excluded.capabilities,"
        " agents_per_instance = excluded.agents_per_instance,"
        " desired_replicas = excluded.desired_replicas,"
        " max_replicas = excluded.max_replicas, config = excluded.config,"
        # A memory change gives the pool's sessions a fresh OOM count (failure
        # classes 3.2.1).
        " oom_streak = CASE WHEN json_extract(pools.config, '$.memory_mb')"
        " IS json_extract(excluded.config, '$.memory_mb') THEN pools.oom_streak"
        " ELSE 0 END,"
        " updated_at = excluded.updated_at",
        (
            name,
            body.target,
            body.runtime,
            body.image,
            json.dumps(sorted(set(body.capabilities))),
            body.agents_per_instance,
            body.desired_replicas,
            body.max_replicas,
            config,
            system,
            now,
            now,
        ),
    )
    await record(
        tx, actor, "pool", name, "pool.upserted", {"desired": body.desired_replicas}
    )
    return await get_pool(tx.conn, name)


async def _pool_exists(conn: aiosqlite.Connection, name: str) -> bool:
    async with conn.execute("SELECT 1 FROM pools WHERE name = ?", (name,)) as cur:
        return await cur.fetchone() is not None


def require_not_system(pool: Pool, *, action: str = "change") -> None:
    """Refuse mutating a system-owned pool (internal orchestrator 3.1)."""
    if pool.system is not None:
        raise ConflictError(
            f"cannot {action} system pool {pool.name!r}: it follows the"
            " orchestrator.enabled setting; turn that off to stop it",
            code="system_pool",
        )


def require_not_inprocess(body: PoolUpsert) -> None:
    """Only `orchestrator.apply_enabled` writes an in-process pool
    (builtin-orchestrator spec 3.2)."""
    if body.target == "inprocess" or body.runtime == "builtin":
        raise ValidationFailedError(
            "the in-process target and builtin runtime are for the built-in"
            " orchestrator only; enable it with orchestrator.enabled",
            code="inprocess_system_only",
        )


def redact(pool: Pool) -> Pool:
    """The pool as every response shows it: `env` keys, never values (3.3)."""
    return pool.model_copy(update={"env": dict.fromkeys(pool.env, REDACTED)})


async def patch_pool(
    tx: Tx,
    name: str,
    body: PoolPatch,
    actor: str,
    settings: Settings | None = None,
) -> Pool:
    """Apply a partial update, guarded by the pool's version (3.3)."""
    pool = await get_pool(tx.conn, name)
    if body.expected_version != pool.version:
        raise ConflictError(
            f"pool {name!r} changed since you read it (version {pool.version});"
            " read it again and reapply your change",
            code="stale_version",
            details=[pool.version],
        )
    changes = body.model_dump(exclude_unset=True, exclude={"expected_version", "env"})
    # Built-in orchestrator has no mutable image or pool fields (builtin-orchestrator 3.2).
    if pool.system is not None and (body.env is not None or changes):
        raise ConflictError(
            f"cannot change system pool {pool.name!r}",
            code="system_pool",
        )
    current = PoolUpsert.model_validate(pool.model_dump()).model_dump()
    merged = {**current, **changes}
    if body.env is not None:
        env = dict(pool.env)
        for key, value in body.env.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        merged["env"] = env
    try:
        upsert = PoolUpsert.model_validate(merged)
    except ValueError as exc:  # a consistency rule across fields
        raise ValidationFailedError(str(exc), code="invalid_pool") from exc
    if settings is not None:
        policy.enforce_route_bind(
            upsert, settings, previous=pool.env.get(policy.ROUTE_BIND_ENV)
        )
    await upsert_pool(tx, name, upsert, actor)
    await record(
        tx,
        actor,
        "pool",
        name,
        "pool.patched",
        {"fields": sorted([*changes, *(["env"] if body.env is not None else [])])},
    )
    return await get_pool(tx.conn, name)


async def create_pool(tx: Tx, name: str, body: PoolUpsert, actor: str) -> Pool:
    """Insert a new pool; an existing name is a conflict, never a silent replace,
    so a retried or concurrent create cannot double the workers (worker launch 3)."""
    async with tx.conn.execute("SELECT 1 FROM pools WHERE name = ?", (name,)) as cur:
        if await cur.fetchone() is not None:
            raise ConflictError(
                f"pool {name!r} already exists; launch a worker in it instead",
                code="pool_exists",
            )
    pool = await upsert_pool(tx, name, body, actor)
    await record(
        tx,
        actor,
        "pool",
        name,
        "pool.created",
        {"template": body.template, "desired": body.desired_replicas},
    )
    return pool


async def delete_pool(tx: Tx, name: str, confirm_name: str, actor: str) -> None:
    """Remove a pool and its terminated instance rows (pool-delete 3).
    `confirm_name` must equal the current name. System pools and any still-live
    instance refuse; delete never starts terminations itself."""
    pool = await get_pool(tx.conn, name)
    if confirm_name != pool.name:
        raise ConflictError(
            "confirmation does not match the pool's current name",
            code="name_mismatch",
        )
    require_not_system(pool, action="delete")
    async with tx.conn.execute(
        "SELECT count(*) FROM instances WHERE pool = ? AND state != 'terminated'",
        (name,),
    ) as cur:
        live = (await cur.fetchone() or (0,))[0]
    if live:
        raise ConflictError(
            f"pool {name!r} has {live} live instance(s);"
            " scale to zero and wait until they are terminated, then delete",
            code="pool_in_use",
        )
    await tx.conn.execute("DELETE FROM instances WHERE pool = ?", (name,))
    await tx.conn.execute("DELETE FROM pools WHERE name = ?", (name,))
    await record(tx, actor, "pool", name, "pool.deleted", {"name": name})


async def scale(
    tx: Tx,
    name: str,
    desired: int,
    actor: str,
    scope: Scope,
    *,
    force: bool = False,
) -> tuple[Pool, str | None]:
    """Set desired replicas. Up to max_replicas anyone allowed may do it; above
    it, admins raise the cap along with it, while an orchestrator's request opens a
    `policy` decision for a human instead of failing (3.5, 3.10).
    With `force=True` (admin only, `worker` pools), excess live instances are
    immediately marked `terminating` so the host supervisor sends SIGTERM."""
    if force and scope is not Scope.ADMIN:
        raise ForbiddenError("force scale requires admin scope")
    pool = await get_pool(tx.conn, name)
    require_not_system(pool, action="scale")
    if desired > pool.max_replicas and scope is not Scope.ADMIN:
        decision_id = await decisions.open_decision(
            tx,
            subject_type="pool",
            subject_id=name,
            kind=DecisionKind.POLICY,
            question=(
                f"{actor} asks to scale pool {name!r} to {desired} replicas, above its"
                f" cap of {pool.max_replicas}. Raise the cap and scale?"
            ),
            options=["approve", "reject"],
            audience=Audience.HUMAN,
            requested_by=actor,
            payload={"desired_replicas": desired},
        )
        return pool, decision_id
    await _set_replicas(tx, name, desired, max(desired, pool.max_replicas), actor)
    if force and pool.runtime == RuntimeKind.WORKER:
        await _force_terminate_excess_worker_instances(tx, name, desired, actor)
    return await get_pool(tx.conn, name), None


async def _force_terminate_excess_worker_instances(
    tx: Tx, pool_name: str, desired: int, actor: str
) -> None:
    from argus_api.fleet.host_supervisor import slot_from_ref, slot_index

    async with tx.conn.execute(
        "SELECT id, provider_ref, state FROM instances"
        " WHERE pool = ? AND state IN ('reserved', 'running')"
        " ORDER BY created_at ASC, id",
        (pool_name,),
    ) as cur:
        rows = list(await cur.fetchall())
    excess = len(rows) - desired
    if excess <= 0:
        return
    # Prefer idle first, then highest slot numbers so slot 1 (`native`) stays longest.
    scored: list[tuple[bool, int, str]] = []
    for row in rows:
        async with tx.conn.execute(
            "SELECT 1 FROM tasks t JOIN agents a ON a.id = t.assignee_agent_id"
            " WHERE a.instance_id = ? AND t.state = 'claimed' LIMIT 1",
            (row["id"],),
        ) as cur:
            busy = await cur.fetchone() is not None
        slot = slot_from_ref(row["provider_ref"])
        scored.append((busy, -slot_index(slot), row["id"]))
    scored.sort(key=lambda item: (item[0], item[1]))
    for _, _, instance_id in scored[:excess]:
        await request_termination(tx, instance_id, actor, requeue=True)


def require_launch_precondition(
    expected_desired: int | None, unconditional: bool
) -> None:
    """A launch names exactly one of a compare-and-set value or `unconditional`
    (worker launch 3); checked before anything is probed or written."""
    if expected_desired is None and not unconditional:
        raise ValidationFailedError(
            "a launch needs expected_desired_replicas (the pool's current"
            " desired_replicas) or unconditional=true",
            code="precondition_required",
        )
    if expected_desired is not None and unconditional:
        raise ValidationFailedError(
            "pass expected_desired_replicas or unconditional=true, not both",
            code="precondition_conflict",
        )


async def launch(tx: Tx, name: str, expected_desired: int | None, actor: str) -> Pool:
    """Ask for one more instance (worker launch 3). Only desired state changes;
    the reconciler starts it. Bounded by the cap and, unless unconditional
    (`expected_desired` None), guarded by the caller's view of `desired_replicas`
    so a repeated submit adds one worker."""
    pool = await get_pool(tx.conn, name)
    require_not_system(pool, action="launch")
    if expected_desired is not None and pool.desired_replicas != expected_desired:
        raise ConflictError(
            f"pool {name!r} now wants {pool.desired_replicas} replicas, not"
            f" {expected_desired}: someone else changed it (or this was already"
            " submitted)",
            code="stale_pool",
        )
    desired = pool.desired_replicas + 1
    if desired > pool.max_replicas:
        raise ConflictError(
            f"pool {name!r} is at its cap of {pool.max_replicas} replicas;"
            " scale_pool asks for more",
            code="pool_at_capacity",
        )
    await tx.conn.execute(
        "UPDATE pools SET desired_replicas = ?, updated_at = ? WHERE name = ?",
        (desired, ts(tx.now), name),
    )
    await record(tx, actor, "pool", name, "pool.launch_requested", {"desired": desired})
    return await get_pool(tx.conn, name)


async def apply_scale_decision(
    tx: Tx, name: str, payload: dict[str, Any], approve: bool, actor: str
) -> None:
    if not approve:
        return
    desired = int(payload["desired_replicas"])
    pool = await get_pool(tx.conn, name)
    await _set_replicas(tx, name, desired, max(desired, pool.max_replicas), actor)


async def _set_replicas(tx: Tx, name: str, desired: int, cap: int, actor: str) -> None:
    await tx.conn.execute(
        "UPDATE pools SET desired_replicas = ?, max_replicas = ?, updated_at = ?"
        " WHERE name = ?",
        (desired, cap, ts(tx.now), name),
    )
    await record(
        tx, actor, "pool", name, "pool.scaled", {"desired": desired, "max": cap}
    )


async def list_instances(
    conn: aiosqlite.Connection,
    pool: str | None = None,
    include_terminated: bool = False,
) -> list[Instance]:
    sql, params = "SELECT * FROM instances WHERE 1 = 1", []
    if pool is not None:
        sql += " AND pool = ?"
        params.append(pool)
    if not include_terminated:
        sql += " AND state != 'terminated'"
    async with conn.execute(sql + " ORDER BY created_at DESC, id", params) as cur:
        rows = await cur.fetchall()
    return [await _to_instance(conn, r) for r in rows]


async def get_instance(conn: aiosqlite.Connection, instance_id: str) -> Instance:
    async with conn.execute(
        "SELECT * FROM instances WHERE id = ?", (instance_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"instance not found: {instance_id}")
    return await _to_instance(conn, row)


async def recycle(
    tx: Tx, instance_id: str, actor: str, *, requeue: bool = False
) -> list[str]:
    """Drain an instance so the reconciler replaces it: it stops only once none
    of its agents holds a claimed task, then a new one starts (3.5). With
    `requeue` the tasks they hold are released now (no failure counted), so it
    stops on the next pass. Returns the released task ids."""
    from argus_api.agents import service as agents
    from argus_api.tasks import service as tasks

    async with tx.conn.execute(
        "SELECT state, draining FROM instances WHERE id = ?", (instance_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"instance not found: {instance_id}")
    if row["state"] != "running":
        raise ConflictError(
            f"instance {instance_id} is {row['state']}; only a running one is recycled",
            code="instance_not_running",
        )
    if not row["draining"]:  # already on its way out: a retry only requeues
        await tx.conn.execute(
            "UPDATE instances SET draining = 1 WHERE id = ?", (instance_id,)
        )
        async with tx.conn.execute(
            "SELECT id FROM agents WHERE instance_id = ? AND state = 'active'",
            (instance_id,),
        ) as cur:
            for agent in await cur.fetchall():
                await agents.drain(tx, agent["id"], actor)
        await record(
            tx,
            actor,
            "instance",
            instance_id,
            "instance.recycling",
            {"requeue": requeue},
        )
    released: list[str] = []
    if requeue:
        async with tx.conn.execute(
            "SELECT id FROM agents WHERE instance_id = ?"
            " AND state IN ('active', 'draining') ORDER BY id",
            (instance_id,),
        ) as cur:
            holders = [a["id"] for a in await cur.fetchall()]
        for agent_id in holders:
            released += await tasks.release_agent_tasks(tx, agent_id, actor, "recycle")
            await accounts.release(tx, agent_id, "task_released")
    return released


async def inspect(conn: aiosqlite.Connection, name: str) -> PoolInspection:
    """The pool and its live instances with what is proven about each one."""
    pool = await get_pool(conn, name)
    inspected = [
        InspectedInstance(**i.model_dump(), runtime=_runtime(pool, i))
        for i in await list_instances(conn, name)
    ]
    return PoolInspection(
        pool=redact(pool),
        instances=inspected,
        capability_drift=await capability_drift(conn),
    )


async def capability_drift(conn: aiosqlite.Connection) -> list[CapabilityDrift]:
    """Providers with an available account but no live pool carrying any of their
    execution capabilities: leases for them are granted and no worker can use them.
    A pool is live when it is wanted (desired replicas) or has a live instance."""
    served = {
        c
        for p in await list_pools(conn)
        if p.desired_replicas > 0 or p.live_instances > 0
        for c in p.capabilities
    }
    async with conn.execute(
        "SELECT provider, name FROM accounts WHERE state = 'available'"
        " ORDER BY provider, name"
    ) as cur:
        available = [(r["provider"], r["name"]) for r in await cur.fetchall()]
    drift: list[CapabilityDrift] = []
    for provider in sorted({p for p, _ in available}):
        ids = sorted(
            c.id
            for c in (*EXECUTION_CAPABILITIES, *WORKER_EXECUTION_CAPABILITIES)
            if c.provider == provider
        )
        if ids and served.isdisjoint(ids):
            names = [n for p, n in available if p == provider]
            drift.append(
                CapabilityDrift(provider=provider, accounts=names, missing=ids)
            )
    return drift


def _runtime(pool: Pool, inst: Instance) -> InstanceRuntime:
    unknown = Fact(value=None, source=FactSource.UNKNOWN)
    active = [a for a in inst.agents if a.state == "active"]
    reporting = sorted(
        (a for a in active if a.runtime is not None),
        key=lambda a: str(a.last_heartbeat_at),
        reverse=True,
    )
    reported: AgentRuntime | None = reporting[0].runtime if reporting else None

    def said(field: str) -> Fact:
        value = getattr(reported, field) if reported is not None else None
        return Fact(value=value, source=FactSource.VALIDATED) if value else unknown

    return InstanceRuntime(
        image=Fact(value=inst.image, source=FactSource.REQUESTED)
        if inst.image
        else Fact(value=pool.image, source=FactSource.CONFIGURED),
        image_digest=Fact(value=inst.image_digest, source=FactSource.STARTED)
        if inst.image_digest
        else unknown,
        worker_version=said("worker_version"),
        capabilities=Fact(
            value=sorted({c for a in active for c in a.capabilities}),
            source=FactSource.VALIDATED,
        )
        if active
        else Fact(value=pool.capabilities, source=FactSource.CONFIGURED),
        engine=said("engine"),
        executor=said("executor"),
        ready=Fact(value=True, source=FactSource.VALIDATED) if active else unknown,
    )


async def request_termination(
    tx: Tx, instance_id: str, actor: str, *, requeue: bool = True
) -> None:
    """Admin kill: the reconciler stops it and confirms before freeing the slot.
    With `requeue` (the default) the tasks its agents hold are released, not
    failed: the operator stopped them, the work did not break (3.5)."""
    from argus_api.fleet.reconciler import begin_terminating

    async with tx.conn.execute(
        "SELECT * FROM instances WHERE id = ?", (instance_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"instance not found: {instance_id}")
    if row["state"] in ("terminating", "terminated"):
        raise ConflictError(f"instance {instance_id} is already {row['state']}")
    await begin_terminating(
        tx,
        row["id"],
        f"terminated by {actor}",
        release="operator_terminate" if requeue else None,
        actor=actor,
    )


_POOL_SELECT_LEGACY = (
    "SELECT p.*, (SELECT count(*) FROM instances i WHERE i.pool = p.name"
    " AND i.state != 'terminated') AS live_instances FROM pools p"
)
_POOL_SELECT = (
    "SELECT p.*, (SELECT count(*) FROM instances i WHERE i.pool = p.name"
    " AND i.state != 'terminated') AS live_instances,"
    " hs.last_heartbeat_at AS supervisor_heartbeat_at"
    " FROM pools p LEFT JOIN host_supervisors hs ON hs.pool = p.name"
)

_SUPERVISOR_STALE_AFTER = timedelta(seconds=30)


def _dump(value: Any) -> Any:
    return value.model_dump() if hasattr(value, "model_dump") else value


def _to_pool(row: aiosqlite.Row) -> Pool:
    data = dict(row)
    data["capabilities"] = json.loads(data["capabilities"])
    data |= json.loads(data.pop("config"))
    data["version"] = row["updated_at"]
    hb_raw = data.pop("supervisor_heartbeat_at", None)
    if data.get("runtime") == "worker":
        if hb_raw:
            hb = datetime.fromisoformat(hb_raw)
            if hb.tzinfo is None:
                hb = hb.replace(tzinfo=UTC)
            data["supervisor_alive"] = (
                datetime.now(UTC) - hb
            ) <= _SUPERVISOR_STALE_AFTER
        else:
            data["supervisor_alive"] = False
    else:
        data["supervisor_alive"] = None
    # Loader tolerance: retired or pre-migration `nanoclaw` pool rows stay readable
    # and deletable without crashing after `RuntimeKind.NANOCLAW` is removed.
    if data.get("runtime") == "nanoclaw":
        data.pop("nanoclaw", None)
        if data.get("system") == "orchestrator":
            data["target"] = "inprocess"
            data["runtime"] = "builtin"
            data["image"] = "builtin"
            data["capabilities"] = []
            data["docker"] = {}
            data["template"] = None
        else:
            data["runtime"] = "plain"
            data["desired_replicas"] = 0
            data["max_replicas"] = 0
            data["capabilities"] = [
                c.replace("nanoclaw:", "worker:", 1)
                if isinstance(c, str) and c.startswith("nanoclaw:")
                else c
                for c in data["capabilities"]
            ]
            if isinstance(data.get("template"), str) and data["template"].startswith(
                "nanoclaw"
            ):
                data["template"] = None
    else:
        data.pop("nanoclaw", None)
    return Pool.model_validate(data)


async def pool_agent_images(conn: aiosqlite.Connection) -> set[str]:
    """The agent images the native worker pools declare now."""
    images: set[str] = set()
    async with conn.execute("SELECT config FROM pools WHERE runtime = 'worker'") as cur:
        for r in await cur.fetchall():
            cfg = json.loads(r["config"])
            section = cfg.get("worker")
            if image := (section or {}).get("agent_image"):
                images.add(image)
    return images


def is_stale(agent_image: str | None, declared: set[str]) -> bool:
    """A host started on an agent image that no pool declares any more (a release
    repointed the pool). Unknown (older rows) is not stale."""
    return agent_image is not None and agent_image not in declared


async def _to_instance(conn: aiosqlite.Connection, row: aiosqlite.Row) -> Instance:
    async with conn.execute(
        "SELECT a.id, a.name, a.state, a.capabilities, a.last_heartbeat_at,"
        " a.runtime, (SELECT count(*) FROM tasks t WHERE"
        " t.state = 'claimed' AND t.assignee_agent_id = a.id) AS claimed_tasks"
        " FROM agents a WHERE a.instance_id = ? ORDER BY a.created_at",
        (row["id"],),
    ) as cur:
        agents = [
            InstanceAgent.model_validate(
                {
                    **dict(a),
                    "capabilities": json.loads(a["capabilities"]),
                    "runtime": json.loads(a["runtime"]) if a["runtime"] else None,
                }
            )
            for a in await cur.fetchall()
        ]
    return Instance.model_validate(
        {
            **dict(row),
            "draining": bool(row["draining"]),
            "agents": agents,
            "stale": row["state"] == "running"
            and is_stale(row["agent_image"], await pool_agent_images(conn)),
        }
    )


def parse_ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None
