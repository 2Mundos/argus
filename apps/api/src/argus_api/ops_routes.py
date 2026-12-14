"""Health, readiness, metrics and the system summary (operations spec)."""

import time
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

from argus_api import fleet_health as fleet_health_module
from argus_api import ops
from argus_api import overview as overview_module
from argus_api.deps import AdminDep, CallerDep, DbDep, ManagerDep, SettingsDep
from argus_api.disk_guard import root_band
from argus_api.fleet import storage_usage
from argus_api.fleet_health import (
    DEFAULT_WINDOW_HOURS,
    MAX_WINDOW_HOURS,
    FleetHealth,
)
from argus_api.overview import Overview

# Probes sit outside /api (like /healthz); the rest live under it.
probes = APIRouter(tags=["operations"])
router = APIRouter(tags=["operations"])


def _loops(request: Request) -> dict[str, ops.LoopStats]:
    return request.app.state.loops


async def _readiness(
    request: Request, db: DbDep, settings: SettingsDep
) -> ops.Readiness:
    return await request.app.state.readiness.get(
        lambda: ops.readiness(
            db, _loops(request), settings.data_dir, request.app.state.secrets_ok
        )
    )


@probes.get("/readyz", include_in_schema=False)
async def readyz(request: Request, db: DbDep, settings: SettingsDep) -> Response:
    """Can Argus do its job? 503 only when a check is failing."""
    r = await _readiness(request, db, settings)
    return JSONResponse(r.as_dict(), status_code=200 if r.ready else 503)


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(
    request: Request, db: DbDep, settings: SettingsDep, _: AdminDep
) -> Response:
    """Prometheus text format; needs an admin token (`authorization` in the scrape config)."""
    snap = await ops.snapshot(db, settings.db_path, settings.data_dir)
    text = ops.render_metrics(
        snap,
        {**_loops(request), **request.app.state.supervised},
        uptime_s=time.monotonic() - request.app.state.started_at,
        secrets_ok=request.app.state.secrets_ok,
        proxy=getattr(
            getattr(request.app.state, "credential_proxy", None), "stats", None
        ),
        storage=await storage_usage.usage(request.app.state.storage_usage),
    )
    return PlainTextResponse(
        text, media_type="text/plain; version=0.0.4; charset=utf-8"
    )


class CheckOut(BaseModel):
    status: str
    detail: str | None = None


class ReadinessOut(BaseModel):
    status: str
    checks: dict[str, CheckOut]


class LoopOut(BaseModel):
    status: str
    last_success_age_s: float | None
    last_duration_s: float | None
    errors_total: int
    passes_total: int


class DiskGuardLoopOut(BaseModel):
    """Execution health of the guard loop (heartbeat), not of its measurement.

    A fresh loop can report a `stale` measurement and a stale loop can still hold
    a recent one; read `disk_guard.measurement` for the latter.
    """

    state: Literal["healthy", "stale", "never_run", "failed", "disabled"]
    stale_after_s: float
    last_success_age_s: float | None
    last_duration_s: float | None
    errors_total: int
    passes_total: int


class PoolOut(BaseModel):
    name: str
    desired: int
    max: int
    live: int
    status: str


class AccountCount(BaseModel):
    provider: str
    state: str
    count: int


class DatabaseOut(BaseModel):
    main_bytes: int
    wal_bytes: int


class DiskGuardRootOut(BaseModel):
    role: Literal["data", "instances", "docker"]
    applicability: Literal["measured", "unknown", "stale", "not_applicable"]
    free_bytes: int | None = None
    band: Literal["ok", "warn", "refuse"] | None = None


class DiskGuardOut(BaseModel):
    """Authenticated disk-guard visibility; no paths or device identifiers.

    Per-root `band` is instantaneous free-space for that root. Global
    `claim_admission` is latched hysteresis, so a root may show band "warn"
    (or "ok") while claim_admission is still "refused".
    """

    enabled: bool
    claim_admission: Literal["admitted", "refused"]
    warn_episode: bool
    measurement: Literal["measured", "unknown", "stale", "disabled"]
    free_bytes: int | None = None
    roots: list[DiskGuardRootOut]


class SystemSummary(BaseModel):
    version: str
    uptime_s: float
    readiness: ReadinessOut
    tasks: dict[str, int]
    oldest_ready_age_s: float
    agents: dict[str, int]
    pools: list[PoolOut]
    accounts: list[AccountCount]
    decisions_open: int
    events_total: int
    database: DatabaseOut
    disk_free_bytes: int
    disk_guard: DiskGuardOut
    disk_guard_loop: DiskGuardLoopOut
    loops: dict[str, LoopOut]
    # Started loops that stay off /readyz (operations 3.5), same shape as `loops`.
    supervised: dict[str, LoopOut]


def disk_guard_loop_out(
    stats: ops.LoopStats, enabled: bool, now: float
) -> DiskGuardLoopOut:
    """Classify the guard loop from in-memory counters only (`now` is monotonic)."""
    age = None if stats.last_success_mono is None else now - stats.last_success_mono
    stale = age is None or age > stats.stale_after_s
    state: Literal["healthy", "stale", "never_run", "failed", "disabled"]
    if not enabled:
        state = "disabled"
    elif stats.dead:
        state = "failed"
    elif stats.passes_total == 0:
        state = "never_run"
    elif stats.errors_total and stale:
        state = "failed"
    elif stale:
        state = "stale"
    else:
        state = "healthy"
    return DiskGuardLoopOut(
        state=state,
        stale_after_s=stats.stale_after_s,
        last_success_age_s=age,
        last_duration_s=stats.last_duration_s,
        errors_total=stats.errors_total,
        passes_total=stats.passes_total,
    )


def _loops_out(loops: dict[str, ops.LoopStats], now: float) -> dict[str, LoopOut]:
    return {
        name: LoopOut(
            status=st.status(),
            last_success_age_s=(
                now - st.last_success_mono if st.last_success_mono is not None else None
            ),
            last_duration_s=st.last_duration_s,
            errors_total=st.errors_total,
            passes_total=st.passes_total,
        )
        for name, st in loops.items()
    }


def _disk_guard_out(request: Request) -> DiskGuardOut:
    guard = request.app.state.disk_guard
    snap = guard.snapshot()
    return DiskGuardOut(
        enabled=snap.enabled,
        claim_admission=snap.claim_admission,
        warn_episode=snap.warn_episode,
        measurement=snap.measurement,
        free_bytes=snap.free_bytes,
        roots=[
            DiskGuardRootOut(
                role=r.role,
                applicability=r.applicability,
                free_bytes=r.free_bytes,
                band=root_band(r, guard.thresholds),
            )
            for r in snap.roots
        ],
    )


@router.get("/system")
async def system(
    request: Request, db: DbDep, settings: SettingsDep, _: CallerDep
) -> SystemSummary:
    """Readiness plus the numbers /metrics reports, as JSON for the dashboard."""
    r = await _readiness(request, db, settings)
    snap = await ops.snapshot(db, settings.db_path, settings.data_dir)
    now = time.monotonic()
    return SystemSummary(
        version=ops.VERSION,
        uptime_s=now - request.app.state.started_at,
        readiness=ReadinessOut.model_validate(r.as_dict()),
        tasks=snap.tasks,
        oldest_ready_age_s=snap.oldest_ready_age_s,
        agents=snap.agents,
        pools=[PoolOut.model_validate(p) for p in snap.pools],
        accounts=[
            AccountCount(provider=p, state=s, count=n)
            for (p, s), n in sorted(snap.accounts.items())
        ],
        decisions_open=snap.decisions_open,
        events_total=snap.events_total,
        database=DatabaseOut(
            main_bytes=snap.db_main_bytes, wal_bytes=snap.db_wal_bytes
        ),
        disk_free_bytes=snap.disk_free_bytes,
        disk_guard=_disk_guard_out(request),
        disk_guard_loop=disk_guard_loop_out(
            request.app.state.disk_guard_loop, settings.disk_guard_enabled, now
        ),
        loops=_loops_out(_loops(request), now),
        supervised=_loops_out(request.app.state.supervised, now),
    )


@router.get("/overview")
async def overview(db: DbDep, _: ManagerDep, settings: SettingsDep) -> Overview:
    """Fleet-wide totals per state for the Home view (orchestrator or admin)."""
    return await overview_module.overview(db, settings)


@router.get("/fleet/health")
async def fleet_health(
    db: DbDep,
    _: ManagerDep,
    window: Annotated[int, Query(ge=1, le=MAX_WINDOW_HOURS)] = DEFAULT_WINDOW_HOURS,
) -> FleetHealth:
    """Pool, queue, run-time, outcome, yield and dead-session recovery over `window` hours."""
    return await fleet_health_module.fleet_health(db, window)
