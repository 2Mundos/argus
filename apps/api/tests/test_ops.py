import asyncio
import contextlib
import importlib
from collections.abc import Callable, Coroutine, Generator
from pathlib import Path
from typing import Any

import pytest
from api_support import FakeClock
from argus_api import ops, ops_routes, reaper
from argus_api.db import Database
from argus_api.main import app
from argus_api.tasks import service as tasks
from argus_core.tasks import TaskCreate
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

ADMIN_TOKEN = "ops-admin-token-" + "o" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


def fresh_loop(name: str = "reaper", interval: float = 10) -> ops.LoopStats:
    s = ops.LoopStats(name, interval)
    s.record(0.01)
    return s


# -- readiness ------------------------------------------------------------------------


async def test_ready_when_everything_is_fine(db: Database, tmp_path: Path) -> None:
    r = await ops.readiness(db, {"reaper": fresh_loop()}, tmp_path, secrets_ok=True)
    assert r.ready
    assert {k: c.status for k, c in r.checks.items()} == {
        "database": "ok",
        "reaper": "ok",
        "disk": "ok",
        "secrets": "ok",
    }


async def test_a_wedged_writer_makes_it_unready(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ops, "WRITE_PROBE_TIMEOUT_S", 0.2)
    async with db.write():  # someone holds the single writer
        assert (await ops.readiness(db, {}, tmp_path, secrets_ok=True)).ready
        db._write_since -= 1.0  # the write has now been held past the probe timeout
        r = await ops.readiness(db, {}, tmp_path, secrets_ok=True)
    assert not r.ready
    assert r.checks["database"].status == "failing"
    assert "writer busy" in r.checks["database"].detail
    # …and it recovers as soon as the writer is free again.
    assert (await ops.readiness(db, {}, tmp_path, secrets_ok=True)).ready


async def test_readiness_never_queues_on_the_writer(
    db: Database, tmp_path: Path
) -> None:
    """Anonymous probes must not wait for, hold, or delay the single writer."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with db.write():
            entered.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await entered.wait()
    waiter = asyncio.create_task(_write_once(db))  # a real writer queued behind
    await asyncio.sleep(0)
    # A probe that queued on the writer would hit its own timeout and report
    # "failing", so every probe being ready is the proof it did not wait.
    results = await asyncio.gather(
        *(ops.readiness(db, {}, tmp_path, secrets_ok=True) for _ in range(50))
    )
    assert all(r.ready for r in results)
    assert not waiter.done()
    release.set()
    await holder
    await waiter  # the queued writer still gets its turn once the holder lets go


async def _write_once(db: Database) -> None:
    async with db.write():
        pass


async def test_readiness_cache_runs_one_probe_per_window() -> None:
    cache = ops.ReadinessCache(ttl_s=60)
    calls = 0
    gate = asyncio.Event()

    async def probe() -> ops.Readiness:
        nonlocal calls
        calls += 1
        await gate.wait()  # every caller arrives while the first probe runs
        return ops.Readiness({"database": ops.Check("ok")})

    pending = asyncio.gather(*(cache.get(probe) for _ in range(100)))
    await asyncio.sleep(0)
    gate.set()
    results = await pending
    await cache.get(probe)
    assert calls == 1
    assert all(r is results[0] for r in results)
    expired = ops.ReadinessCache(ttl_s=0)
    await expired.get(probe)
    await expired.get(probe)
    assert calls == 3


async def test_a_stalled_loop_is_failing_and_a_new_one_gets_a_grace_window(
    db: Database, tmp_path: Path
) -> None:
    stalled = ops.LoopStats("reconciler", interval_s=5)
    stalled.started_at -= 3600  # started long ago, never passed
    brand_new = ops.LoopStats("reaper", interval_s=5)  # no pass yet, just started
    r = await ops.readiness(
        db, {"reconciler": stalled, "reaper": brand_new}, tmp_path, secrets_ok=True
    )
    assert r.checks["reconciler"].status == "failing"
    assert r.checks["reaper"].status == "ok"
    assert not r.ready


async def test_stale_window_scales_with_the_interval() -> None:
    assert ops.LoopStats("x", 5).stale_after_s == 30  # floor
    assert ops.LoopStats("x", 60).stale_after_s == 180


async def test_low_disk_is_failing_and_missing_secrets_only_degrade(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ops, "disk_free", lambda _p: 1024)
    r = await ops.readiness(db, {}, tmp_path, secrets_ok=False)
    assert r.checks["disk"].status == "failing"
    assert r.checks["secrets"].status == "degraded"
    monkeypatch.setattr(ops, "disk_free", lambda _p: 10**12)
    degraded_only = await ops.readiness(db, {}, tmp_path, secrets_ok=False)
    assert degraded_only.ready  # degraded is still ready


# -- loop heartbeats --------------------------------------------------------------------


async def test_the_reaper_records_passes_and_failures(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = ops.LoopStats("reaper", 0.01)
    passes: asyncio.Queue[bool] = asyncio.Queue()  # ok of each recorded pass
    record = stats.record

    def recorded(duration_s: float, ok: bool = True) -> None:
        record(duration_s, ok)
        passes.put_nowait(ok)

    monkeypatch.setattr(stats, "record", recorded)
    task = asyncio.create_task(reaper.run(db, interval=0.01, stats=stats))
    assert await passes.get() and await passes.get()
    assert stats.passes_total >= 2 and stats.errors_total == 0
    assert stats.last_success_unix is not None

    async def boom(_tx):
        raise RuntimeError("nope")

    monkeypatch.setattr(reaper, "reap", boom)
    # A pass already in flight may still finish well; wait for the first failure
    # before taking the baseline.
    while await passes.get():
        pass
    errors, before = stats.errors_total, stats.last_success_unix
    assert errors >= 1
    assert await passes.get() is False  # and the next pass fails too
    task.cancel()
    assert stats.errors_total > errors
    assert stats.last_success_unix == before  # failures do not look like progress


# -- metrics ----------------------------------------------------------------------------


async def test_snapshot_reports_queue_age(
    db: Database, clock: FakeClock, tmp_path: Path
) -> None:
    async with db.write() as tx:
        await tasks.create_task(tx, TaskCreate(project="demo", title="old"), "t")
    clock.advance(90)
    snap = await ops.snapshot(db, tmp_path / "argus.db", tmp_path, now=clock.now)
    assert snap.tasks["ready"] == 1
    assert snap.tasks["succeeded"] == 0  # every state is present
    assert snap.oldest_ready_age_s == pytest.approx(90)
    assert snap.events_total >= 1


def test_label_values_are_escaped() -> None:
    assert ops._escape('a"b\\c\nd') == 'a\\"b\\\\c\\nd'


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app) as c:
        yield c


def test_metrics_are_valid_prometheus_and_admin_only(client: TestClient) -> None:
    client.post("/api/tasks", json={"project": "demo", "title": "t"}, headers=ADMIN)
    client.put(
        "/api/pools/web",
        json={"image": "w:1", "max_replicas": 2, "desired_replicas": 0},
        headers=ADMIN,
    )
    assert client.get("/api/metrics").status_code == 401
    boot = client.post("/api/agents/bootstrap-tokens", json={}, headers=ADMIN).json()
    worker = client.post(
        "/api/agents/register", json={"bootstrap_token": boot["token"]}
    ).json()
    assert (
        client.get(
            "/api/metrics", headers={"Authorization": f"Bearer {worker['token']}"}
        ).status_code
        == 403
    )

    res = client.get("/api/metrics", headers=ADMIN)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain; version=0.0.4")
    families = {
        f.name: f for f in text_string_to_metric_families(res.text)
    }  # must parse
    samples = {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for f in families.values()
        for s in f.samples
    }
    assert samples[("argus_tasks", (("state", "ready"),))] == 1
    assert samples[("argus_tasks", (("state", "failed"),))] == 0
    assert samples[("argus_agents", (("state", "active"),))] == 1
    assert samples[("argus_pool_replicas", (("kind", "max"), ("pool", "web")))] == 2
    assert samples[("argus_pool_status", (("pool", "web"), ("status", "ok")))] == 1
    assert samples[("argus_secret_store_up", ())] in (0, 1)
    assert ("argus_build_info", (("version", ops.VERSION),)) in samples
    assert samples[("argus_events_total", ())] >= 2
    assert samples[("argus_uptime_seconds", ())] >= 0


def test_readyz_is_unauthenticated_and_leaks_nothing(client: TestClient) -> None:
    res = client.get("/readyz")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ready"
    assert body["version"] == ops.VERSION
    assert set(body["checks"]) >= {
        "database",
        "reaper",
        "reconciler",
        "disk",
        "secrets",
    }
    assert ADMIN_TOKEN not in res.text


def test_system_summary_for_any_valid_token(client: TestClient) -> None:
    assert client.get("/api/system").status_code == 401
    res = client.get("/api/system", headers=ADMIN)
    assert res.status_code == 200
    body = res.json()
    assert body["readiness"]["status"] == "ready"
    assert set(body["loops"]) == {"reaper", "reconciler"}
    assert body["tasks"]["ready"] == 0
    assert body["version"] == ops.VERSION
    assert body["disk_guard"]["claim_admission"] in ("admitted", "refused")
    assert {r["role"] for r in body["disk_guard"]["roots"]} == {
        "data",
        "instances",
        "docker",
    }


def _guard_stats(
    *, passes: int = 0, errors: int = 0, success_at: float | None = None
) -> ops.LoopStats:
    """A guard LoopStats with explicit monotonic evidence (interval 10 → stale after 30 s)."""
    s = ops.LoopStats("disk_guard", 10)
    s.passes_total = passes
    s.errors_total = errors
    if success_at is not None:
        s.last_success_mono = success_at
        s.last_duration_s = 0.5
    return s


@pytest.mark.parametrize(
    ("stats", "enabled", "now", "state", "age"),
    [
        (_guard_stats(passes=3, success_at=100.0), True, 110.0, "healthy", 10.0),
        # A past error with a recent success is healthy; the counter stays visible.
        (
            _guard_stats(passes=3, errors=1, success_at=100.0),
            True,
            110.0,
            "healthy",
            10.0,
        ),
        # Heartbeat older than the stale window, no errors: the loop stopped.
        (_guard_stats(passes=3, success_at=100.0), True, 131.0, "stale", 31.0),
        (_guard_stats(), True, 500.0, "never_run", None),
        (_guard_stats(passes=2, errors=2), True, 500.0, "failed", None),
        (
            _guard_stats(passes=3, errors=1, success_at=100.0),
            True,
            200.0,
            "failed",
            100.0,
        ),
        # Disabled wins over whatever the counters say.
        (_guard_stats(), False, 500.0, "disabled", None),
        (_guard_stats(passes=3, success_at=100.0), False, 110.0, "disabled", 10.0),
    ],
)
def test_disk_guard_loop_states_from_counters_and_a_fake_clock(
    stats: ops.LoopStats, enabled: bool, now: float, state: str, age: float | None
) -> None:
    out = ops_routes.disk_guard_loop_out(stats, enabled, now)
    assert out.state == state
    assert out.last_success_age_s == age
    assert out.stale_after_s == 30
    assert out.passes_total == stats.passes_total
    assert out.errors_total == stats.errors_total


@pytest.fixture
def guard_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_DISK_GUARD_ENABLED", "true")
    with TestClient(app) as c:
        yield c


def test_system_reports_the_guard_loop_without_touching_readiness_or_the_disk(
    guard_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = guard_client
    app_state = client.app.state
    stats: ops.LoopStats = app_state.disk_guard_loop
    assert stats is app_state.disk_guard.stats
    assert "disk_guard" not in app_state.loops
    readyz_before = client.get("/readyz").text
    before = (stats.passes_total, stats.errors_total, stats.last_success_mono)

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("diagnostic read must not measure or act")

    guard = app_state.disk_guard
    monkeypatch.setattr(type(guard), "measure_once", boom)
    monkeypatch.setattr(type(guard), "run_pass", boom)
    monkeypatch.setattr(type(guard), "run", boom)

    res = client.get("/api/system", headers=ADMIN)
    assert res.status_code == 200
    body = res.json()
    loop = body["disk_guard_loop"]
    assert loop["state"] == "healthy"
    assert set(loop) == {
        "state",
        "stale_after_s",
        "last_success_age_s",
        "last_duration_s",
        "errors_total",
        "passes_total",
    }
    assert "disk_guard" not in body["loops"]
    # Measurement state stays in its own block.
    assert "measurement" in body["disk_guard"]
    assert "state" not in body["disk_guard"]
    assert str(client.app.state.settings.data_dir) not in res.text
    assert (
        stats.passes_total,
        stats.errors_total,
        stats.last_success_mono,
    ) == before
    assert client.get("/readyz").text == readyz_before
    assert "disk_guard" not in client.get("/readyz").text


def test_disabled_guard_reports_disabled_loop(client: TestClient) -> None:
    body = client.get("/api/system", headers=ADMIN).json()
    assert body["disk_guard_loop"]["state"] == "disabled"


def test_unready_returns_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ops, "disk_free", lambda _p: 0)
    res = client.get("/readyz")
    assert res.status_code == 503
    assert res.json()["status"] == "unready"
    assert res.json()["version"] == ops.VERSION
    assert res.json()["checks"]["disk"]["status"] == "failing"


def test_readyz_does_not_block_on_a_held_writer(client: TestClient) -> None:
    db: Database = client.app.state.db
    portal = client.portal
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with db.write():
            entered.set()
            await release.wait()

    async def start() -> asyncio.Task[None]:
        task = asyncio.create_task(hold())
        await entered.wait()
        return task

    async def finish(task: asyncio.Task[None]) -> None:
        release.set()
        await task

    holder = portal.call(start)
    try:
        # A probe queued on the held writer would time out and answer 503.
        for _ in range(20):
            assert client.get("/readyz").status_code == 200
    finally:
        portal.call(finish, holder)


# -- supervised loops (operations 3.5): visible on /system and /metrics, never /readyz --

ALWAYS_ON = {"quota", "routines", "runtime", "merge_supersede", "delivery_dispatch"}
ALWAYS_ON |= {"review_settle", "workspace_retention", "task_workspace_retention"}
ALWAYS_ON |= {"merge_queue"}


def _supervised(client: TestClient) -> dict[str, dict]:
    res = client.get("/api/system", headers=ADMIN)
    assert res.status_code == 200
    return res.json()["supervised"]


def test_default_start_supervises_loops_without_touching_readiness(
    client: TestClient,
) -> None:
    supervised = _supervised(client)
    assert set(supervised) == ALWAYS_ON  # optional loops are off by default
    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert set(ready.json()["checks"]) == {
        "database",
        "reaper",
        "reconciler",
        "disk",
        "secrets",
    }
    assert set(client.app.state.loops) == {"reaper", "reconciler"}
    # A build may run up to the build timeout between records (runtime loop).
    runtime = client.app.state.supervised["runtime"]
    assert runtime.stale_after_s >= client.app.state.settings.runtime_build_timeout_s
    families = {
        f.name: f
        for f in text_string_to_metric_families(
            client.get("/api/metrics", headers=ADMIN).text
        )
    }
    seen = {s.labels["loop"] for s in families["argus_loop_errors"].samples}
    assert ALWAYS_ON | {"reaper", "reconciler"} <= seen


def test_optional_loops_appear_only_when_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_PROJECT_RUNTIME", "off")
    monkeypatch.setenv("ARGUS_MERGE_SUPERSEDE_INTERVAL_S", "0")
    with TestClient(app) as c:
        assert set(_supervised(c)) == {
            "quota",
            "routines",
            "workspace_retention",
            "task_workspace_retention",
        }
        assert c.get("/readyz").status_code == 200
    monkeypatch.setenv("ARGUS_WORKSPACE_CLEANUP_ENABLED", "true")
    monkeypatch.setenv("ARGUS_DISK_GUARD_ENABLED", "true")
    with TestClient(app) as c:
        started = set(_supervised(c))
        assert {
            "workspace_cleanup",
            "workspace_cleanup_terminations",
            "disk_guard",
        } <= started
        body = c.get("/readyz")
        assert body.status_code == 200
        assert not started & set(body.json()["checks"])
        # An event-driven loop that never ran is not a stall.
        assert _supervised(c)["workspace_cleanup_terminations"]["status"] == "ok"


def test_event_driven_loop_never_goes_stale() -> None:
    s = ops.LoopStats("x", 10, event_driven=True)
    s.started_at -= 10_000
    assert s.status() == "ok"
    s.record(0.1)
    s.last_success_mono = (s.last_success_mono or 0) - 10_000
    assert s.status() == "ok"
    # Idle does not hide a failed latest pass; the next good pass clears it.
    s.record(0.1, ok=False)
    s.started_at -= 10_000
    assert s.status() == "failing"
    s.record(0.1)
    assert s.status() == "ok"


@pytest.mark.parametrize("event_driven", [False, True])
@pytest.mark.parametrize("raise_err", [True, False])
async def test_supervise_task_marks_unexpected_exit_failing(
    event_driven: bool, raise_err: bool
) -> None:
    stats = ops.LoopStats("x", 3600, event_driven=event_driven)

    async def worker() -> None:
        if raise_err:
            raise RuntimeError("boom")

    task = ops.supervise_task(asyncio.create_task(worker()), stats)
    with contextlib.suppress(RuntimeError):
        await task
    assert stats.status() == "failing"
    assert stats.errors_total == 1
    assert ops_routes.disk_guard_loop_out(stats, True, 0.0).state == "failed"


async def test_supervise_task_ignores_clean_cancellation() -> None:
    stats = ops.LoopStats("x", 10, event_driven=True)
    started = asyncio.Event()

    async def idle() -> None:
        started.set()
        await asyncio.Event().wait()

    task = ops.supervise_task(asyncio.create_task(idle()), stats)
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stats.status() == "ok"
    assert stats.errors_total == 0


def test_loops_out_preserves_zero_monotonic_timestamp() -> None:
    s = ops.LoopStats("x", 10)
    s.last_success_mono = 0.0
    out = ops_routes._loops_out({"x": s}, now=5.0)
    assert out["x"].last_success_age_s == 5.0


async def _run_for_passes(
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    name: str,
    coro_factory: Callable[[], Coroutine[Any, Any, None]],
    *,
    fail: bool,
) -> None:
    """Run the loop until `target.name` has been called three times, so two passes
    have been recorded; a failing pass must not end the loop."""
    calls = 0
    third = asyncio.Event()

    async def fake(*_a: object, **_k: object) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 3:
            third.set()
        if fail:
            raise RuntimeError("pass failed")
        return []

    monkeypatch.setattr(target, name, fake)
    task = asyncio.create_task(coro_factory())
    await third.wait()
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_routine_loop_records_success_then_failure(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus_api.routines import runs

    for fail in (False, True):
        stats = ops.LoopStats("routines", 0)
        await _run_for_passes(
            monkeypatch,
            runs,
            "tick",
            lambda stats=stats: runs.run(db, tmp_path / "policy.json", 0, stats),
            fail=fail,
        )
        assert stats.passes_total >= 2
        assert stats.errors_total == (stats.passes_total if fail else 0)
        assert (stats.last_success_unix is None) == fail


@pytest.mark.parametrize(
    "module", ["merge_supersede", "delivery_dispatch", "review_settle"]
)
async def test_sweep_loops_record_success_then_failure(
    db: Database, monkeypatch: pytest.MonkeyPatch, module: str
) -> None:
    mod = importlib.import_module(
        f"argus_api.{'decisions' if module == 'merge_supersede' else 'tasks'}.{module}"
    )
    for fail in (False, True):
        stats = ops.LoopStats(module, 0)
        await _run_for_passes(
            monkeypatch,
            mod,
            "sweep",
            lambda stats=stats: mod.run(db, object(), 0, stats),
            fail=fail,
        )
        assert stats.passes_total >= 2
        assert stats.errors_total == (stats.passes_total if fail else 0)
        assert (stats.last_success_unix is None) == fail
