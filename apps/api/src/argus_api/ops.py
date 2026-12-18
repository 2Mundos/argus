"""Health, readiness and metrics (docs/specs/operations.spec.md)."""

import asyncio
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from argus_core.agents import AgentState
from argus_core.fleet import PoolStatus, StorageUsage
from argus_core.tasks import TaskState

from argus_api.db import Database, utcnow

if TYPE_CHECKING:
    from argus_api.proxy.server import ProxyStats

log = logging.getLogger(__name__)

# Baked into release images (docs/specs/releases.spec.md 3.5).
VERSION = os.environ.get("ARGUS_VERSION", "0.0.0+dev")
# The writer counts as wedged once one write has held it this long; the read probe
# gets the same budget. Readiness never takes the writer itself.
WRITE_PROBE_TIMEOUT_S = 5.0
READINESS_CACHE_TTL_S = 2.0
MIN_FREE_BYTES = 64 * 1024 * 1024
MIN_STALE_WINDOW_S = 30.0

CheckStatus = Literal["ok", "degraded", "failing"]


@dataclass
class LoopStats:
    """In-memory record of one background loop (not persisted)."""

    name: str
    interval_s: float
    started_at: float = field(default_factory=time.monotonic)
    last_success_unix: float | None = None
    last_success_mono: float | None = None
    last_duration_s: float | None = None
    errors_total: int = 0
    passes_total: int = 0
    # Passes happen only when there is work (probe queue, terminations): idle is
    # not a stall, so `status()` fails these only after a failed latest pass.
    event_driven: bool = False
    last_ok: bool | None = None
    dead: bool = False

    def record(self, duration_s: float, ok: bool = True) -> None:
        self.passes_total += 1
        self.last_ok = ok
        if ok:
            self.last_success_unix = time.time()
            self.last_success_mono = time.monotonic()
            self.last_duration_s = duration_s
        else:
            self.errors_total += 1

    def mark_dead(self) -> None:
        self.dead = True
        self.last_ok = False
        self.errors_total += 1

    @property
    def stale_after_s(self) -> float:
        return max(3 * self.interval_s, MIN_STALE_WINDOW_S)

    def status(self) -> CheckStatus:
        if self.dead:
            return "failing"
        if self.event_driven:
            # Idle is fine; the latest pass failing is not, until one succeeds.
            return "failing" if self.last_ok is False else "ok"
        # Before the first pass, allow one stale window from loop start.
        reference = (
            self.last_success_mono
            if self.last_success_mono is not None
            else self.started_at
        )
        return "ok" if time.monotonic() - reference <= self.stale_after_s else "failing"


def supervise_task(task: asyncio.Task[Any], stats: LoopStats) -> asyncio.Task[Any]:
    """Mark `stats` failing if a background loop task exits unexpectedly."""

    def _on_done(done: asyncio.Task[Any]) -> None:
        if done.cancelled():
            return
        exc = done.exception()
        if exc is not None:
            log.error("background loop %s exited", stats.name, exc_info=exc)
        else:
            log.error("background loop %s exited unexpectedly", stats.name)
        stats.mark_dead()

    task.add_done_callback(_on_done)
    return task


@dataclass
class Check:
    status: CheckStatus
    detail: str = ""


@dataclass
class Readiness:
    checks: dict[str, Check]

    @property
    def ready(self) -> bool:
        return all(c.status != "failing" for c in self.checks.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "ready" if self.ready else "unready",
            "version": VERSION,
            "checks": {
                k: {"status": c.status, **({"detail": c.detail} if c.detail else {})}
                for k, c in self.checks.items()
            },
        }


async def readiness(
    db: Database,
    loops: dict[str, LoopStats],
    data_dir: Path,
    secrets_ok: bool,
) -> Readiness:
    checks: dict[str, Check] = {}
    try:
        async with asyncio.timeout(WRITE_PROBE_TIMEOUT_S):
            async with db.read() as conn:
                await (await conn.execute("SELECT 1")).close()
        if db.write_held_for() > WRITE_PROBE_TIMEOUT_S:
            checks["database"] = Check(
                "failing", f"writer busy over {WRITE_PROBE_TIMEOUT_S:g} s"
            )
        else:
            checks["database"] = Check("ok")
    except TimeoutError:
        checks["database"] = Check(
            "failing", f"no read within {WRITE_PROBE_TIMEOUT_S:g} s"
        )
    except Exception as exc:
        checks["database"] = Check("failing", type(exc).__name__)
    for name, stats in loops.items():
        s = stats.status()
        checks[name] = Check(
            s, "" if s == "ok" else f"no pass within {stats.stale_after_s:g} s"
        )
    free = disk_free(data_dir)
    checks["disk"] = Check(
        "ok" if free >= MIN_FREE_BYTES else "failing",
        "" if free >= MIN_FREE_BYTES else f"{free // (1024 * 1024)} MiB free",
    )
    checks["secrets"] = Check(
        "ok" if secrets_ok else "degraded", "" if secrets_ok else "store not loaded"
    )
    return Readiness(checks)


class ReadinessCache:
    """Shares one readiness probe among all callers within a short window.

    /readyz is anonymous, so its cost must not scale with the request rate:
    callers arriving while a probe runs wait for it, and a fresh result is reused.
    """

    def __init__(self, ttl_s: float = READINESS_CACHE_TTL_S) -> None:
        self._ttl_s = ttl_s
        self._lock = asyncio.Lock()
        self._at = 0.0
        self._value: Readiness | None = None

    async def get(self, probe: Callable[[], Awaitable[Readiness]]) -> Readiness:
        async with self._lock:
            now = time.monotonic()
            if self._value is None or now - self._at >= self._ttl_s:
                self._value = await probe()
                self._at = time.monotonic()
            return self._value


def disk_free(path: Path) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


@dataclass
class Snapshot:
    """Everything /metrics and /api/system report, gathered in one pass."""

    tasks: dict[str, int]
    oldest_ready_age_s: float
    agents: dict[str, int]
    instances: dict[tuple[str, str], int]
    pools: list[dict[str, Any]]
    accounts: dict[tuple[str, str], int]
    # (provider, account name) -> input, output, cached tokens ever reported
    account_tokens: dict[tuple[str, str], tuple[int, int, int]]
    # (provider, account name, window) -> latest % used
    account_quota: dict[tuple[str, str, str], float]
    decisions_open: int
    events_total: int
    db_main_bytes: int
    db_wal_bytes: int
    disk_free_bytes: int


async def snapshot(
    db: Database, db_path: Path, data_dir: Path, now: datetime | None = None
) -> Snapshot:
    now = now or utcnow()
    async with db.read() as conn:

        async def one(sql: str, *params: Any) -> Any:
            async with conn.execute(sql, params) as cur:
                row = await cur.fetchone()
            return row[0] if row else None

        async def grouped(sql: str) -> list[tuple[Any, ...]]:
            async with conn.execute(sql) as cur:
                return [tuple(r) for r in await cur.fetchall()]

        tasks = {s.value: 0 for s in TaskState} | dict(
            await grouped(
                "SELECT state, count(*) FROM tasks"
                " WHERE archived_at IS NULL GROUP BY state"
            )
        )
        oldest = await one("SELECT min(created_at) FROM tasks WHERE state = 'ready'")
        age = (now - datetime.fromisoformat(oldest)).total_seconds() if oldest else 0.0
        agents = {s.value: 0 for s in AgentState} | dict(
            await grouped("SELECT state, count(*) FROM agents GROUP BY state")
        )
        instances: dict[tuple[str, str], int] = {}
        for pool, state, n in await grouped(
            "SELECT pool, state, count(*) FROM instances GROUP BY pool, state"
        ):
            instances[(pool, state)] = n
        pools = [
            {"name": r[0], "desired": r[1], "max": r[2], "status": r[3], "live": r[4]}
            for r in await grouped(
                "SELECT p.name, p.desired_replicas, p.max_replicas, p.status,"
                " (SELECT count(*) FROM instances i WHERE i.pool = p.name"
                "  AND i.state != 'terminated') FROM pools p ORDER BY p.name"
            )
        ]
        accounts = {
            (p, s): n
            for p, s, n in await grouped(
                "SELECT provider, state, count(*) FROM accounts GROUP BY provider, state"
            )
        }
        account_tokens = {
            (p, name): (i, o, c)
            for p, name, i, o, c in await grouped(
                "SELECT a.provider, a.name, coalesce(sum(u.input_tokens), 0),"
                " coalesce(sum(u.output_tokens), 0),"
                " coalesce(sum(u.cached_input_tokens), 0)"
                " FROM accounts a JOIN account_usage u ON u.account_id = a.id"
                " WHERE u.measurement = 'measured' GROUP BY a.id"
            )
        }
        account_quota = {
            (p, name, window): pct
            for p, name, window, pct in await grouped(
                "SELECT a.provider, a.name, q.window, q.used_percent"
                " FROM account_quota q JOIN accounts a ON a.id = q.account_id"
                " WHERE q.used_percent IS NOT NULL"
            )
        }
        decisions_open = (
            await one("SELECT count(*) FROM decisions WHERE state = 'open'") or 0
        )
        events_total = await one("SELECT coalesce(max(id), 0) FROM events") or 0
    wal = Path(f"{db_path}-wal")
    return Snapshot(
        tasks=tasks,
        oldest_ready_age_s=max(age, 0.0),
        agents=agents,
        instances=instances,
        pools=pools,
        accounts=accounts,
        account_tokens=account_tokens,
        account_quota=account_quota,
        decisions_open=decisions_open,
        events_total=events_total,
        db_main_bytes=_size(db_path),
        db_wal_bytes=_size(wal),
        disk_free_bytes=disk_free(data_dir),
    )


def _size(path: Path) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def render_metrics(
    snap: Snapshot,
    loops: dict[str, LoopStats],
    *,
    uptime_s: float,
    secrets_ok: bool,
    proxy: "ProxyStats | None" = None,
    storage: StorageUsage | None = None,
) -> str:
    out: list[str] = []

    def family(name: str, help_: str, kind: str = "gauge") -> None:
        out.append(f"# HELP {name} {help_}")
        out.append(f"# TYPE {name} {kind}")

    def sample(name: str, value: float | int, **labels: str) -> None:
        lab = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
        out.append(f"{name}{{{lab}}} {_num(value)}" if lab else f"{name} {_num(value)}")

    family("argus_build_info", "Build information.")
    sample("argus_build_info", 1, version=VERSION)
    family("argus_uptime_seconds", "Process uptime.")
    sample("argus_uptime_seconds", uptime_s)
    family("argus_tasks", "Tasks per state.")
    for state, n in sorted(snap.tasks.items()):
        sample("argus_tasks", n, state=state)
    family(
        "argus_task_oldest_ready_age_seconds",
        "Age of the oldest ready task (0 if none).",
    )
    sample("argus_task_oldest_ready_age_seconds", snap.oldest_ready_age_s)
    family("argus_agents", "Agents per state.")
    for state, n in sorted(snap.agents.items()):
        sample("argus_agents", n, state=state)
    family("argus_instances", "Instances per pool and state.")
    for (pool, state), n in sorted(snap.instances.items()):
        sample("argus_instances", n, pool=pool, state=state)
    family("argus_pool_replicas", "Desired, maximum and live replicas per pool.")
    for p in snap.pools:
        for kind, key in (("desired", "desired"), ("max", "max"), ("live", "live")):
            sample("argus_pool_replicas", p[key], pool=p["name"], kind=kind)
    family("argus_pool_status", "1 for each pool's current status.")
    for p in snap.pools:
        for status in PoolStatus:
            sample(
                "argus_pool_status",
                int(p["status"] == status.value),
                pool=p["name"],
                status=status.value,
            )
    family("argus_accounts", "Provider accounts per provider and state.")
    for (provider, state), n in sorted(snap.accounts.items()):
        sample("argus_accounts", n, provider=provider, state=state)
    family("argus_account_tokens_total", "Tokens reported per account.", "counter")
    for (provider, name), counts in sorted(snap.account_tokens.items()):
        for kind, n in zip(("input", "output", "cached"), counts, strict=True):
            sample(
                "argus_account_tokens_total",
                n,
                provider=provider,
                account=name,
                kind=kind,
            )
    family(
        "argus_account_quota_used_percent",
        "Latest provider-reported percent used per quota window.",
    )
    for (provider, name, window), pct in sorted(snap.account_quota.items()):
        sample(
            "argus_account_quota_used_percent",
            pct,
            provider=provider,
            account=name,
            window=window,
        )
    family("argus_decisions_open", "Decisions waiting for an answer.")
    sample("argus_decisions_open", snap.decisions_open)
    family("argus_events_total", "Rows ever written to the event log.", "counter")
    sample("argus_events_total", snap.events_total)
    family(
        "argus_loop_last_success_timestamp_seconds",
        "Unix time of a loop's last good pass.",
    )
    ordered = sorted(loops.items())
    for name, s in ordered:
        if s.last_success_unix is not None:
            sample(
                "argus_loop_last_success_timestamp_seconds",
                s.last_success_unix,
                loop=name,
            )
    family("argus_loop_duration_seconds", "Duration of a loop's last good pass.")
    for name, s in ordered:
        if s.last_duration_s is not None:
            sample("argus_loop_duration_seconds", s.last_duration_s, loop=name)
    family("argus_loop_errors_total", "Failed loop passes.", "counter")
    for name, s in ordered:
        sample("argus_loop_errors_total", s.errors_total, loop=name)
    family("argus_secret_store_up", "1 if the secret store loaded.")
    sample("argus_secret_store_up", int(secrets_ok))
    family("argus_database_size_bytes", "SQLite file sizes.")
    sample("argus_database_size_bytes", snap.db_main_bytes, file="main")
    sample("argus_database_size_bytes", snap.db_wal_bytes, file="wal")
    family("argus_disk_free_bytes", "Free space on the data directory's filesystem.")
    sample("argus_disk_free_bytes", snap.disk_free_bytes)
    if proxy is not None:
        _render_proxy(proxy, family, sample)
    if storage is not None:
        _render_storage(storage, family, sample)
    return "\n".join(out) + "\n"


def _render_storage(storage: StorageUsage, family, sample) -> None:
    """Workspace usage from the last storage scan (storage-usage.spec.md). Labels
    are bounded: runtime (2 values), family (5) and status; never a worker, task,
    pool or path, which stay in the JSON API."""
    family("argus_storage_scan_status", "1 for the last storage scan's status.")
    for status in ("never", "complete", "partial", "error"):
        sample(
            "argus_storage_scan_status", int(storage.status == status), status=status
        )
    if storage.age_s is not None:
        family("argus_storage_scan_age_seconds", "Age of the last storage scan.")
        sample("argus_storage_scan_age_seconds", storage.age_s)
    totals: dict[tuple[str, str], int] = {}
    reclaim: dict[str, int] = {}
    for root in storage.roots:
        for fam, n in root.families.model_dump().items():
            key = (root.runtime, fam)
            totals[key] = totals.get(key, 0) + n
        reclaim[root.runtime] = (
            reclaim.get(root.runtime, 0) + root.reclaim_estimate_bytes
        )
    family("argus_storage_bytes", "Allocated workspace bytes per runtime and family.")
    for (runtime, fam), n in sorted(totals.items()):
        sample("argus_storage_bytes", n, runtime=runtime, family=fam)
    family(
        "argus_storage_reclaim_estimate_bytes",
        "Regenerable workspace bytes per runtime; an estimate, not bytes freed.",
    )
    for runtime, n in sorted(reclaim.items()):
        sample("argus_storage_reclaim_estimate_bytes", n, runtime=runtime)
    if storage.available_bytes is not None:
        family(
            "argus_storage_available_bytes",
            "Free bytes on the scanned workspace filesystems.",
        )
        sample("argus_storage_available_bytes", storage.available_bytes)


def _render_proxy(proxy: "ProxyStats", family, sample) -> None:
    """Credential proxy series (credential-proxy spec 3.4): labels are only
    lease id, provider, mode, upstream host and status code."""
    from argus_api.proxy.server import LATENCY_BUCKETS_MS

    family(
        "argus_proxy_requests_total",
        "Credential proxy requests per lease, upstream and status code.",
        "counter",
    )
    for (lease, provider, mode, host, code), n in sorted(proxy.requests.items()):
        sample(
            "argus_proxy_requests_total",
            n,
            lease_id=lease,
            provider=provider,
            mode=mode,
            upstream_host=host,
            status_code=str(code),
        )
    family(
        "argus_proxy_upstream_rejections_total",
        "Upstream 401, 403 and 429 answers per lease.",
        "counter",
    )
    for (lease, code), n in sorted(proxy.upstream_rejections.items()):
        sample(
            "argus_proxy_upstream_rejections_total",
            n,
            lease_id=lease,
            status_code=str(code),
        )
    family(
        "argus_proxy_request_latency_ms",
        "Credential proxy request latency in milliseconds.",
        "histogram",
    )
    for (lease, provider, mode, host), h in sorted(proxy.latency.items()):
        labels = {
            "lease_id": lease,
            "provider": provider,
            "mode": mode,
            "upstream_host": host,
        }
        for bound, n in zip(LATENCY_BUCKETS_MS, h.buckets, strict=True):
            sample("argus_proxy_request_latency_ms_bucket", n, **labels, le=str(bound))
        sample("argus_proxy_request_latency_ms_bucket", h.count, **labels, le="+Inf")
        sample("argus_proxy_request_latency_ms_sum", h.total_ms, **labels)
        sample("argus_proxy_request_latency_ms_count", h.count, **labels)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _num(value: float | int) -> str:
    return (
        str(int(value)) if float(value).is_integer() else repr(round(float(value), 6))
    )
