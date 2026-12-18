"""The supervisor loop against a scripted API, stub Docker and scripted sessions."""

import asyncio
import hashlib
import shutil
from pathlib import Path
from typing import Any

import pytest
from argus_core.runtime import EcosystemRef, SelectedImage, Selection
from argus_core.tasks import TaskResult
from argus_worker.loop import Worker
from argus_worker.runtime import RuntimeOutcome
from argus_worker.sessions.base import Call, Directive, ScriptedSession, Wait
from argus_worker.workspace.depcache import DepCache, DepScope
from argus_worker.workspace.depprep import DepPrep
from worker_support import (
    AGENT_TOKEN,
    BOOTSTRAP,
    FakeArgus,
    ScriptedFactory,
    StubDocker,
    err,
    lease_json,
    make_worker,
    steer_once,
    task_json,
)

CLAIM = "POST /tasks/claim"
COMPLETE = "POST /tasks/{id}/complete"
FAIL = "POST /tasks/{id}/fail"
BLOCK = "POST /tasks/{id}/block"
ASK = "POST /tasks/{id}/ask"
HEARTBEAT = "POST /agents/me/heartbeat"
LEAVE = "POST /agents/me/leave"
LEASE = "POST /accounts/lease"


def fake_with_task(**over: Any) -> FakeArgus:
    fake = FakeArgus()
    fake.on(CLAIM, task_json(**over))
    return fake


def done(summary: str = "ok") -> Directive:
    return Directive("complete", result=TaskResult(summary=summary))


async def test_complete_lifecycle_registers_claims_completes_and_leaves() -> None:
    fake = fake_with_task()
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])

    await worker.run()

    keys = fake.seen()
    assert keys[0] == "POST /agents/register"
    assert fake.bodies("POST /agents/register")[0]["bootstrap_token"] == BOOTSTRAP
    assert keys.index(CLAIM) < keys.index(COMPLETE) < keys.index(LEAVE)
    assert fake.bodies(COMPLETE)[0]["attempt"] == 1
    assert fake.bodies(COMPLETE)[0]["result"]["summary"] == "ok"
    # both engine leases are released, and nothing follows the leave
    assert "POST /accounts/release" in keys
    assert keys[-1] == LEAVE
    beat = fake.bodies(HEARTBEAT)[0]["runtime"]
    assert beat["node_id"] == "node-1"
    assert beat["worker_version"]
    assert "steer" in beat["features"]
    assert session.stopped == 1
    assert docker.verbs()[0] == "ps"  # orphan sweep runs before anything starts
    # the container outlives the image's CMD so the session can `docker exec` into it
    args = docker.run_args()
    assert "--init" in args
    assert args[-3:] == ["argus-agent:test", "sleep", "infinity"]


@pytest.mark.parametrize("claim_busy", [False, True])
async def test_heartbeat_after_leave_is_not_sent(claim_busy: bool) -> None:
    fake = FakeArgus()
    worker, _, _ = make_worker(fake, [])
    await worker.run()
    count = len(fake.bodies(HEARTBEAT))
    await worker.beat()
    assert len(fake.bodies(HEARTBEAT)) == count
    assert fake.seen()[-1] == LEAVE


async def test_fail_and_block_directives_report_with_the_attempt() -> None:
    for directive, key in (
        (Directive("fail", "boom", reason="verification_failed"), FAIL),
        (Directive("block", "no repo", reason="env_repository_unconfigured"), BLOCK),
    ):
        fake = fake_with_task(attempt=2)
        worker, _, _ = make_worker(fake, [ScriptedSession([directive])])
        await worker.run()
        body = fake.bodies(key)[0]
        assert body["attempt"] == 2
        assert body["reason"] == directive.reason


async def test_container_gets_only_the_proxy_token_never_the_agent_token() -> None:
    fake = fake_with_task(engine_lease=lease_json("engine"))
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    assert fake.bodies(CLAIM)[0]["credential_delivery"] == "proxy"
    assert session.env["ARGUS_PROXY_TOKEN_ENGINE"] == "pt-engine"
    flat = " ".join(docker.run_args())
    assert "ARGUS_PROXY_TOKEN_ENGINE=pt-engine" in flat
    assert AGENT_TOKEN not in flat
    assert BOOTSTRAP not in flat
    assert "ARGUS_AGENT_TOKEN" not in flat


async def test_ask_pauses_in_place_and_delivers_the_answer_after_resume() -> None:
    fake = fake_with_task()
    session = ScriptedSession([Directive("ask", "which db?"), done()])
    worker, _, _ = make_worker(fake, [session])
    fake.on(HEARTBEAT, steer_once("t1", 1, "use sqlite"))
    fake.hooks[ASK] = lambda: asyncio.ensure_future(worker.beat())

    await worker.run()

    assert session.injected == ["use sqlite"]
    assert fake.seen().index(ASK) < fake.seen().index(COMPLETE)
    assert FAIL not in fake.seen()
    assert fake.bodies(ASK)[0]["question"] == "which db?"
    # the steer is acked on the following heartbeat
    assert any(b["steer_acks"] == ["s1"] for b in fake.bodies(HEARTBEAT))


async def test_repeated_ask_with_already_paused_stays_in_the_attempt() -> None:
    """Regression: a 409 already_paused on a repeated ask is not a lost claim. The
    attempt keeps its lease and still delivers the answer steer after resume."""
    fake = fake_with_task()
    fake.on(ASK, err(409, "already_paused", "paused (ask)"))
    session = ScriptedSession([Directive("ask", "again?"), done("finished")])
    worker, _, _ = make_worker(fake, [session])
    fake.on(HEARTBEAT, steer_once("t1", 1, "the answer"))
    fake.hooks[ASK] = lambda: asyncio.ensure_future(worker.beat())

    await worker.run()

    assert FAIL not in fake.seen()
    assert fake.bodies(COMPLETE)[0]["result"]["summary"] == "finished"
    assert session.injected == ["the answer"]


async def test_quota_pause_resumes_in_place_on_a_fresh_proxy_lease() -> None:
    fake = fake_with_task(engine_lease=lease_json("engine"))
    session = ScriptedSession([Directive("quota", "rate limited"), done("after quota")])
    worker, _, _ = make_worker(fake, [session])
    fake.on(HEARTBEAT, steer_once("t1", 1, "quota is back"))
    fake.hooks["POST /accounts/acct-engine/exhausted"] = lambda: asyncio.ensure_future(
        worker.beat()
    )

    await worker.run()

    exhausted = fake.bodies("POST /accounts/acct-engine/exhausted")[0]
    assert exhausted["task_id"] == "t1"
    assert exhausted["attempt"] == 1
    # the claim's own lease is used; only the engine switch leases again
    assert len(fake.bodies(LEASE)) == 1
    assert fake.bodies(LEASE)[0]["credential_delivery"] == "proxy"
    assert [lease.proxy.token for lease in session.leases if lease.proxy] == [
        "pt-engine"
    ]
    assert session.injected == ["quota is back"]
    assert fake.bodies(COMPLETE)[0]["result"]["summary"] == "after quota"


@pytest.mark.parametrize("code", ["stale_attempt", "not_assignee", "not_claimed"])
async def test_a_lost_claim_ends_the_attempt_without_another_report(code: str) -> None:
    fake = fake_with_task()
    fake.on(COMPLETE, err(409, code))
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    assert FAIL not in fake.seen()
    assert len(fake.bodies(COMPLETE)) == 1
    assert session.stopped == 1
    assert "rm" in docker.verbs()


async def test_a_heartbeat_rejection_ends_the_attempt() -> None:
    fake = fake_with_task()
    rejection = {
        "state": "active",
        "renewed": [],
        "rejected": [
            {"task_id": "t1", "attempt": 1, "code": "stale_attempt", "message": "x"}
        ],
        "heartbeat_interval_s": 30,
        "steers": [],
    }
    never = asyncio.Event()
    holder: dict[str, Any] = {}
    session = ScriptedSession([Call(lambda: holder["w"].beat()), Wait(never), done()])
    worker, _, _ = make_worker(fake, [session])
    holder["w"] = worker
    # skip the startup beat (no lease held yet), reject the one with the lease
    fake.on(HEARTBEAT, {**rejection, "rejected": []}, rejection)

    await worker.run()

    assert COMPLETE not in fake.seen()
    assert FAIL not in fake.seen()


async def test_an_unknown_conflict_also_means_the_claim_is_gone() -> None:
    fake = fake_with_task()
    fake.on(COMPLETE, err(409, "task_not_claimed_anymore"))
    worker, _, _ = make_worker(fake, [ScriptedSession([done()])])
    await worker.run()
    assert FAIL not in fake.seen()


async def test_a_rejected_report_nudges_the_session_once_then_retries() -> None:
    fake = fake_with_task()
    fake.on(COMPLETE, err(422, "validation_failed", "bad", ["checklist missing"]))
    session = ScriptedSession([done("first"), done("second")])
    worker, _, _ = make_worker(fake, [session])
    await worker.run()

    assert "checklist missing" in session.injected[0]
    assert [b["result"]["summary"] for b in fake.bodies(COMPLETE)] == [
        "first",
        "second",
    ]


async def test_a_complete_without_the_deliverable_nudges_the_session_to_deliver() -> (
    None
):
    # A pr_green task whose COMPLETE names no PR: Argus answers 422 deliverable_missing.
    # The session is told what is missing and completes again in the same attempt,
    # even after an earlier nudge; it is never failed as a channel_error.
    fake = fake_with_task()
    missing = err(
        422,
        "deliverable_missing",
        "deliverable pr_green is not met: open a pull request and report it",
    )
    fake.on(
        COMPLETE,
        err(422, "validation_failed", "bad", ["checklist missing"]),
        missing,
        missing,
    )
    session = ScriptedSession([done("a"), done("b"), done("c"), done("d")])
    worker, _, _ = make_worker(fake, [session])
    await worker.run()

    assert FAIL not in fake.seen()
    assert [b["result"]["summary"] for b in fake.bodies(COMPLETE)] == list("abcd")
    nudge = session.injected[1]
    assert "deliverable pr_green is not met" in nudge
    assert "complete again in this attempt" in nudge


async def test_a_deliverable_that_stays_missing_fails_the_task_with_the_reason() -> (
    None
):
    fake = fake_with_task()
    missing = err(422, "deliverable_missing", "deliverable pr_green is not met: x")
    fake.on(COMPLETE, *([missing] * 6))
    session = ScriptedSession([done(str(i)) for i in range(6)])
    worker, _, _ = make_worker(fake, [session])
    await worker.run()

    assert len(session.injected) == 3
    body = fake.bodies(FAIL)[0]
    assert body["reason"] == "channel_error"
    assert body["error"].startswith("The worker's reply could not be delivered")
    assert "(422 deliverable_missing)" in body["error"]
    assert "deliverable pr_green is not met" in body["error"]


async def test_a_permanent_rejection_fails_the_task_as_channel_error() -> None:
    fake = fake_with_task()
    fake.on(COMPLETE, err(400, "bad_request", "malformed"))
    worker, _, _ = make_worker(fake, [ScriptedSession([done()])])
    await worker.run()

    body = fake.bodies(FAIL)[0]
    assert body["reason"] == "channel_error"
    assert body["error"] == (
        "The worker's reply could not be delivered (400 bad_request): malformed"
    )


async def test_native_hooks_clear_pr_relay_memory_on_deliverable_missing() -> None:
    from unittest.mock import MagicMock

    from argus_worker.hooks import NativeAttemptHooks

    hooks = NativeAttemptHooks(MagicMock(), group_dir="/tmp/unused")
    url = "https://github.com/acme/widget/pull/7"
    hooks._pr_relayed.add(url)
    hooks.on_deliverable_missing()
    assert hooks._pr_relayed == set()


async def test_a_session_that_ends_without_a_directive_is_session_lost() -> None:
    fake = fake_with_task()
    worker, _, _ = make_worker(fake, [ScriptedSession([None])])
    await worker.run()
    assert fake.bodies(FAIL)[0]["reason"] == "session_lost"


async def test_container_oom_exit_is_reported_as_an_oom_kill() -> None:
    fake = fake_with_task()
    docker = StubDocker()
    docker.exits["argus-inst-1-t1-1"] = (137, True)
    never = asyncio.Event()
    session = ScriptedSession([Wait(never)])
    worker, _, _ = make_worker(fake, [session], docker)
    await worker.run()

    body = fake.bodies(FAIL)[0]
    assert body["oom_kill"] is True
    assert "137" in body["error"]


async def test_sigterm_stops_the_container_flushes_and_leaves() -> None:
    fake = fake_with_task()
    never = asyncio.Event()
    holder: dict[str, Any] = {}
    session = ScriptedSession([Call(lambda: holder["w"].request_stop()), Wait(never)])
    worker, docker, _ = make_worker(fake, [session])
    holder["w"] = worker
    await worker.run()

    kills = [c for c in docker.calls if c[0] == "kill"]
    assert kills[0][1:3] == ("--signal", "SIGTERM")
    assert docker.verbs()[-1] == "rm"
    assert session.flushed == 1
    assert session.stopped == 1
    assert fake.seen()[-1] == LEAVE
    assert fake.seen().count(LEAVE) == 1
    assert worker.current is None


async def test_drain_claims_nothing_and_leaves() -> None:
    fake = FakeArgus()
    worker, _, _ = make_worker(fake, [])
    worker.request_drain()
    await worker.run()
    assert CLAIM not in fake.seen()
    assert fake.seen()[-1] == LEAVE


async def test_without_keep_alive_the_worker_leaves_after_one_task() -> None:
    fake = fake_with_task()
    fake.on(CLAIM, task_json("t2"))
    sessions = [ScriptedSession([done()]), ScriptedSession([done()])]
    worker, _, factory = make_worker(fake, sessions, ARGUS_KEEP_ALIVE="0")
    await worker.run()
    assert factory.created == 1
    assert worker.tasks_run == 1


async def test_a_second_task_runs_after_the_first_when_kept_alive() -> None:
    fake = fake_with_task()
    fake.on(CLAIM, task_json("t2", attempt=3))
    sessions = [ScriptedSession([done()]), ScriptedSession([done()])]
    worker, _, _ = make_worker(fake, sessions)
    await worker.run()
    assert [b["attempt"] for b in fake.bodies(COMPLETE)] == [1, 3]


async def test_dependency_cache_mounts_a_private_copy_and_harvests_after(
    tmp_path: Path,
) -> None:
    """The container gets only its own scratch directory, never the store; what the
    attempt downloaded and its lockfile pins is admitted after the container stops."""
    wheel = tmp_path / "origin" / "argusfix-1.0.0-py3-none-any.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"fixture wheel bytes")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "uv.lock").write_text(
        '[[package]]\nname = "argusfix"\nwheels = [{ url = "https://f/'
        f'{wheel.name}", hash = "sha256:{digest}" }}]\n'
    )
    cache = DepCache(tmp_path / "store")
    session = ScriptedSession([done()])

    class Hooks:
        async def before_start(self, task: object) -> None:
            return None

        async def after_attempt(self, task: object, *, completed: bool) -> None:
            return None

        def session_workdir(self) -> str:
            return str(ws)

        async def on_started(self, task: object, name: str, leases: object) -> None:
            # the download the task makes on a miss, into its private wheelhouse
            shutil.copy(wheel, session.env["ARGUS_DEP_WHEELHOUSE"])

    worker, docker, _ = make_worker(fake_with_task(), [session])
    worker.hooks, worker.dep_cache = Hooks(), cache
    await worker.run()

    scratch = Path(session.env["ARGUS_DEP_WHEELHOUSE"]).parent
    assert scratch.is_relative_to(cache.root / "scratch" / "inst-1")
    assert session.env["npm_config_cache"] == str(scratch / "npm")
    args = docker.run_args()
    assert f"{scratch}:{scratch}" in args
    assert str(cache.root / "scopes") not in " ".join(args)
    assert not scratch.exists()  # discarded after the attempt
    assert cache.blob_path(DepScope("demo", "orchestrator"), "sha256", digest).exists()


class PrepDocker(StubDocker):
    """StubDocker that also plays the prep container: fills the out mount."""

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.prep_calls: list[tuple[str, ...]] = []

    async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
        if "--rm" in args:
            self.prep_calls.append(args)
            if self.fail:
                return 3, "", "index unreachable"
            mounts = {
                args[i + 1].split(":")[1]: Path(args[i + 1].split(":")[0])
                for i, a in enumerate(args)
                if a == "-v"
            }
            store = mounts["/prep/out"] / "cache"
            store.mkdir(parents=True, exist_ok=True)
            (store / "marker").write_bytes(b"x")
            return 0, "", ""
        return await super().run(*args)


class StubResolver:
    def __init__(self, ecosystems: list[EcosystemRef]) -> None:
        self.selection = Selection(
            state="ready",
            project="demo",
            declared=True,
            image=SelectedImage(
                ref="argus-agent:test",
                id="sha256:" + "a" * 64,
                base_ref="argus-agent:test",
                base_id="sha256:" + "b" * 64,
                platform="linux/amd64",
            ),
            ecosystems=ecosystems,
        )
        self.holds: list[str] = []

    async def prepare(self, task: object) -> RuntimeOutcome:
        return RuntimeOutcome(image="argus-agent:test", selection=self.selection)

    async def hold(self, task: object, error: str) -> None:
        self.holds.append(error)

    async def verify_used(
        self, task: object, container: str, selection: object
    ) -> bool:
        return True


def _eco_worker(
    tmp_path: Path,
    docker: PrepDocker,
    ecosystems: list[EcosystemRef],
    session: ScriptedSession,
) -> tuple[Worker, ScriptedFactory, StubResolver]:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nrequires-python = ">=3.12"\n'
    )
    (ws / "uv.lock").write_text('version = 1\nrequires-python = ">=3.12"\n')
    cache = DepCache(tmp_path / "store")

    class Hooks:
        async def before_start(self, task: object) -> None:
            return None

        async def after_attempt(self, task: object, *, completed: bool) -> None:
            return None

        def session_workdir(self) -> str:
            return str(ws)

    worker, _, factory = make_worker(fake_with_task(), [session], docker=docker)
    resolver = StubResolver(ecosystems)
    worker.hooks = Hooks()
    worker.project_runtime = resolver  # type: ignore[assignment] -- stub resolver stands in for the API resolver
    worker.dep_cache = cache
    worker.dep_prep = DepPrep(cache, docker)
    return worker, factory, resolver


async def test_required_prep_failure_holds_before_any_container_starts(
    tmp_path: Path,
) -> None:
    docker = PrepDocker(fail=True)
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session
    )
    await worker.run()

    assert factory.created == 0  # no session, no model work was spent
    assert len(resolver.holds) == 1 and "uv" in resolver.holds[0]
    assert "sleep" not in " ".join(" ".join(c) for c in docker.calls)
    fake_seen = [c[0] for c in docker.calls]
    assert fake_seen  # prep ran at least once


async def test_missing_dep_cache_ancestor_holds_required_prep(tmp_path: Path) -> None:
    docker = PrepDocker()
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session
    )
    store = tmp_path / "missing-ancestor" / "store"
    worker.dep_cache = DepCache(store)
    worker.dep_prep = DepPrep(worker.dep_cache, docker)
    await worker.run()
    assert factory.created == 0
    assert len(resolver.holds) == 1
    assert "ancestor" in resolver.holds[0].lower()


async def test_missing_dep_cache_ancestor_leaves_optional_prep_cold(
    tmp_path: Path,
) -> None:
    docker = PrepDocker()
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path,
        docker,
        [EcosystemRef(id="uv", lockfile="uv.lock", required=False)],
        session,
    )
    store = tmp_path / "missing-ancestor" / "store"
    worker.dep_cache = DepCache(store)
    worker.dep_prep = DepPrep(worker.dep_cache, docker)
    await worker.run()
    assert factory.created == 1
    assert resolver.holds == []
    assert session.env.get("UV_OFFLINE") is None


async def test_untrusted_scratch_holds_required_prep(tmp_path: Path) -> None:
    docker = PrepDocker()
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session
    )
    victim = tmp_path / "victim"
    victim.mkdir()
    inst = worker.dep_cache.root / "scratch" / "inst-1"
    inst.parent.mkdir(parents=True, mode=0o700)
    if inst.exists():
        shutil.rmtree(inst)
    inst.symlink_to(victim)
    await worker.run()
    assert factory.created == 0
    assert len(resolver.holds) == 1


async def test_untrusted_scratch_leaves_optional_prep_cold(tmp_path: Path) -> None:
    docker = PrepDocker()
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path,
        docker,
        [EcosystemRef(id="uv", lockfile="uv.lock", required=False)],
        session,
    )
    victim = tmp_path / "victim"
    victim.mkdir()
    inst = worker.dep_cache.root / "scratch" / "inst-1"
    inst.parent.mkdir(parents=True, mode=0o700)
    if inst.exists():
        shutil.rmtree(inst)
    inst.symlink_to(victim)
    await worker.run()
    assert factory.created == 1
    assert resolver.holds == []
    assert session.env.get("UV_OFFLINE") is None


async def test_optional_prep_failure_runs_cold(tmp_path: Path) -> None:
    docker = PrepDocker(fail=True)
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path,
        docker,
        [EcosystemRef(id="uv", lockfile="uv.lock", required=False)],
        session,
    )
    await worker.run()
    assert factory.created == 1
    assert resolver.holds == []
    assert session.env.get("UV_OFFLINE") is None  # cold: no prepared env


async def test_successful_prep_env_and_mount_reach_the_session(
    tmp_path: Path,
) -> None:
    docker = PrepDocker()
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session
    )
    await worker.run()

    assert factory.created == 1
    assert resolver.holds == []
    assert session.env["UV_OFFLINE"] == "1" and session.env["UV_FROZEN"] == "true"
    cache_dir = Path(session.env["UV_CACHE_DIR"])
    assert cache_dir.name == "cache"
    session_runs = [c for c in docker.calls if "sleep" in c]
    assert session_runs and f"{cache_dir.parent}:{cache_dir.parent}" in session_runs[0]
    flat = " ".join(" ".join(c) for c in session_runs)
    assert "/preps/" not in flat  # the published store is never mounted
    assert not cache_dir.parent.exists()  # the private copy is discarded afterwards
