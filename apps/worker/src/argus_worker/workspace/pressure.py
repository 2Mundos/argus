"""Bounded reclamation under disk pressure on a native worker (disk-pressure spec).

Opt-in (`ARGUS_DISK_PRESSURE=off|dry_run|on`, default off). Between claims the worker
measures the free space of the filesystem that holds its task workspaces. Below the
low watermark a pressure episode starts; it ends only at or above the high watermark
(hysteresis). While it lasts, at most one pass per cooldown runs the existing safe
cleanup paths, in order, each bounded by the per-pass limits and stopped as soon as
the high watermark is reached:

1. least recently served blobs of the dependency download cache (content-addressed,
   regenerable), only when the store is on the same filesystem;
2. dependency and tool caches inside terminal tasks' workspaces that Argus judges
   reclaimable and the worker proves regenerable (task-workspace spec 3.8.1);
3. the task workspace TTL sweep, which removes only workspaces Argus already judges
   expired and the worker proves clean and published. The TTL is never shortened.

Nothing else is touched: no Docker data, no host path, no unknown file. Every pass
logs one audit line with its reasons, skips and the measured free-space delta, and
an error when the filesystem is still below the low watermark with nothing left
that may safely be removed.
"""

import asyncio
import errno
import fcntl
import json
import logging
import math
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from argus_worker.workspace.depcache import DepCache
from argus_worker.workspace.retention import Phase, acted_on

log = logging.getLogger("argus_worker")

Mode = Literal["off", "dry_run", "on"]
LOCK_NAME = ".argus-disk-pressure.lock"


@dataclass(frozen=True)
class PressureSettings:
    mode: Mode = "off"
    low_free_pct: float = 10.0
    high_free_pct: float = 15.0
    cooldown_s: float = 900.0
    max_items: int = 200  # blobs plus workspaces acted on, per pass
    max_bytes: int = 50 * 1024**3  # freed per pass
    max_sample_age_s: float = 60.0


def settings_from_env(env: Mapping[str, str]) -> PressureSettings:
    """`ARGUS_DISK_PRESSURE*`; an invalid value fails worker start."""
    d = PressureSettings()
    mode = (env.get("ARGUS_DISK_PRESSURE") or "off").strip()
    if mode not in ("off", "dry_run", "on"):
        raise ValueError("ARGUS_DISK_PRESSURE must be off, dry_run or on")

    def num(name: str, default: float) -> float:
        raw = (env.get(name) or "").strip()
        try:
            value = float(raw) if raw else default
        except ValueError:
            raise ValueError(f"{name} must be a number") from None
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be positive")
        return value

    def count(name: str, default: int) -> int:
        value = num(name, default)
        if not value.is_integer():
            raise ValueError(f"{name} must be a whole number")
        return int(value)

    s = PressureSettings(
        mode=mode,  # type: ignore[arg-type]  # checked above
        low_free_pct=num("ARGUS_DISK_PRESSURE_LOW_FREE_PCT", d.low_free_pct),
        high_free_pct=num("ARGUS_DISK_PRESSURE_HIGH_FREE_PCT", d.high_free_pct),
        cooldown_s=num("ARGUS_DISK_PRESSURE_COOLDOWN_S", d.cooldown_s),
        max_items=count("ARGUS_DISK_PRESSURE_MAX_ITEMS", d.max_items),
        max_bytes=count("ARGUS_DISK_PRESSURE_MAX_BYTES", d.max_bytes),
        max_sample_age_s=num(
            "ARGUS_DISK_PRESSURE_MAX_SAMPLE_AGE_S", d.max_sample_age_s
        ),
    )
    if not s.low_free_pct < s.high_free_pct <= 100:
        raise ValueError(
            "ARGUS_DISK_PRESSURE_LOW_FREE_PCT must be below "
            "ARGUS_DISK_PRESSURE_HIGH_FREE_PCT, which must be at most 100"
        )
    return s


@dataclass(frozen=True)
class DiskSample:
    free: int  # bytes available to this process
    total: int
    at: float  # the controller's clock when measured

    @property
    def free_pct(self) -> float:
        return 100.0 * self.free / self.total if self.total > 0 else 0.0


def statvfs_probe(path: str, clock: Callable[[], float]) -> Callable[[], DiskSample]:
    def probe() -> DiskSample:
        st = os.statvfs(path)
        return DiskSample(st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize, clock())

    return probe


class Sweep(Protocol):
    """`WorkspaceRetention.sweep`: the TTL path and its cache reclaim."""

    async def sweep(
        self,
        held: Any = (),
        *,
        dry_run: bool = False,
        stop: Callable[[int], bool] | None = None,
        phase: Phase | None = None,
    ) -> dict[str, int]: ...


@dataclass
class PressureAudit:
    mode: Mode
    outcome: str  # recovered, reclaimed, exhausted, busy, lock_error, ...
    free_before: int | None = None
    free_after: int | None = None
    total: int | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    skips: list[str] = field(default_factory=list)
    alert: bool = False

    @property
    def delta(self) -> int | None:
        if self.free_before is None or self.free_after is None:
            return None
        return self.free_after - self.free_before

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "outcome": self.outcome,
            "free_before": self.free_before,
            "free_after": self.free_after,
            "free_delta": self.delta,
            "total": self.total,
            "steps": self.steps,
            "skips": self.skips,
            "alert": self.alert,
        }


class DiskPressure:
    """One instance's pressure controller, run from the worker's idle hook."""

    def __init__(
        self,
        settings: PressureSettings,
        *,
        group_dir: str,
        retention: Sweep | None,
        dep_cache: DepCache | None,
        probe: Callable[[], DiskSample] | None = None,
        clock: Callable[[], float] = time.monotonic,
        device: Callable[[str], int] = lambda p: os.stat(p).st_dev,
    ) -> None:
        self.settings = settings
        self.group_dir = os.path.abspath(group_dir)
        self.retention = retention
        self.dep_cache = dep_cache
        self.clock = clock
        self.probe = probe or statvfs_probe(self.group_dir, clock)
        self.device = device
        self.active = False  # inside a pressure episode (hysteresis)
        self._last_pass: float | None = None

    async def maybe_run(self) -> PressureAudit | None:
        """None when off, not under pressure, or inside the cooldown."""
        s = self.settings
        if s.mode == "off":
            return None
        now = self.clock()
        if self._last_pass is not None and now - self._last_pass < s.cooldown_s:
            return None
        try:
            lock = await asyncio.to_thread(self._lock)
        except BlockingIOError:  # another process holds it
            self._last_pass = now
            return self._log(PressureAudit(s.mode, "busy"))
        except OSError as err:
            self._last_pass = now
            code = errno.errorcode.get(err.errno or 0, type(err).__name__)
            return self._log(
                PressureAudit(s.mode, "lock_error", skips=[f"lock_{code}"])
            )
        try:
            return await self._run()
        finally:
            os.close(lock)

    def _lock(self) -> int:
        fd = os.open(
            os.path.join(self.group_dir, LOCK_NAME),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise
        return fd

    def _sample(self) -> DiskSample | None:
        """A fresh measurement, or None when it fails or is too old to act on."""
        try:
            sample = self.probe()
        except OSError:
            return None
        if (
            sample.total <= 0
            or self.clock() - sample.at > self.settings.max_sample_age_s
        ):
            return None
        return sample

    def _target(self, sample: DiskSample) -> int:
        return math.ceil(sample.total * self.settings.high_free_pct / 100)

    async def _run(self) -> PressureAudit | None:
        s = self.settings
        dry = s.mode == "dry_run"
        before = await asyncio.to_thread(self._sample)
        if before is None:
            self._last_pass = self.clock()
            return self._log(PressureAudit(s.mode, "stale_metrics"))
        if not self.active and before.free_pct >= s.low_free_pct:
            return None
        if before.free_pct >= s.high_free_pct:
            self.active = False
            return self._log(
                PressureAudit(
                    s.mode, "recovered", before.free, before.free, before.total
                )
            )
        self.active = True
        self._last_pass = self.clock()
        audit = PressureAudit(
            s.mode, "dry_run" if dry else "reclaimed", before.free, None, before.total
        )
        target = self._target(before)
        items = 0
        limited = False  # a limit or a held lock left something safe untried

        if self.dep_cache is None:
            audit.skips.append("dep_cache_off")
        elif not await asyncio.to_thread(self._same_volume, str(self.dep_cache.root)):
            audit.skips.append("dep_cache_other_volume")
        else:
            try:
                got = await asyncio.to_thread(
                    self.dep_cache.reclaim,
                    need_bytes=target - before.free,
                    max_items=s.max_items,
                    max_bytes=s.max_bytes,
                    dry_run=dry,
                )
                items += got.items
                limited |= got.limited
                audit.steps.append(
                    {
                        "step": "dep_cache",
                        "items": got.items,
                        "bytes": got.bytes,
                        "unknown_kept": got.unknown,
                        "limited": got.limited,
                    }
                )
            except Exception as err:  # interrupted: what was removed stays removed
                audit.steps.append({"step": "dep_cache", "error": type(err).__name__})

        # Proven caches inside terminal tasks' workspaces, then expired workspaces:
        # both through the TTL sweep, one phase at a time.
        for step, phase in (("workspace_caches", "caches"), ("ttl_sweep", "expire")):
            mid = await asyncio.to_thread(self._sample)
            if mid is None:
                audit.skips.append(f"{step}_stale_metrics")
                continue
            if mid.free >= target and not dry:
                break  # enough already
            if self.retention is None:
                audit.skips.append(f"{step}_off")
                continue
            if items >= s.max_items:
                audit.skips.append(f"{step}_item_limit")
                limited = True
                continue
            budget = s.max_items - items
            acted = 0
            capped = False

            def stop(done: int, budget: int = budget) -> bool:
                nonlocal acted, capped
                acted = done
                if done >= budget:
                    capped = True
                    return True
                if dry:
                    return False
                now = self._sample()
                if now is None:
                    return True  # stale metrics: stop rather than act blind
                if now.free >= target:
                    return True
                capped = now.free - before.free >= s.max_bytes
                return capped

            try:
                out = await self.retention.sweep(dry_run=dry, stop=stop, phase=phase)
                acted = acted_on(out)
                capped = capped or "cache_deferred" in out
                if "busy" in out:  # the hourly sweep's lock is held
                    audit.skips.append(f"{step}_busy")
                    limited = True
                audit.steps.append({"step": step, "outcomes": out, "limited": capped})
            except Exception as err:  # tombstones and trash finish on the next sweep
                audit.steps.append({"step": step, "error": type(err).__name__})
            items += acted
            limited |= capped

        after = await asyncio.to_thread(self._sample)
        if after is None:
            audit.outcome = "stale_metrics"
            return self._log(audit)
        audit.free_after = after.free
        if after.free_pct >= s.high_free_pct and not dry:
            self.active = False
            audit.outcome = "recovered"
        elif after.free_pct < s.low_free_pct and not limited and not dry:
            audit.outcome = "exhausted"
            audit.alert = True
        return self._log(audit)

    def _same_volume(self, path: str) -> bool:
        try:
            return self.device(path) == self.device(self.group_dir)
        except OSError:
            return False

    @staticmethod
    def _log(audit: PressureAudit) -> PressureAudit:
        line = json.dumps(audit.as_dict(), sort_keys=True)
        if audit.alert:
            log.error("disk pressure: no safe recovery remains: %s", line)
        elif audit.outcome == "lock_error":
            log.warning("disk pressure: %s", line)
        else:
            log.info("disk pressure: %s", line)
        return audit
