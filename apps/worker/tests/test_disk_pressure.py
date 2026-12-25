"""Bounded reclamation under disk pressure on a native worker (disk-pressure spec).

The filesystem is simulated: `Disk` reports a base free space plus whatever the
dependency store has lost since the start, so the measured delta follows real
removals. Workspace TTL decisions come from a fake Argus, never from a live fleet.
"""

import errno
import fcntl
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from argus_worker.workspace.depcache import DepCache
from argus_worker.workspace.pressure import (
    LOCK_NAME,
    DiskPressure,
    DiskSample,
    PressureAudit,
    PressureSettings,
    settings_from_env,
)
from argus_worker.workspace.retention import LOCK_NAME as RETENTION_LOCK
from test_workspace_cachereclaim import CACHES, project, without
from test_workspace_checkout import (  # noqa: F401  (isolated_home is autouse)
    isolated_home,
    snapshot,
    write,
)
from test_workspace_retention import FakeArgus, entries, published, retention

TOTAL = 100 * 1024 * 1024  # 10% low = 10 MiB, 15% high = 15 MiB
MIB = 1024 * 1024
SETTINGS = PressureSettings(mode="on", cooldown_s=60, max_sample_age_s=5)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def allocated(root: Path) -> int:
    total = 0
    for dirpath, _, files in os.walk(root):
        for name in files:
            total += os.lstat(os.path.join(dirpath, name)).st_blocks * 512
    return total


class Disk:
    """Free space = `base` + bytes the store has lost + `extra`."""

    def __init__(self, clock: Clock, store: Path, base: int) -> None:
        self.clock = clock
        self.store = store
        self.base = base
        self.extra = 0
        self.start = allocated(store) if store.exists() else 0
        self.lag = 0.0  # how old each sample is
        self.fail = False
        self.calls = 0

    def __call__(self) -> DiskSample:
        self.calls += 1
        if self.fail:
            raise OSError("statvfs failed")
        now = allocated(self.store) if self.store.exists() else 0
        free = self.base + (self.start - now) + self.extra
        return DiskSample(free, TOTAL, self.clock() - self.lag)


def _private_tree(store: Path) -> None:
    for root, _dirs, _files in os.walk(store):
        os.chmod(root, 0o700)


def blob(store: Path, scope: str, n: int, mtime: float, size: int = 2 * MIB) -> Path:
    digest = f"{n:064x}"
    path = store / "scopes" / scope / "blobs" / "sha256" / digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    os.utime(path, (mtime, mtime))
    _private_tree(store)
    return path


class FakeSweep:
    """The TTL sweep: each expiry phase 'removes' `per_call` workspaces of `size`
    bytes; its cache phase finds nothing."""

    def __init__(self, disk: Disk | None = None, size: int = 0, per_call: int = 0):
        self.disk = disk
        self.size = size
        self.per_call = per_call
        self.calls: list[dict[str, Any]] = []
        self.fail = False

    async def sweep(
        self,
        held: Any = (),
        *,
        dry_run: bool = False,
        stop: Callable[[int], bool] | None = None,
        phase: str | None = None,
    ) -> dict[str, int]:
        self.calls.append({"dry_run": dry_run, "phase": phase})
        if self.fail:
            raise ConnectionError("argus unreachable")
        if phase == "caches":
            return {}
        removed = 0
        for _ in range(self.per_call):
            if stop is not None and stop(removed):
                break
            if not dry_run and self.disk is not None:
                self.disk.extra += self.size
            removed += 1
        return {"dry_run_clean" if dry_run else "clean": removed} if removed else {}


def controller(
    tmp_path: Path,
    disk: Disk,
    clock: Clock,
    *,
    sweep: Any = None,
    cache: DepCache | None = None,
    settings: PressureSettings = SETTINGS,
    **kw: Any,
) -> DiskPressure:
    group = tmp_path / "group"
    group.mkdir(exist_ok=True)
    return DiskPressure(
        settings,
        group_dir=str(group),
        retention=sweep,
        dep_cache=cache,
        probe=disk,
        clock=clock,
        **kw,
    )


def setup(tmp_path: Path, base: int, blobs: int = 4) -> tuple[Clock, Disk, DepCache]:
    store = tmp_path / "store"
    for i in range(blobs):
        blob(store, "a" * 32 if i % 2 else "b" * 32, i, mtime=1000 + i)
    clock = Clock()
    return clock, Disk(clock, store, base), DepCache(store)


def left(cache: DepCache) -> list[str]:
    blobs = (cache.root / "scopes").glob("*/blobs/sha256/*")
    return sorted(p.name[-1] for p in blobs if len(p.name) == 64)


class TestSettings:
    async def test_off_by_default_and_never_measures(self, tmp_path: Path) -> None:
        assert settings_from_env({}).mode == "off"
        clock, disk, cache = setup(tmp_path, base=0)
        off = controller(
            tmp_path, disk, clock, cache=cache, settings=PressureSettings()
        )
        assert await off.maybe_run() is None
        assert disk.calls == 0
        assert len(left(cache)) == 4

    @pytest.mark.parametrize(
        "env",
        [
            {"ARGUS_DISK_PRESSURE": "yes"},
            {"ARGUS_DISK_PRESSURE_LOW_FREE_PCT": "20"},  # above the default high
            {"ARGUS_DISK_PRESSURE_HIGH_FREE_PCT": "101"},
            {"ARGUS_DISK_PRESSURE_COOLDOWN_S": "0"},
            {"ARGUS_DISK_PRESSURE_MAX_ITEMS": "nan"},
            {"ARGUS_DISK_PRESSURE_MAX_ITEMS": "0.5"},
            {"ARGUS_DISK_PRESSURE_MAX_BYTES": "2.5"},
            {"ARGUS_DISK_PRESSURE_MAX_BYTES": "lots"},
        ],
    )
    def test_invalid_values_fail_start(self, env: dict[str, str]) -> None:
        with pytest.raises(ValueError):
            settings_from_env(env)

    def test_values_are_read(self) -> None:
        s = settings_from_env(
            {
                "ARGUS_DISK_PRESSURE": "dry_run",
                "ARGUS_DISK_PRESSURE_LOW_FREE_PCT": "5",
                "ARGUS_DISK_PRESSURE_HIGH_FREE_PCT": "8.5",
                "ARGUS_DISK_PRESSURE_MAX_ITEMS": "3",
            }
        )
        assert (s.mode, s.low_free_pct, s.high_free_pct, s.max_items) == (
            "dry_run",
            5,
            8.5,
            3,
        )


class TestWatermarks:
    async def test_above_the_low_watermark_nothing_happens(
        self, tmp_path: Path
    ) -> None:
        clock, disk, cache = setup(tmp_path, base=11 * MIB)
        sweep = FakeSweep()
        p = controller(tmp_path, disk, clock, sweep=sweep, cache=cache)
        assert await p.maybe_run() is None
        assert len(left(cache)) == 4
        assert sweep.calls == []

    async def test_low_disk_evicts_oldest_blobs_until_the_high_watermark(
        self, tmp_path: Path
    ) -> None:
        clock, disk, cache = setup(tmp_path, base=9 * MIB)
        stray = cache.root / "scopes" / ("a" * 32) / "blobs" / "sha256" / "notes.txt"
        stray.write_text("not a blob")
        # Entries at blob paths that are not regular files, and a stray directory.
        odd = [stray.with_name(c * 64) for c in "cde"] + [stray.parent.parent / "x"]
        odd[0].symlink_to(stray)
        os.mkfifo(odd[1])
        odd[2].mkdir()
        odd[3].symlink_to(tmp_path)  # a link to a directory
        disk.start = allocated(cache.root)
        sweep = FakeSweep()
        p = controller(tmp_path, disk, clock, sweep=sweep, cache=cache)
        audit = await p.maybe_run()
        assert audit is not None
        # 9 MiB free, 15 MiB target: the three oldest 2 MiB blobs go, the newest stays.
        assert left(cache) == ["3", "c", "d", "e"]  # c, d, e: the odd entries
        assert stray.exists() and all(os.path.lexists(p) for p in odd)
        assert audit.outcome == "recovered" and not audit.alert
        assert audit.delta == audit.steps[0]["bytes"] >= 6 * MIB
        assert audit.steps[0]["unknown_kept"] == 1 + len(odd)
        assert sweep.calls == []  # the cache was enough
        assert p.active is False

    async def test_hysteresis_keeps_reclaiming_until_the_high_watermark(
        self, tmp_path: Path
    ) -> None:
        clock, disk, cache = setup(tmp_path, base=12 * MIB)
        sweep = FakeSweep(disk, size=1 * MIB, per_call=1)
        settings = PressureSettings(
            mode="on", cooldown_s=60, max_items=1, max_sample_age_s=5
        )
        p = controller(
            tmp_path, disk, clock, sweep=sweep, cache=cache, settings=settings
        )
        # Between the watermarks without an episode: nothing to do.
        assert await p.maybe_run() is None
        disk.base = 9 * MIB  # below low: an episode starts
        first = await p.maybe_run()
        assert first is not None and first.outcome == "reclaimed" and p.active
        assert len(left(cache)) == 3  # per-pass limit of one item
        assert await p.maybe_run() is None  # cooldown
        clock.t += 60
        second = await p.maybe_run()  # now between low and high: still active
        assert second is not None and second.outcome == "reclaimed"
        clock.t += 60
        third = await p.maybe_run()
        assert third is not None and third.outcome == "recovered"
        assert not p.active and len(left(cache)) == 1
        clock.t += 60
        assert await p.maybe_run() is None  # above low again, no episode

    async def test_the_ttl_path_runs_only_after_the_cache_and_within_limits(
        self, tmp_path: Path
    ) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB, blobs=1)
        sweep = FakeSweep(disk, size=3 * MIB, per_call=10)
        settings = PressureSettings(
            mode="on", cooldown_s=60, max_items=3, max_sample_age_s=5
        )
        p = controller(
            tmp_path, disk, clock, sweep=sweep, cache=cache, settings=settings
        )
        audit = await p.maybe_run()
        assert audit is not None
        assert left(cache) == []
        cache_step, workspace_caches, ttl_step = audit.steps
        assert cache_step["step"] == "dep_cache" and cache_step["items"] == 1
        assert workspace_caches == {
            "step": "workspace_caches",
            "outcomes": {},
            "limited": False,
        }
        # One item budget used by the cache: two workspaces may follow.
        assert ttl_step == {
            "step": "ttl_sweep",
            "outcomes": {"clean": 2},
            "limited": True,
        }
        assert audit.outcome == "reclaimed" and not audit.alert  # more may follow

    async def test_max_bytes_on_workspaces_is_not_exhaustion(
        self, tmp_path: Path
    ) -> None:
        clock, disk, _ = setup(tmp_path, base=1 * MIB, blobs=0)
        sweep = FakeSweep(disk, size=2 * MIB, per_call=10)
        settings = PressureSettings(
            mode="on", cooldown_s=60, max_bytes=2 * MIB, max_sample_age_s=5
        )
        p = controller(tmp_path, disk, clock, sweep=sweep, settings=settings)
        audit = await p.maybe_run()
        assert audit is not None and step(audit, "ttl_sweep")["limited"] is True
        assert audit.outcome == "reclaimed" and not audit.alert

    async def test_max_bytes_bounds_the_pass(self, tmp_path: Path) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB)
        settings = PressureSettings(
            mode="on", cooldown_s=60, max_bytes=5 * MIB, max_sample_age_s=5
        )
        p = controller(tmp_path, disk, clock, cache=cache, settings=settings)
        audit = await p.maybe_run()
        assert audit is not None
        assert len(left(cache)) == 2 and audit.steps[0]["limited"] is True


class TestSafety:
    async def test_dry_run_removes_nothing_and_reports_what_it_would(
        self, tmp_path: Path
    ) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB)
        before = snapshot(cache.root)
        sweep = FakeSweep(disk, size=MIB, per_call=2)
        settings = PressureSettings(mode="dry_run", cooldown_s=60, max_sample_age_s=5)
        p = controller(
            tmp_path, disk, clock, sweep=sweep, cache=cache, settings=settings
        )
        audit = await p.maybe_run()
        assert audit is not None and audit.outcome == "dry_run"
        assert snapshot(cache.root) == before
        assert audit.steps[0]["items"] == 4 and audit.delta == 0
        assert sweep.calls == [
            {"dry_run": True, "phase": "caches"},
            {"dry_run": True, "phase": "expire"},
        ]
        assert audit.steps[2]["outcomes"] == {"dry_run_clean": 2}
        assert not audit.alert

    async def test_insufficient_candidates_alert(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB, blobs=1)
        sweep = FakeSweep()  # no expired workspace
        p = controller(tmp_path, disk, clock, sweep=sweep, cache=cache)
        with caplog.at_level(logging.ERROR, logger="argus_worker"):
            audit = await p.maybe_run()
        assert audit is not None and audit.outcome == "exhausted" and audit.alert
        assert "no safe recovery remains" in caplog.text
        assert p.active  # the episode stays open

    async def test_stale_or_failed_metrics_act_on_nothing(self, tmp_path: Path) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB)
        sweep = FakeSweep(disk, size=MIB, per_call=1)
        p = controller(tmp_path, disk, clock, sweep=sweep, cache=cache)
        disk.lag = 6
        audit = await p.maybe_run()
        assert audit is not None and audit.outcome == "stale_metrics"
        disk.lag, disk.fail = 0, True
        clock.t += 60
        audit = await p.maybe_run()
        assert audit is not None and audit.outcome == "stale_metrics"
        assert len(left(cache)) == 4 and sweep.calls == []

    async def test_a_held_lock_skips_the_pass(self, tmp_path: Path) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB)
        p = controller(tmp_path, disk, clock, cache=cache)
        fd = os.open(tmp_path / "group" / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            audit = await p.maybe_run()
        finally:
            os.close(fd)
        assert audit is not None and audit.outcome == "busy"
        assert len(left(cache)) == 4 and disk.calls == 0

    @pytest.mark.parametrize(
        ("module", "name", "code"),
        [(os, "open", errno.ENOSPC), (fcntl, "flock", errno.ENOLCK)],
    )
    async def test_a_lock_failure_is_not_reported_as_busy(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        module: Any,
        name: str,
        code: int,
    ) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB)
        p = controller(tmp_path, disk, clock, cache=cache)

        def fail(*args: Any, **kw: Any) -> None:
            raise OSError(code, os.strerror(code))

        with monkeypatch.context() as m:
            m.setattr(module, name, fail)
            audit = await p.maybe_run()
        assert audit is not None and audit.outcome == "lock_error"
        assert audit.skips == [f"lock_{errno.errorcode[code]}"]
        assert len(left(cache)) == 4 and disk.calls == 0

    async def test_another_volume_is_not_touched(self, tmp_path: Path) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB)
        group = str(tmp_path / "group")
        p = controller(
            tmp_path, disk, clock, cache=cache, device=lambda path: path == group
        )
        audit = await p.maybe_run()
        assert audit is not None and "dep_cache_other_volume" in audit.skips
        assert len(left(cache)) == 4

    async def test_an_interrupted_pass_is_recorded_and_the_next_one_resumes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock, disk, cache = setup(tmp_path, base=1 * MIB)
        sweep = FakeSweep()
        sweep.fail = True
        real = os.unlink
        calls = {"n": 0}

        def crash_on_second(path: str, *, dir_fd: int | None = None) -> None:
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk went away")
            real(path, dir_fd=dir_fd)

        monkeypatch.setattr(os, "unlink", crash_on_second)
        p = controller(tmp_path, disk, clock, sweep=sweep, cache=cache)
        audit = await p.maybe_run()
        assert audit is not None
        assert audit.steps == [
            {"step": "dep_cache", "error": "OSError"},
            {"step": "workspace_caches", "error": "ConnectionError"},
            {"step": "ttl_sweep", "error": "ConnectionError"},
        ]
        assert len(left(cache)) == 3 and audit.delta and audit.delta > 0
        monkeypatch.setattr(os, "unlink", real)
        sweep.fail = False
        clock.t += 60
        again = await p.maybe_run()
        assert again is not None and left(cache) == []


def step(audit: PressureAudit, name: str) -> dict[str, Any]:
    [found] = [s for s in audit.steps if s["step"] == name]
    return found


class TestRealTtlSweep:
    """The TTL path with real workspaces: pressure never widens what it removes."""

    async def test_only_expired_clean_workspaces_go_and_wip_stays(
        self, tmp_path: Path
    ) -> None:
        group = tmp_path / "group"
        fake = FakeArgus()
        gone, _ = await published(group)
        wip, wip_path = await published(group)
        write(wip_path, "draft.txt", content="unpublished work\n")
        young, _ = await published(group)
        leased, _ = await published(group)
        unknown, _ = await published(group)
        fake.expire(gone, wip)
        fake.verdicts[young] = ("keep", "not_expired")
        fake.verdicts[leased] = ("keep", "leased")
        other = group / "task-workspaces" / "operator-notes"
        other.mkdir()
        clock = Clock()
        disk = Disk(clock, tmp_path / "nostore", base=1 * MIB)
        wip_before = snapshot(wip_path)

        dry = controller(
            tmp_path,
            disk,
            clock,
            sweep=retention(fake, group),
            settings=PressureSettings(mode="dry_run", max_sample_age_s=5),
        )
        audit = await dry.maybe_run()
        assert audit is not None
        assert step(audit, "ttl_sweep")["outcomes"] == {
            "dry_run_clean": 1,
            "dry_run_unpublished": 1,
        }
        assert fake.reports == [] and len(entries(group)) == 6

        p = controller(tmp_path, disk, clock, sweep=retention(fake, group))
        audit = await p.maybe_run()
        assert audit is not None
        assert step(audit, "ttl_sweep")["outcomes"] == {"clean": 1, "unpublished": 1}
        assert sorted(entries(group)) == sorted(
            [wip, young, leased, unknown, "operator-notes"]
        )
        assert snapshot(wip_path) == wip_before
        assert audit.outcome == "exhausted" and audit.alert

    async def test_ttl_off_is_never_shortened(self, tmp_path: Path) -> None:
        group = tmp_path / "group"
        fake = FakeArgus(retain_days=0)
        tid, _ = await published(group)
        fake.expire(tid)
        clock = Clock()
        disk = Disk(clock, tmp_path / "nostore", base=1 * MIB)
        p = controller(tmp_path, disk, clock, sweep=retention(fake, group))
        audit = await p.maybe_run()
        assert audit is not None and audit.alert
        assert entries(group) == [tid]

    async def test_proven_caches_go_before_any_workspace(self, tmp_path: Path) -> None:
        group = tmp_path / "group"
        cached, ws = await project(group)
        gone, _ = await published(group)
        fake = FakeArgus()
        fake.verdicts[cached] = ("keep", "not_expired")
        fake.reclaimable.add(cached)
        fake.expire(gone)
        clock = Clock()
        disk = Disk(clock, tmp_path / "nostore", base=1 * MIB)
        before = snapshot(ws)

        dry = controller(
            tmp_path,
            disk,
            clock,
            sweep=retention(fake, group),
            settings=PressureSettings(mode="dry_run", max_sample_age_s=5),
        )
        audit = await dry.maybe_run()
        assert audit is not None
        assert step(audit, "workspace_caches")["outcomes"] == {
            "dry_run_cache_dry_run": 1
        }
        assert snapshot(ws) == before and fake.cache_reports == []
        assert sorted(entries(group)) == sorted([cached, gone])

        p = controller(tmp_path, disk, clock, sweep=retention(fake, group))
        audit = await p.maybe_run()
        assert audit is not None
        assert step(audit, "workspace_caches")["outcomes"] == {"cache_reclaimed": 1}
        assert step(audit, "ttl_sweep")["outcomes"] == {"clean": 1}
        assert snapshot(ws) == without(before, *CACHES)
        assert entries(group) == [cached]

    async def test_the_item_budget_counts_only_what_was_acted_on(
        self, tmp_path: Path
    ) -> None:
        group = tmp_path / "group"
        made = dict([await published(group) for _ in range(2)])
        wip, gone = sorted(made)  # the sweep's order: the kept one is looked at first
        write(made[wip], "draft.txt", content="unpublished work\n")
        fake = FakeArgus()
        fake.expire(wip, gone)
        fake.reclaimable.update((wip, gone))  # with the cache reclaim off: no action
        clock = Clock()
        disk = Disk(clock, tmp_path / "nostore", base=1 * MIB)
        p = controller(
            tmp_path,
            disk,
            clock,
            sweep=retention(fake, group, cache_reclaim="off"),
            settings=PressureSettings(mode="on", max_items=1, max_sample_age_s=5),
        )
        audit = await p.maybe_run()
        assert audit is not None and audit.skips == ["dep_cache_off"]
        assert step(audit, "ttl_sweep")["outcomes"] == {"unpublished": 1, "clean": 1}
        assert entries(group) == [wip]

    async def test_a_held_retention_lock_is_not_exhaustion(
        self, tmp_path: Path
    ) -> None:
        group = tmp_path / "group"
        gone, _ = await published(group)
        fake = FakeArgus()
        fake.expire(gone)
        clock = Clock()
        disk = Disk(clock, tmp_path / "nostore", base=1 * MIB)
        p = controller(tmp_path, disk, clock, sweep=retention(fake, group))
        fd = os.open(group / RETENTION_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            audit = await p.maybe_run()
        finally:
            os.close(fd)
        assert audit is not None and entries(group) == [gone]
        assert audit.outcome == "reclaimed" and not audit.alert
        assert audit.skips == [
            "dep_cache_off",
            "workspace_caches_busy",
            "ttl_sweep_busy",
        ]

    async def test_the_cache_task_cap_is_not_exhaustion(self, tmp_path: Path) -> None:
        group = tmp_path / "group"
        fake = FakeArgus()
        for _ in range(2):
            tid, _ = await project(group)
            fake.verdicts[tid] = ("keep", "not_expired")
            fake.reclaimable.add(tid)
        clock = Clock()
        disk = Disk(clock, tmp_path / "nostore", base=1 * MIB)
        sweep = retention(fake, group)
        sweep.caches.max_tasks = 1
        p = controller(tmp_path, disk, clock, sweep=sweep)
        audit = await p.maybe_run()
        assert audit is not None and not audit.alert
        assert step(audit, "workspace_caches")["limited"] is True
        clock.t += 900
        audit = await p.maybe_run()  # the other one; the first is settled now
        assert audit is not None and audit.alert
        assert step(audit, "workspace_caches")["outcomes"] == {"cache_reclaimed": 1}
