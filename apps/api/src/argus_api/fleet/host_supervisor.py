"""Host-side worker supervisor state and reconciliation sync
(host-worker-supervisor.spec.md 3.1-3.2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import aiosqlite
from argus_core.agents import BootstrapTokenCreate, Role
from argus_core.fleet import (
    HostSupervisorSyncRequest,
    HostSupervisorSyncResponse,
    HostWorkerStart,
    HostWorkerStop,
    Pool,
    PoolStatus,
    RuntimeKind,
    WorkerOptions,
)

from argus_api.agents import service as agents
from argus_api.db import Tx, ts
from argus_api.errors import ConflictError
from argus_api.events import record
from argus_api.fleet import service as fleet
from argus_api.fleet.names import suggest, taken_worker_names

SUPERVISOR_STALE_AFTER = timedelta(seconds=30)
HOST_REF_PREFIX = "host:"
MAX_LOG_LINES = 200
MAX_LOG_BYTES = 16_384
MAX_LOG_INSTANCES = 128


@dataclass(frozen=True)
class HostSupervisorInfo:
    pool: str
    node_id: str
    pid: int | None
    version: str | None
    last_heartbeat_at: datetime


class HostLogStore:
    """Bounded in-memory tail of host-supervised worker logs."""

    def __init__(self) -> None:
        self._logs: dict[str, str] = {}

    def update(self, instance_id: str, text: str) -> None:
        lines = text.splitlines()[-MAX_LOG_LINES:]
        clipped = "\n".join(lines)
        if len(clipped.encode("utf-8", errors="ignore")) > MAX_LOG_BYTES:
            clipped = clipped[-MAX_LOG_BYTES:]
        self._logs[instance_id] = clipped
        while len(self._logs) > MAX_LOG_INSTANCES:
            oldest = next(iter(self._logs))
            self._logs.pop(oldest, None)

    def tail(self, instance_id: str, lines: int) -> str:
        text = self._logs.get(instance_id, "")
        if not text:
            return ""
        return "\n".join(text.splitlines()[-lines:])

    def drop(self, instance_id: str) -> None:
        self._logs.pop(instance_id, None)


def slot_name(index: int) -> str:
    """Slot 1 keeps `native` to preserve existing workspaces; slot k>=2 uses `native-k`."""
    return "native" if index == 1 else f"native-{index}"


def slot_from_ref(provider_ref: str) -> str:
    return provider_ref.removeprefix(HOST_REF_PREFIX)


def slot_index(slot: str) -> int:
    if slot == "native":
        return 1
    if slot.startswith("native-"):
        suffix = slot.removeprefix("native-")
        if suffix.isdigit():
            return int(suffix)
    return 999_999


def is_alive(info: HostSupervisorInfo | None, now: datetime | None = None) -> bool:
    if info is None:
        return False
    current = now if now is not None else datetime.now(UTC)
    hb = info.last_heartbeat_at
    if hb.tzinfo is None:
        hb = hb.replace(tzinfo=UTC)
    return (current - hb) <= SUPERVISOR_STALE_AFTER


async def get_supervisor(
    conn: aiosqlite.Connection, pool_name: str
) -> HostSupervisorInfo | None:
    async with conn.execute(
        "SELECT pool, node_id, pid, version, last_heartbeat_at"
        " FROM host_supervisors WHERE pool = ?",
        (pool_name,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    return HostSupervisorInfo(
        pool=row["pool"],
        node_id=row["node_id"],
        pid=row["pid"],
        version=row["version"],
        last_heartbeat_at=datetime.fromisoformat(row["last_heartbeat_at"]),
    )


async def list_supervisors(
    conn: aiosqlite.Connection,
) -> dict[str, HostSupervisorInfo]:
    async with conn.execute(
        "SELECT pool, node_id, pid, version, last_heartbeat_at FROM host_supervisors"
    ) as cur:
        rows = await cur.fetchall()
    return {
        r["pool"]: HostSupervisorInfo(
            pool=r["pool"],
            node_id=r["node_id"],
            pid=r["pid"],
            version=r["version"],
            last_heartbeat_at=datetime.fromisoformat(r["last_heartbeat_at"]),
        )
        for r in rows
    }


async def _busy(conn: aiosqlite.Connection, instance_id: str) -> bool:
    async with conn.execute(
        "SELECT 1 FROM tasks t JOIN agents a ON a.id = t.assignee_agent_id"
        " WHERE a.instance_id = ? AND t.state = 'claimed' LIMIT 1",
        (instance_id,),
    ) as cur:
        return await cur.fetchone() is not None


async def _drain_instance(tx: Tx, instance_id: str, actor: str) -> None:
    await tx.conn.execute(
        "UPDATE instances SET draining = 1 WHERE id = ?", (instance_id,)
    )
    async with tx.conn.execute(
        "SELECT id FROM agents WHERE instance_id = ? AND state = 'active'",
        (instance_id,),
    ) as cur:
        for agent in await cur.fetchall():
            await agents.drain(tx, agent["id"], actor)
    await record(tx, actor, "instance", instance_id, "instance.draining")


def require_worker_pool(pool: Pool) -> WorkerOptions:
    if pool.runtime != RuntimeKind.WORKER or pool.worker is None:
        raise ConflictError(
            f"pool {pool.name!r} is runtime {pool.runtime.value!r}, not 'worker'",
            code="not_worker_pool",
        )
    return pool.worker


async def _slots_in_cleanup(tx: Tx) -> set[str]:
    """Slots whose directory a workspace cleanup holds under its lease: it is being
    renamed or deleted (workspace-cleanup.spec.md 3.4)."""
    async with tx.conn.execute(
        "SELECT i.provider_ref FROM workspace_cleanup c"
        " JOIN instances i ON i.id = c.instance_id"
        " WHERE c.lock_run_id IS NOT NULL AND c.lock_expires_at > ?",
        (ts(tx.now),),
    ) as cur:
        return {slot_from_ref(r["provider_ref"]) for r in await cur.fetchall()}


async def sync(
    tx: Tx,
    pool_name: str,
    body: HostSupervisorSyncRequest,
    actor: str,
) -> tuple[HostSupervisorSyncResponse, list[str]]:
    """Reconcile a `worker` pool against its host supervisor's child report.

    Runs inside one `Database.write()` transaction using `tx.now`. Returns
    `(response, terminated_instance_ids)`.
    """
    from argus_api.fleet.reconciler import confirm_terminated

    pool = await fleet.get_pool(tx.conn, pool_name)
    options = require_worker_pool(pool)

    now = ts(tx.now)
    await tx.conn.execute(
        "INSERT INTO host_supervisors (pool, node_id, pid, version, last_heartbeat_at)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT (pool) DO UPDATE SET node_id = excluded.node_id,"
        " pid = excluded.pid, version = excluded.version,"
        " last_heartbeat_at = excluded.last_heartbeat_at",
        (pool_name, body.node_id, body.pid, body.version, now),
    )

    async with tx.conn.execute(
        "SELECT * FROM instances WHERE pool = ? AND state != 'terminated'"
        " ORDER BY created_at ASC, id",
        (pool_name,),
    ) as cur:
        live_rows = list(await cur.fetchall())

    reported = {child.instance_id: child for child in body.children}
    terminated_ids: list[str] = []

    for inst in live_rows:
        inst_id = inst["id"]
        child = reported.get(inst_id)
        if child is None:
            await confirm_terminated(tx, inst_id, "supervisor lost process")
            terminated_ids.append(inst_id)
            continue
        if child.state == "exited":
            await confirm_terminated(tx, inst_id, child.exit_reason or "exited")
            terminated_ids.append(inst_id)
            continue
        if child.state == "running" and inst["state"] == "reserved":
            ref = f"{HOST_REF_PREFIX}{child.slot}"
            await tx.conn.execute(
                "UPDATE instances SET state = 'running', provider_ref = ?,"
                " running_at = ?, last_error = NULL, agent_image = ?"
                " WHERE id = ?",
                (ref, now, options.agent_image, inst_id),
            )
            await record(tx, actor, "instance", inst_id, "instance.running")

    # Re-read remaining non-terminated instances after processing exits.
    async with tx.conn.execute(
        "SELECT * FROM instances WHERE pool = ? AND state != 'terminated'"
        " ORDER BY created_at ASC, id",
        (pool_name,),
    ) as cur:
        remaining = list(await cur.fetchall())

    stop: list[HostWorkerStop] = []
    active: list[aiosqlite.Row] = []
    for inst in remaining:
        slot = slot_from_ref(inst["provider_ref"])
        if inst["state"] == "terminating":
            stop.append(
                HostWorkerStop(instance_id=inst["id"], slot=slot, mode="terminate")
            )
        elif inst["draining"]:
            stop.append(HostWorkerStop(instance_id=inst["id"], slot=slot, mode="drain"))
        else:
            active.append(inst)

    desired = min(pool.desired_replicas, pool.max_replicas)
    start: list[HostWorkerStart] = []

    if len(active) < desired:
        used_slots = {slot_from_ref(inst["provider_ref"]) for inst in remaining}
        used_slots |= await _slots_in_cleanup(tx)
        taken = await taken_worker_names(tx.conn)
        needed = desired - len(active)
        slot_num = 1
        for _ in range(needed):
            while slot_name(slot_num) in used_slots:
                slot_num += 1
            slot = slot_name(slot_num)
            used_slots.add(slot)
            worker_name = suggest(taken)
            taken.add(worker_name)
            instance_id = str(uuid4())
            await tx.conn.execute(
                "INSERT INTO instances"
                " (id, pool, provider_ref, state, start_attempts, last_start_at,"
                "  created_at, agent_name, image, agent_image)"
                " VALUES (?, ?, ?, 'reserved', 1, ?, ?, ?, ?, ?)",
                (
                    instance_id,
                    pool_name,
                    f"{HOST_REF_PREFIX}{slot}",
                    now,
                    now,
                    worker_name,
                    pool.image,
                    options.agent_image,
                ),
            )
            await record(
                tx,
                actor,
                "instance",
                instance_id,
                "instance.reserved",
                {"pool": pool_name, "agent_name": worker_name, "slot": slot},
            )
            issued = await agents.create_bootstrap_token(
                tx,
                BootstrapTokenCreate(role=Role.WORKER, instance_id=instance_id),
                actor,
            )
            start.append(
                HostWorkerStart(
                    instance_id=instance_id,
                    slot=slot,
                    agent_name=worker_name,
                    bootstrap_token=issued.token,
                    agent_image=options.agent_image,
                    workspaces_root=options.workspaces_root,
                    checkpoint_dir=options.checkpoint_dir,
                    workspace_recovery_dir=options.workspace_recovery_dir,
                    keep_alive=options.keep_alive,
                )
            )
    elif len(active) > desired:
        excess = len(active) - desired
        # Drain idle workers first, and highest slot numbers first so slot 1 (`native`)
        # stays alive longest.
        scored: list[tuple[bool, int, aiosqlite.Row]] = []
        for inst in active:
            busy = await _busy(tx.conn, inst["id"])
            slot = slot_from_ref(inst["provider_ref"])
            scored.append((busy, -slot_index(slot), inst))
        scored.sort(key=lambda item: (item[0], item[1]))
        for _, _, inst in scored[:excess]:
            await _drain_instance(tx, inst["id"], actor)
            stop.append(
                HostWorkerStop(
                    instance_id=inst["id"],
                    slot=slot_from_ref(inst["provider_ref"]),
                    mode="drain",
                )
            )

    if pool.status != PoolStatus.OK or pool.last_error is not None:
        await tx.conn.execute(
            "UPDATE pools SET status = 'ok', last_error = NULL, updated_at = ?"
            " WHERE name = ?",
            (now, pool_name),
        )

    return (
        HostSupervisorSyncResponse(
            pool=pool_name,
            status=PoolStatus.OK,
            desired_replicas=pool.desired_replicas,
            max_replicas=pool.max_replicas,
            start=start,
            stop=stop,
        ),
        terminated_ids,
    )
