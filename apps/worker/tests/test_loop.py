"""The supervisor loop against a scripted API, stub Docker and scripted sessions."""

import asyncio
import hashlib
import os
import shutil
import stat
import subprocess
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import argus_worker.loop as loop_module
import httpx2 as httpx
import pytest
from argus_core.accounts import AccountLease
from argus_core.runtime import EcosystemRef, SelectedImage, Selection
from argus_core.tasks import TaskResult
from argus_worker import launch_write
from argus_worker.attempt_dirs import ScrubState, ScrubUnsettled
from argus_worker.loop import Worker
from argus_worker.proxy_ca import ProxyCa
from argus_worker.runner import INSTANCE_LABEL, ContainerSpec, DockerError, Mount
from argus_worker.runtime import RuntimeOutcome
from argus_worker.sessions.base import (
    Call,
    Directive,
    Receipt,
    ScriptedSession,
    Wait,
)
from argus_worker.sessions.wiring import base_env
from argus_worker.workspace import depcache
from argus_worker.workspace.depcache import DepCache, DepScope
from argus_worker.workspace.depprep import DepPrep, PrepFailure
from worker_support import (
    AGENT_TOKEN,
    BOOTSTRAP,
    FakeArgus,
    ScriptedFactory,
    StubDocker,
    err,
    heartbeat_reply,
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


async def test_a_steer_is_acked_once_read_and_withdrawn_when_cancelled() -> None:
    fake = fake_with_task()
    receipts: dict[str, Receipt] = {}
    both = asyncio.Event()

    class Busy(ScriptedSession):
        async def inject(self, message: str, receipt: Receipt | None = None) -> None:
            assert receipt is not None and message not in receipts
            receipts[message] = receipt
            if len(receipts) == 2:
                both.set()

    pending = ["keep", "typo"]
    away = False
    acked: list[str] = []

    def reply(body: dict[str, Any]) -> dict[str, Any]:
        if away:
            raise httpx.ConnectError("no route")
        acked.extend(body["steer_acks"])
        return heartbeat_reply(
            steers=[
                {"id": m, "task_id": "t1", "attempt": 1, "message": m} for m in pending
            ]
        )

    fake.on(HEARTBEAT, reply)

    async def mid_turn() -> None:
        nonlocal away
        await worker.beat()
        await both.wait()
        await worker.beat()  # both are sent again while they wait
        assert acked == []
        pending.remove("typo")
        await worker.beat()
        assert (receipts["keep"].cancelled, receipts["typo"].cancelled) == (False, True)
        receipts["keep"].read()
        away = True
        with pytest.raises(httpx.ConnectError):
            await worker.beat()
        away = False

    acked_at_end: list[str] = []
    fake.hooks[COMPLETE] = lambda: acked_at_end.extend(acked)
    worker, _, _ = make_worker(fake, [Busy([Call(mid_turn), done()])])
    await worker.run()

    # Read in the last turn: the ack goes out before the report that ends the attempt.
    assert acked_at_end == ["keep"]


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


async def test_an_unanswered_question_gives_the_claim_back() -> None:
    fake = fake_with_task()
    session = ScriptedSession([Directive("ask", "which db?"), done()])
    worker, docker, _ = make_worker(fake, [session])
    worker.ask_hold_s = 0

    await worker.run()

    (blocked,) = fake.bodies(BLOCK)
    assert (blocked["attempt"], blocked["reason"]) == (1, "answer_pending")
    assert COMPLETE not in fake.seen() and FAIL not in fake.seen()
    assert any(c[0] in ("stop", "rm") for c in docker.calls)


@pytest.mark.parametrize(
    "refusal",
    [
        err(409, "not_paused", "the claim is not waiting for an answer"),
        err(422, "validation_failed", "reason must be one of ..."),  # an older server
    ],
)
async def test_a_refused_release_keeps_waiting_for_the_answer(refusal: Any) -> None:
    fake = fake_with_task()
    fake.on(BLOCK, refusal)
    session = ScriptedSession([Directive("ask", "which db?"), done("finished")])
    worker, _, _ = make_worker(fake, [session])
    worker.ask_hold_s = 0
    fake.on(HEARTBEAT, steer_once("t1", 1, "use sqlite"))
    fake.hooks[BLOCK] = lambda: asyncio.ensure_future(worker.beat())

    await worker.run()

    assert len(fake.bodies(BLOCK)) == 1
    assert session.injected == ["use sqlite"]
    assert fake.bodies(COMPLETE)[0]["result"]["summary"] == "finished"


async def test_a_question_already_answered_returns_the_answer_and_keeps_the_task() -> (
    None
):
    fake = fake_with_task()
    answered = "already answered (2026-12-01): use sqlite"
    refusal = err(409, "already_answered", answered)
    fake.on(ASK, refusal, refusal)
    asks = [Directive("ask", "which db?"), Directive("ask", "which db?")]
    session = ScriptedSession([*asks, done("finished")])
    worker, _, _ = make_worker(fake, [session])

    await worker.run()

    assert len(session.injected) == 2  # each repeat gets the answer
    assert all(answered in text for text in session.injected)
    assert fake.bodies(COMPLETE)[0]["result"]["summary"] == "finished"
    assert FAIL not in fake.seen()


async def test_only_the_quota_steer_ends_a_quota_pause() -> None:
    class Session(ScriptedSession):
        async def inject(self, message: str, receipt: Receipt | None = None) -> None:
            await super().inject(message, receipt)
            read.put_nowait(message)

        async def apply_lease(self, lease: AccountLease) -> None:
            await super().apply_lease(lease)
            resumed_after.append(list(self.injected))

    read: asyncio.Queue[str] = asyncio.Queue()
    resumed_after: list[list[str]] = []
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    tasks: list[asyncio.Future[None]] = []

    async def message(steer_id: str, text: str, resumes: str | None = None) -> None:
        note = {"id": steer_id, "task_id": "t1", "attempt": 1, "message": text}
        fake.on(
            HEARTBEAT,
            heartbeat_reply(steers=[note | {"actor": "system", "resumes": resumes}]),
        )
        await worker.beat()
        assert await read.get() == text

    async def during_the_pause() -> None:
        await message("s2", "and be brief")
        await message("s3", "quota is back", "quota")

    fake.hooks["POST /accounts/acct-engine/exhausted"] = lambda: tasks.append(
        asyncio.ensure_future(during_the_pause())
    )
    session = Session(
        [
            Call(lambda: message("s1", "use tabs")),  # before the quota
            Directive("quota", "limit"),
            done(),
        ]
    )
    worker, _, _ = make_worker(fake, [session])
    await worker.run()
    await asyncio.gather(*tasks)

    assert resumed_after == [["use tabs", "and be brief", "quota is back"]]
    assert COMPLETE in fake.seen()


@pytest.mark.parametrize("lost", [False, True], ids=["back", "claim-lost"])
async def test_a_report_outlives_a_connection_failure_while_the_claim_stands(
    monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    monkeypatch.setattr(loop_module, "REPORT_RETRY_S", 0.0)
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    tries = 0

    def reply(_body: dict[str, Any]) -> Any:
        nonlocal tries
        tries += 1
        if tries <= 5:  # more than a refused report is retried
            if lost and tries == 2:
                assert worker.current is not None
                worker.current.lost.set()
            raise httpx.ConnectError("connection refused")
        return {}

    fake.on(COMPLETE, reply)
    worker, docker, _ = make_worker(fake, [ScriptedSession([done()])])
    await worker.run()

    assert tries == (2 if lost else 6)
    assert not docker.running_ids
    assert "POST /accounts/release" in fake.seen()
    assert fake.seen().count(CLAIM) == 2  # the worker went on to the next claim


async def test_an_unreachable_argus_ends_the_report_with_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loop_module, "REPORT_RETRY_S", 0.0)
    fake = FakeArgus()
    fake.on(CLAIM, task_json(lease_ttl_s=30))
    now = 0.0

    def reply(_body: dict[str, Any]) -> Any:
        nonlocal now
        now += 20
        raise httpx.ConnectError("connection refused")

    fake.on(COMPLETE, reply)
    worker, docker, _ = make_worker(fake, [ScriptedSession([done()])])
    worker.clock = lambda: now
    await worker.run()

    assert len(fake.bodies(COMPLETE)) == 2 and not docker.running_ids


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
    worker.hooks, worker.dirs.dep_cache = Hooks(), cache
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
        self.prep_pending: dict[str, tuple[str, ...]] = {}

    async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
        if args[0] == "create" and any(a.endswith(":/prep/out") for a in args):
            kept = self.last_id  # a prep container is not the session container
            code, out, err = await super().run(*args)
            self.last_id = kept
            self.prep_pending[out.strip()] = args
            self.prep_calls.append(args)
            return code, out, err
        if args[0] == "start" and args[-1] in self.prep_pending:
            self.calls.append(args)
            if self.fail:
                return 3, "", "index unreachable"
            mounts = {
                self.prep_pending[args[-1]][i + 1].split(":")[1]: Path(
                    self.prep_pending[args[-1]][i + 1].split(":")[0]
                )
                for i, a in enumerate(self.prep_pending[args[-1]])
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
                ref="project-runtime:test",
                id="sha256:" + "a" * 64,
                base_ref="project-runtime:test",
                base_id="sha256:" + "b" * 64,
                platform="linux/amd64",
            ),
            ecosystems=ecosystems,
        )
        self.holds: list[str] = []

    async def prepare(self, task: object) -> RuntimeOutcome:
        return RuntimeOutcome(image="project-runtime:test", selection=self.selection)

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
    fake: FakeArgus | None = None,
    env: dict[str, str] | None = None,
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

    worker, _, factory = make_worker(
        fake or fake_with_task(), [session], docker=docker, **(env or {})
    )
    resolver = StubResolver(ecosystems)
    worker.hooks = Hooks()
    worker.project_runtime = resolver  # type: ignore[assignment] -- stub resolver stands in for the API resolver
    worker.dirs.dep_cache = cache
    worker.dirs.dep_prep = DepPrep(cache, docker, "inst-1")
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
    worker.dirs.dep_cache = DepCache(store)
    worker.dirs.dep_prep = DepPrep(worker.dirs.dep_cache, docker, "inst-1")
    await worker.run()
    assert factory.created == 0
    assert len(resolver.holds) == 1
    assert "ancestor" in resolver.holds[0].lower()


@pytest.mark.parametrize(
    ("broken", "reason"),
    [("missing-ancestor", "ancestor"), ("no-store", "ARGUS_WORKER_SCRATCH_DIR")],
)
async def test_missing_dep_cache_leaves_optional_prep_cold_and_says_so(
    tmp_path: Path, broken: str, reason: str
) -> None:
    docker = PrepDocker()
    session = ScriptedSession([done()])
    fake = fake_with_task()
    worker, factory, resolver = _eco_worker(
        tmp_path,
        docker,
        [EcosystemRef(id="uv", lockfile="uv.lock", required=False)],
        session,
        fake,
    )
    if broken == "no-store":
        worker.dirs.dep_cache = worker.dirs.dep_prep = None
    else:
        worker.dirs.dep_cache = DepCache(tmp_path / broken / "store")
        worker.dirs.dep_prep = DepPrep(worker.dirs.dep_cache, docker, "inst-1")
    await worker.run()
    assert factory.created == 1
    assert resolver.holds == []
    assert session.env.get("UV_OFFLINE") is None
    notes = [
        body["message"]
        for call in set(fake.seen())
        if call.endswith("/progress")
        for body in fake.bodies(call)
    ]
    assert any("uv.lock" in note and reason in note for note in notes)
    assert session.ctx is not None
    assert any("could not prepare" in line for line in session.ctx.prompt.lines)


async def test_a_stopping_worker_cancels_the_preparation_and_clears_its_record(
    tmp_path: Path,
) -> None:
    class HangingPrep(PrepDocker):
        async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
            if args[0] == "start" and args[-1] in self.prep_pending:
                worker.request_stop()
                await asyncio.Event().wait()  # a download that outlives the worker
            return await super().run(*args, **kw)

    docker = HangingPrep()
    worker, factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], ScriptedSession([])
    )  # fmt: skip
    await worker.run()
    assert factory.created == 0 and resolver.holds == []
    assert [c[-1] for c in docker.calls if c[0] == "rm"] == list(docker.prep_pending)
    assert worker.dirs.dep_cache is not None
    assert worker.dirs.dep_cache.launch_tokens("inst-1") == []


async def test_untrusted_scratch_holds_required_prep(tmp_path: Path) -> None:
    docker = PrepDocker()
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session
    )
    victim = tmp_path / "victim"
    victim.mkdir()
    inst = worker.dirs.dep_cache.root / "scratch" / "inst-1"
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
    inst = worker.dirs.dep_cache.root / "scratch" / "inst-1"
    inst.parent.mkdir(parents=True, mode=0o700)
    if inst.exists():
        shutil.rmtree(inst)
    inst.symlink_to(victim)
    await worker.run()
    assert factory.created == 1
    assert resolver.holds == []
    assert session.env.get("UV_OFFLINE") is None


def _session_attempt(session: ScriptedSession) -> Path:
    return Path(session.env["UV_CACHE_DIR"]).parent


def _outside_tree(tmp_path: Path) -> tuple[Path, Path]:
    """A tree outside the attempt that no cleanup may touch."""
    outside = tmp_path / "outside"
    (outside / "locked").mkdir(parents=True)
    victim = outside / "victim"
    victim.write_text("keep")
    victim.chmod(0o444)
    (outside / "locked").chmod(0o500)
    return outside, victim


def _assert_outside_untouched(outside: Path, victim: Path) -> None:
    assert victim.read_text() == "keep"
    assert stat.S_IMODE(victim.stat().st_mode) == 0o444
    assert stat.S_IMODE((outside / "locked").stat().st_mode) == 0o500
    (outside / "locked").chmod(0o700)


async def test_attempt_cleanup_survives_adversarial_entries_after_teardown(
    tmp_path: Path,
) -> None:
    """Symlink swaps, malformed names and worker-owned mode 000 debris are removed
    host-side without following links; nothing outside the attempt changes, and the
    session container is stopped and the leases released before cleanup runs."""
    outside, victim = _outside_tree(tmp_path)
    fake = fake_with_task()
    docker = PrepDocker()
    session = ScriptedSession([])
    seen_at_cleanup: list[list[str]] = []

    def plant() -> None:
        attempt = _session_attempt(session)
        cache = attempt / "cache"
        (cache / "swapped").mkdir()
        (cache / "swapped").rmdir()
        (cache / "swapped").symlink_to(outside)  # dir swapped for a link out
        (cache / "dirlink").symlink_to(outside / "locked")
        (cache / "dangling").symlink_to("/nonexistent/target")
        (cache / "-rf").write_text("x")
        (cache / "new\nline").write_text("x")
        (cache / ("n" * 200)).write_text("x")
        os.mkfifo(cache / "fifo")
        os.link(victim, cache / "hardlink")
        deep = cache / "mode000" / "nested"
        deep.mkdir(parents=True)
        (deep / "f").write_text("x")
        deep.chmod(0)
        (cache / "mode000").chmod(0)

    session.steps = [Call(plant), done()]
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    real = worker.dirs.dep_cache.discard_attempt

    def spy(path: Path) -> frozenset[tuple[int, int]]:
        seen_at_cleanup.append(fake.seen())
        return real(path)

    worker.dirs.dep_cache.discard_attempt = spy  # type: ignore[method-assign] -- stub swapped in for the lifecycle test
    await worker.run()
    attempt = _session_attempt(session)
    assert not attempt.exists()
    _assert_outside_untouched(outside, victim)
    assert stat.S_IMODE(victim.stat().st_mode) == 0o444
    assert session.stopped == 1
    assert "POST /accounts/release" in seen_at_cleanup[0]
    assert not any("--entrypoint" in c for c in docker.calls)  # nothing foreign


async def test_attempt_dir_swapped_for_a_symlink_is_never_followed(
    tmp_path: Path,
) -> None:
    outside, victim = _outside_tree(tmp_path)
    fake = fake_with_task()
    docker = PrepDocker()
    session = ScriptedSession([])

    def swap() -> None:
        attempt = _session_attempt(session)
        shutil.rmtree(attempt)
        attempt.symlink_to(outside)

    session.steps = [Call(swap), done()]
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    await worker.run()
    _assert_outside_untouched(outside, victim)
    assert session.stopped == 1
    assert "POST /accounts/release" in fake.seen()
    assert fake.seen()[-1] == LEAVE


@pytest.mark.parametrize("failure", ["discard", "docker"])
async def test_cleanup_failure_never_skips_teardown_or_lease_release(
    tmp_path: Path, failure: str
) -> None:
    fake = fake_with_task()
    docker = PrepDocker()
    session = ScriptedSession([done()])
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    finished_deps: list[bool] = []
    real_finish = worker.dirs._finish_deps

    async def finish_deps(*args: Any) -> None:
        finished_deps.append(True)
        await real_finish(*args)

    worker.dirs._finish_deps = finish_deps  # type: ignore[method-assign] -- stub swapped in for the lifecycle test

    def boom(path: Path) -> frozenset[tuple[int, int]]:
        raise RuntimeError("cleanup exploded")

    if failure == "discard":
        worker.dirs.dep_cache.discard_attempt = boom  # type: ignore[method-assign] -- stub swapped in for the lifecycle test
    else:
        worker.dirs.dep_cache.discard_attempt = lambda path: frozenset({(4242, 4242)})  # type: ignore[method-assign] -- stub swapped in for the lifecycle test

        async def refuse(*args: str, **kw: object) -> tuple[int, str, str]:
            if args[0] == "create" and "--entrypoint" in args:
                raise DockerError("docker is gone")
            return await PrepDocker.run(docker, *args)

        docker.run = refuse  # type: ignore[method-assign] -- stub swapped in for the lifecycle test
    await worker.run()
    assert session.stopped == 1
    assert "POST /accounts/release" in fake.seen()
    assert fake.seen()[-1] == LEAVE
    assert finished_deps == [True]


_FOREIGN_UID = 1001
_FOREIGN_GID = 4321


def _real_image() -> str | None:
    image = os.environ.get(
        "ARGUS_DEPPREP_TEST_IMAGE", "ghcr.io/astral-sh/uv:python3.12-bookworm"
    )
    if shutil.which("docker") is None:
        return None
    probe = subprocess.run(
        ["docker", "image", "inspect", image], capture_output=True, check=False
    )
    return image if probe.returncode == 0 else None


class RealHelperDocker(PrepDocker):
    """PrepDocker whose one-shot re-own container really runs under docker."""

    def __init__(self, image: str, *, enabled: bool = True) -> None:
        super().__init__()
        self.image = image
        self.enabled = enabled
        self.helper_calls: list[tuple[str, ...]] = []
        self.verbs_at_helper: list[list[str]] = []
        self.real_ids: set[str] = set()

    container = ""

    async def _docker(self, *args: str) -> tuple[int, str, str]:
        proc = await asyncio.to_thread(
            subprocess.run,
            ["docker", *args],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
        if args[0] == "run" and "--entrypoint" not in args:
            self.container = args[args.index("--name") + 1]
        if args[0] == "create" and "--entrypoint" in args:
            self.helper_calls.append(args)
            self.verbs_at_helper.append(self.verbs())
            if not self.enabled:
                return 125, "", "image unavailable"
            real = [self.image if a == "argus-agent:test" else a for a in args]
            code, out, err = await self._docker(*real)
            if code == 0:
                self.real_ids.add(out.strip())
            return code, out, err
        if args[0] == "start" and args[-1] in self.real_ids:
            return await self._docker(*args)
        if args[0] == "ps" and any("label=argus.scrub=" in a for a in args):
            return await self._docker(*args)
        if args[0] == "rm" and set(args[2:]) <= self.real_ids:
            return await self._docker(*args)
        return await super().run(*args)


def _plant_foreign_debris(attempt: Path, image: str, outside: Path) -> None:
    script = (
        "mkdir -p c/mode000/nested c/ro/inner && touch c/mode000/nested/f c/ro/inner/f"
        f" && echo x > 'c/-rf' && ln -s '{outside}' c/link-out && ln -s ../../.. c/up"
        " && chmod 000 c/mode000/nested c/mode000 && chmod 500 c/ro/inner c/ro"
    )
    proc = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            f"{_FOREIGN_UID}:{_FOREIGN_GID}",
            "-v",
            f"{attempt}:{attempt}",
            "-w",
            str(attempt),
            image,
            "sh",
            "-c",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.skipif(os.getuid() == 0, reason="root bypasses uid permission checks")
@pytest.mark.parametrize("helper_works", [True, False])
async def test_dead_container_cross_uid_debris_is_reowned_then_removed(
    tmp_path: Path, helper_works: bool
) -> None:
    image = _real_image()
    if image is None:
        pytest.skip(reason="docker or the prep test image is not available")
    outside, victim = _outside_tree(tmp_path)
    sentinel = tmp_path / "sentinel"
    sentinel.write_text("keep")
    fake = fake_with_task()
    docker = RealHelperDocker(image, enabled=helper_works)
    session = ScriptedSession([])
    cache_dir: list[Path] = []

    def plant() -> None:
        attempt = _session_attempt(session)
        cache_dir.append(attempt)
        sibling = attempt.parent / "sibling-attempt"
        sibling.mkdir()
        (sibling / "keep").write_text("keep")
        _plant_foreign_debris(attempt / "cache", image, outside)

    session.steps = [Call(plant), done()]
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    try:
        await worker.run()
        attempt = cache_dir[0]
        assert session.stopped == 1
        assert fake.seen()[-1] == LEAVE
        assert "POST /accounts/release" in fake.seen()
        assert (attempt.parent / "sibling-attempt" / "keep").read_text() == "keep"
        _assert_outside_untouched(outside, victim)
        assert sentinel.read_text() == "keep"
        owners = {c[c.index("--user") + 1] for c in docker.helper_calls}
        assert owners <= {f"{_FOREIGN_UID}:{_FOREIGN_GID}"}
        assert docker.helper_calls
        for call in docker.helper_calls:
            assert call[-4:] == ("-f", "-R", "a+rwX", "/attempt")
            assert "--network" in call and "--cap-drop" in call
            # the operator's agent image, never the project's session image
            assert "argus-agent:test" in call and "project-runtime:test" not in call
        # the task container was torn down before any helper container started
        assert "kill" in docker.verbs_at_helper[0] or "rm" in docker.verbs_at_helper[0]
        if helper_works:
            assert not attempt.exists()
        else:  # the debris is parked in quarantine, scratch is clean again
            assert not attempt.exists()
            cache = worker.dirs.dep_cache
            (entry,) = cache.quarantine_entries("inst-1", docker.last_id)
            assert entry.is_dir()
            cache.discard_dir(cache.root / "scratch" / "inst-1")  # no longer poisoned
    finally:
        # leave nothing behind for the test runner, whatever happened above
        cache = worker.dirs.dep_cache
        for entry in sorted((cache.root / "quarantine").glob("*/*/*")):
            subprocess.run(
                [
                    "docker", "run", "--rm", "--network", "none",
                    "--user", f"{_FOREIGN_UID}:{_FOREIGN_GID}",
                    "--entrypoint", "chmod", "-v", f"{entry}:/attempt",
                    image, "-f", "-R", "a+rwX", "/attempt",
                ],
                capture_output=True,
                check=False,
            )  # fmt: skip
            shutil.rmtree(entry, ignore_errors=True)


class StateDocker(PrepDocker):
    """PrepDocker whose task container may refuse to die; helper runs can hang."""

    def __init__(self) -> None:
        super().__init__()
        self.alive = False
        self.kill_works = True
        self.hang_helper = False
        self.helper_started = asyncio.Event()
        self.task_name = ""
        self.ps_fails = False
        # a tiny daemon for the one-shot re-own helpers (by `argus.scrub` token)
        self.scrubs: dict[str, str] = {}  # container id -> token
        self.running_scrubs: set[str] = set()
        self.create_started = asyncio.Event()
        self.create_gate: asyncio.Event | None = None
        self.late_creates = 0
        self.hang_create = False
        self.create_mode = "ok"  # ok | transport | raise | rejected
        self.register_on_cancel = True  # False: the abandoned create has not landed yet
        self.pending_tokens: list[str] = []
        self.rm_started = asyncio.Event()
        self.rm_mode = "ok"  # helper removal: ok | hang | error | raise
        self.on_create: Callable[[], None] | None = None
        self.on_start: Callable[[], None] | None = None
        self._scrub_seq = 0

    async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
        if (
            args[0] == "ps"
            and "--no-trunc" in args
            and not any("label=argus.scrub=" in a for a in args)
        ):
            self.calls.append(args)
            if self.ps_fails:
                raise DockerError("docker daemon is gone")
            return 0, (f"{self.last_id}\n" if self.alive else ""), ""
        if (
            args[0] == "inspect"
            and "--type" in args
            and self.alive
            and args[-1] == self.last_id
        ):
            self.calls.append(args)
            return 0, f"{self.last_id}|/{self.task_name}|inst-1|true\n", ""
        if (
            args[0] in ("run", "create")
            and "--label" in args
            and "--entrypoint" not in args
        ):
            self.task_name = args[args.index("--name") + 1]
        if args[0] == "rm" and not self.kill_works:
            self.calls.append(args)  # `docker rm` has no effect: it stays alive
            return 0, "", ""
        if args[0] in ("kill", "rm") and self.last_id in args and self.kill_works:
            self.alive = False
        if args[0] == "create" and "--entrypoint" in args:
            return await self._scrub_create(args)
        if args[0] == "start" and args[-1] in self.scrubs:
            self.calls.append(args)
            self.helper_started.set()
            self.running_scrubs.add(args[-1])
            if self.on_start is not None:
                self.on_start()
            if self.hang_helper:
                await (
                    asyncio.Event().wait()
                )  # the CLI is cancelled; the container runs on
            self.running_scrubs.discard(args[-1])
            return 0, "", ""
        if args[0] == "ps" and any("label=argus.scrub=" in a for a in args):
            self.calls.append(args)
            token = next(a for a in args if "label=argus.scrub=" in a).split("=", 2)[2]
            return (
                0,
                "".join(f"{i}\n" for i, t in self.scrubs.items() if t == token),
                "",
            )
        if args[0] == "rm" and args[-1] in self.scrubs:
            self.calls.append(args)
            self.rm_started.set()
            if self.rm_mode == "hang":
                await asyncio.Event().wait()
            if self.rm_mode == "raise":
                raise DockerError("docker daemon is gone")
            if self.rm_mode == "error":
                return 1, "", "removal of container is already in progress"
            for cid in args[2:]:
                self.scrubs.pop(cid, None)
                self.running_scrubs.discard(cid)
            return 0, "", ""
        return await super().run(*args)


async def _scrub_create(
    self: StateDocker, args: tuple[str, ...]
) -> tuple[int, str, str]:
    self.calls.append(args)
    token = next(a for a in args if a.startswith("argus.scrub=")).split("=", 1)[1]
    self.create_started.set()
    if self.on_create is not None:
        self.on_create()
    if self.create_mode == "transport":  # the client lost the daemon mid-request
        self.pending_tokens.append(token)
        return 1, "", "error during connect: EOF"
    if self.create_mode == "raise":  # the docker client itself blew up
        self.pending_tokens.append(token)
        raise DockerError("docker client crashed")
    if self.create_mode == "rejected":  # the daemon's own, positive refusal
        return 125, "", "docker: Error response from daemon: no such image"

    def register() -> str:
        self._scrub_seq += 1
        cid = f"scrub-{self._scrub_seq}"
        self.scrubs[cid] = token
        return cid

    try:
        if self.hang_create:
            await asyncio.Event().wait()
        if self.create_gate is not None:
            await self.create_gate.wait()
    except asyncio.CancelledError:
        if self.register_on_cancel:
            register()  # the daemon finishes a create whose client went away
            self.late_creates += 1
        else:
            self.pending_tokens.append(token)  # it may still land, any time later
        raise
    return 0, register() + "\n", ""


def _land_late(self: StateDocker, token: str) -> str:
    """The daemon finally completes an abandoned create (never started)."""
    self._scrub_seq += 1
    cid = f"scrub-{self._scrub_seq}"
    self.scrubs[cid] = token
    return cid


StateDocker.land_late = _land_late  # type: ignore[attr-defined] -- split out to keep the class readable
StateDocker._scrub_create = _scrub_create  # type: ignore[attr-defined] -- split out to keep the class readable


async def test_unconfirmed_stop_quarantines_untouched_and_never_destroys(
    tmp_path: Path,
) -> None:
    """The container survives the stop: no delete, no helper, no chmod; the trees are
    moved aside intact, scratch is clean for the next task, and teardown and lease
    release still happened. Once it is really gone, a sweep removes the quarantine."""
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])

    def plant() -> None:
        attempt = _session_attempt(session)
        (attempt / "cache" / "live-write").write_text("still running")
        docker.alive = True
        docker.kill_works = False  # `docker kill`/`rm` have no effect

    session.steps = [Call(plant), done()]
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    await worker.run()
    cache = worker.dirs.dep_cache
    attempt = _session_attempt(session)
    assert session.stopped == 1
    assert "POST /accounts/release" in fake.seen()
    assert fake.seen()[-1] == LEAVE
    assert not attempt.exists()
    assert not any("--entrypoint" in c for c in docker.calls)
    (key,) = cache.quarantine_keys("inst-1")
    entries = cache.quarantine_entries("inst-1", key)
    live = [e / "cache" / "live-write" for e in entries]
    assert [p.read_text() for p in live if p.exists()] == ["still running"]
    cache.discard_dir(cache.root / "scratch" / "inst-1")  # scratch not poisoned
    # the container finally dies: the next sweep may delete the quarantine
    docker.alive = False
    await worker.dirs._sweep_quarantine()
    assert cache.quarantine_keys("inst-1") == []


class LaunchDocker(StateDocker):
    """A daemon whose session `docker run -d` can go wrong: it hangs until its client
    is cancelled, fails with or without the daemon's own error response, and a
    container whose launch outcome was never reported may land much later."""

    LABEL = "argus.worker.launch="

    def __init__(self) -> None:
        super().__init__()
        self.launch_mode = "ok"  # ok | hang | cli_error | daemon_error
        self.run_started = asyncio.Event()
        self.land_on_cancel = False
        self.on_run: Callable[[tuple[str, ...]], None] | None = None
        self.launches: dict[str, str] = {}  # launch token -> container name
        self.landed: dict[str, str] = {}  # container id -> launch token
        self.run_calls = 0
        self.hang_verbs: set[str] = set()  # verbs that hang on a landed container
        self.hang_start = False
        self.prep_create_mode = "ok"  # ok | hang | transport (prep containers only)
        self.hang_prep_start = False
        self.hang_prep_label_lookup = False
        self.prep_label_lookup = asyncio.Event()
        self.hang_prep_verbs: set[str] = set()  # hang on prep containers only
        self.prep_ps_exit_code: int | None = None  # fail-closed listing for recovery ps
        self.prep_tokens: dict[str, str] = {}  # launch token -> prep container name
        self.hung = asyncio.Event()  # a hung docker call is in flight
        self.hang_mounts = False
        self.inflight = 0  # docker clients started and not yet finished or reaped

    def land(self, token: str, *, running: bool = True) -> str:
        """The daemon finally creates (and starts) a container whose launch was
        abandoned. It carries the launch label and the instance label."""
        cid = f"{0xABC000 + len(self.landed):064x}"
        self.by_id[cid] = (self.launches[token], "inst-1")
        self.landed[cid] = token
        if running:
            self.running_ids.add(cid)
        self.launch_by_id[cid] = token
        return cid

    def land_prep(self, token: str) -> str:
        """The daemon finally creates and starts a prep container whose create the
        client gave up on: it mounts the per-run directory."""
        cid = f"{0xDEF000 + len(self.landed):064x}"
        self.by_id[cid] = (self.prep_tokens[token], "inst-1")
        self.landed[cid] = token
        self.launch_by_id[cid] = token
        self.running_ids.add(cid)
        return cid

    async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
        verb = args[0]
        if verb == "create" and any(a.endswith(":/prep/out") for a in args):
            token = next(a for a in args if a.startswith(self.LABEL))[len(self.LABEL) :]
            self.prep_tokens[token] = args[args.index("--name") + 1]
            if self.prep_create_mode == "hang":
                self.calls.append(args)
                self.inflight += 1
                self.hung.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    self.inflight -= 1
            if self.prep_create_mode == "transport":
                self.calls.append(args)
                return 1, "", "error during connect: EOF"
            result = await super().run(*args)
            if result[0] == 0:
                self.landed[result[1].strip()] = token
            return result
        if verb == "start" and self.hang_prep_start and args[-1] in self.prep_pending:
            self.calls.append(args)
            self.inflight += 1
            self.hung.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.inflight -= 1
        if args[-1] not in self.prep_pending and (
            (verb == "start" and self.hang_start)
            or (
                verb == "inspect"
                and self.hang_mounts
                and any(".Mounts" in a for a in args)
            )
        ):
            self.calls.append(args)
            self.inflight += 1
            self.hung.set()
            try:
                await asyncio.Event().wait()  # cancelled when the caller gives up
            finally:
                self.inflight -= 1
        if verb in self.hang_prep_verbs and args[-1] in self.prep_pending:
            self.calls.append(args)
            self.inflight += 1
            self.hung.set()
            try:
                await asyncio.Event().wait()  # cancelled when the caller gives up
            finally:
                self.inflight -= 1
        if (
            verb in self.hang_verbs
            and args[-1] in self.landed
            and args[-1] not in self.prep_pending
        ):
            self.calls.append(args)
            self.inflight += 1
            self.hung.set()
            try:
                await asyncio.Event().wait()  # cancelled when the caller gives up
            finally:
                self.inflight -= 1
        if (
            verb == "create"
            and "--entrypoint" not in args
            and not any(a.endswith(":/prep/out") for a in args)
            and self.launch_mode != "ok"
        ):
            self.calls.append(args)
            self.run_calls += 1
            token = next(a for a in args if a.startswith(self.LABEL))[len(self.LABEL) :]
            self.launches[token] = args[args.index("--name") + 1]
            if self.on_run is not None:
                self.on_run(args)
            self.run_started.set()
            if self.launch_mode == "hang":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if self.land_on_cancel:
                        self.land(token)
                    raise
            if self.launch_mode == "daemon_error":
                return 125, "", "docker: Error response from daemon: Conflict."
            return 125, "", "error: connection reset by peer"
        if (
            verb == "create"
            and "--entrypoint" not in args
            and not any(a.endswith(":/prep/out") for a in args)
        ):
            self.run_calls += 1
            token = next((a for a in args if a.startswith(self.LABEL)), "")[
                len(self.LABEL) :
            ]
            if token:
                self.launches[token] = args[args.index("--name") + 1]
            if self.on_run is not None:
                self.on_run(args)
            result = await super().run(*args)
            if token and result[0] == 0:
                self.landed[result[1].strip()] = token  # findable by its launch label
            return result
        if verb == "ps" and any(a.startswith(f"label={self.LABEL}") for a in args):
            if self.hang_prep_label_lookup:
                self.calls.append(args)
                self.prep_label_lookup.set()
                self.inflight += 1
                self.hung.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    self.inflight -= 1
            self.calls.append(args)
            want = next(a for a in args if a.startswith(f"label={self.LABEL}"))
            token = want.split("=", 2)[2]
            inst = "inst-1"
            inst_f = next(
                (a for a in args if a.startswith(f"label={INSTANCE_LABEL}=")), None
            )
            if inst_f is not None:
                inst = inst_f.split("=", 2)[2]
            body = "".join(
                f"{i}\n"
                for i, t in self.landed.items()
                if t == token and self.by_id.get(i, ("", ""))[1] == inst
            )
            if self.prep_ps_exit_code is not None and inst_f is not None:
                return self.prep_ps_exit_code, body, "listing incomplete"
            return 0, body, ""
        if verb == "ps" and any(
            s in args for s in ("status=running", "status=paused", "status=restarting")
        ):
            self.calls.append(args)
            _, out, _ = await super().run(*args)
            want_inst = "inst-1"
            inst_f = next(
                (a for a in args if a.startswith(f"label={INSTANCE_LABEL}=")), None
            )
            if inst_f is not None:
                want_inst = inst_f.split("=", 2)[2]
            return (
                0,
                out
                + "".join(
                    f"{i}\n"
                    for i in self.running_ids
                    if i in self.landed and self.by_id.get(i, ("", ""))[1] == want_inst
                ),
                "",
            )
        if verb in ("kill", "rm"):
            for ref in args[1:]:
                if ref in self.landed:
                    self.running_ids.discard(ref)
        return await super().run(*args)


def _sentinel_on_run(cache_root: Path) -> Callable[[tuple[str, ...]], None]:
    """When the launch begins, write a file into every attempt directory mounted."""

    def plant(args: tuple[str, ...]) -> None:
        for i, a in enumerate(args):
            if a == "-v" and f"{cache_root}/scratch/" in args[i + 1]:
                (Path(args[i + 1].split(":")[0]) / "sentinel").write_text("keep")

    return plant


def _planted(cache: DepCache) -> list[Path]:
    return [p for p in cache.root.rglob("sentinel") if p.is_file()]


def _launch_worker(
    tmp_path: Path, docker: LaunchDocker, session: ScriptedSession, fake: FakeArgus
) -> Worker:
    worker, _f, _r = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    docker.on_run = _sentinel_on_run(worker.dirs.dep_cache.root)  # type: ignore[union-attr] -- cache is set by _eco_worker
    return worker


@pytest.mark.parametrize("mode", ["cancel", "cli_error"])
async def test_a_launch_that_returned_no_id_keeps_the_attempt_until_the_container_is_seen(
    tmp_path: Path, mode: str
) -> None:
    """`docker run` was cancelled or died without an id (and its name is absent): the
    daemon may still create and start the container. Nothing of the mounted attempt
    is read, deleted or harvested; it is parked untouched and scratch stays blocked,
    in this worker and after a restart, until the container shows up by its launch
    label; then it is stopped by id (never by name) and only then is the attempt
    removed. A same-named foreign container is never touched."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.launch_mode = "hang" if mode == "cancel" else "cli_error"
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    sibling_launch = cache.root / "launches" / "inst-1"
    running = asyncio.ensure_future(worker.run())
    await docker.run_started.wait()
    if mode == "cancel":
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        await running
    (token,) = cache.launch_tokens("inst-1")  # durable, written before `docker run`
    assert sibling_launch.is_dir()
    assert [p.read_text() for p in _planted(cache)] == ["keep"] * len(_planted(cache))
    assert _planted(cache)  # moved aside intact, not deleted
    assert not any(p.is_relative_to(cache.root / "scratch") for p in _planted(cache))
    assert _destructive_targets(docker) == set()  # nothing killed or removed by name
    mark = len(docker.calls)

    foreign = "f" * 64  # same name, no launch label, someone else's instance
    docker.by_id[foreign] = (docker.launches[token], "someone-else")
    docker.running_ids.add(foreign)
    for w in (worker, _restart(tmp_path, docker, cache.root)):  # absence proves nothing
        assert not await w.dirs._scratch_is_idle()
        await w.dirs._sweep_quarantine()
        assert _planted(cache)
    assert cache.launch_tokens("inst-1") == [token]
    assert _destructive_targets(docker, mark) == set()

    late = docker.land(token)  # the daemon finally starts it
    restarted = _restart(tmp_path, docker, cache.root)
    docker.running_ids.discard(foreign)  # (the foreign one is not ours to wait for)
    await restarted.dirs._sweep_quarantine()
    assert _destructive_targets(docker, mark) == {late}  # by id, only the late one
    assert foreign in docker.by_id and docker.by_id[foreign][1] == "someone-else"
    assert cache.launch_tokens("inst-1") == []
    assert not _planted(cache)  # now provably stopped: really cleaned


async def test_a_launch_seen_during_cleanup_is_stopped_by_id_and_cleaned(
    tmp_path: Path,
) -> None:
    """Cancelled, but the container is already visible by its launch label when the
    worker looks: it is stopped by id, then the attempt is removed normally."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.launch_mode = "hang"
    docker.land_on_cancel = True
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    running = asyncio.ensure_future(worker.run())
    await docker.run_started.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    session_landed = [c for c, t in docker.landed.items() if t in docker.launches]
    (late,) = session_landed
    assert _destructive_targets(docker) == {late}
    assert late not in docker.running_ids
    assert cache.launch_tokens("inst-1") == []
    assert not _planted(cache)


async def test_a_daemon_error_response_settles_the_launch(tmp_path: Path) -> None:
    """The daemon answered with an error: nothing can appear later, so the record is
    dropped and the attempt is cleaned like any other failed start."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.launch_mode = "daemon_error"
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    assert docker.run_calls == 1
    assert cache.launch_tokens("inst-1") == []
    assert not _planted(cache)
    assert await worker.dirs._scratch_is_idle()


async def test_a_launch_that_cannot_be_recorded_is_never_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No durable record, no `docker run`: there is no unknown launch to protect, and
    the attempt is cleaned normally."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.launch_mode = "cli_error"
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None

    real_begin = cache.launch_begin

    def refuse(instance: str, token: str) -> None:
        if not _preps_done(docker):  # the prep runs are recorded normally
            return real_begin(instance, token)
        raise OSError(5, "EIO writing the launch record")

    monkeypatch.setattr(cache, "launch_begin", refuse)
    await worker.run()
    assert docker.run_calls == 0 and not docker.launches
    assert cache.launch_tokens("inst-1") == []
    assert not _planted(cache) and await worker.dirs._scratch_is_idle()
    assert "POST /tasks/{id}/fail" in fake.seen()  # the task failed, loudly


async def test_a_successful_launch_drops_its_record_and_runs_normally(
    tmp_path: Path,
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    (run,) = _session_creates(docker)
    assert any(a.startswith(LaunchDocker.LABEL) for a in run)  # found without its id
    assert session.stopped == 1
    assert cache.launch_tokens("inst-1") == []
    assert await worker.dirs._scratch_is_idle()


def _fail_nth_fsync_under(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    top: str,
    nth: int,
    armed: Callable[[], bool] = lambda: True,
) -> list[str]:
    """Make the `nth` directory fsync below `<root>/<top>` fail with EIO; returns the
    log of such fsyncs (store-relative) so a test can see what was reached."""
    real = os.fsync
    seen: list[str] = []

    def fsync(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if (
            armed()
            and path.is_dir()
            and (path == root / top or (root / top) in path.parents)
        ):
            seen.append(str(path.relative_to(root)))
            if len(seen) == nth:
                raise OSError(5, "EIO")
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    return seen


@pytest.mark.parametrize("nth", [1, 2, 3, 4])
async def test_a_launch_record_not_durable_at_any_level_blocks_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nth: int
) -> None:
    """An fsync error on any directory of the launch record (a new ancestor, its
    parent, the record itself) means no `docker run`; nothing half-made is left, so
    scratch is not blocked either, and the attempt is cleaned normally."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.launch_mode = "cli_error"
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    session_launch = {"now": False}
    real_begin = cache.launch_begin

    def begin(instance: str, token: str) -> None:
        if _preps_done(docker):  # from the session's own launch record on
            session_launch["now"] = True
        real_begin(instance, token)

    monkeypatch.setattr(cache, "launch_begin", begin)
    _fail_nth_fsync_under(
        monkeypatch, cache.root, "launches", nth, armed=lambda: session_launch["now"]
    )
    await worker.run()
    assert docker.run_calls == 0 and not docker.launches
    assert cache.launch_tokens("inst-1") == []
    assert "POST /tasks/{id}/fail" in fake.seen()
    assert not _planted(cache) and await worker.dirs._scratch_is_idle()


async def test_a_crash_image_after_the_launch_record_holds_the_whole_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Freeze the disk at the instant `docker run` is issued: the record and every
    directory above it were fsynced (child before parent, top-down) by then, so the
    image a crash leaves holds the record, and a restarted worker on that image keeps
    scratch blocked until the container shows up by its label."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.launch_mode = "cli_error"
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    real = os.fsync
    synced: list[str] = []

    def fsync(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path.is_dir():
            synced.append(
                str(path.relative_to(cache.root)) if path != cache.root else "."
            )
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    frozen: dict[str, object] = {}
    inner = docker.on_run

    def at_run(args: tuple[str, ...]) -> None:
        frozen["synced"] = list(synced)
        frozen["store"] = tmp_path / "image"
        shutil.copytree(cache.root, frozen["store"], symlinks=True)  # type: ignore[arg-type] -- a Path
        if inner is not None:
            inner(args)

    docker.on_run = at_run
    await worker.run()
    (token,) = cache.launch_tokens("inst-1")
    flushed = frozen["synced"]
    assert isinstance(flushed, list)
    chain = ["launches", ".", "launches/inst-1", "launches", f"launches/inst-1/{token}"]
    assert flushed.index("launches") < flushed.index("launches/inst-1")
    assert flushed[-1] == "launches/inst-1"  # the record's own entry, before the run
    assert {"launches", "launches/inst-1"} <= set(flushed) and chain[0] in flushed
    monkeypatch.setattr(os, "fsync", real)
    image = frozen["store"]
    assert isinstance(image, Path)
    restarted = _restart(tmp_path, docker, image)
    assert (image / "launches" / "inst-1" / token).is_dir()
    assert (
        not await restarted.dirs._scratch_is_idle()
    )  # unresolved: blocked after restart
    late = docker.land(token)  # it shows up: stopped by id, the record is dropped
    assert await restarted.dirs._scratch_is_idle()
    assert late not in docker.running_ids
    assert not (image / "launches" / "inst-1" / token).exists()


def _mount_worker(
    tmp_path: Path, docker: LaunchDocker, workspaces: Path, fake: FakeArgus
) -> tuple[Worker, ScriptedSession]:
    session = ScriptedSession([done()])
    worker, _f, _r = _eco_worker(
        tmp_path,
        docker,
        [EcosystemRef(id="uv", lockfile="uv.lock")],
        session,
        fake,
        env={"ARGUS_WORKSPACES_ROOT": str(workspaces)},
    )
    return worker, session


def _canary(worker: Worker) -> Path:
    """A file in the private store that no task, and no mount, may ever reach."""
    cache = worker.dirs.dep_cache
    assert cache is not None
    cache.use_store()
    canary = cache.root / "canary"
    canary.write_text("private")
    return canary


@pytest.mark.parametrize("target", ["store", "safe-sibling"])
async def test_a_workspace_source_that_is_a_symlink_starts_nothing(
    tmp_path: Path, target: str
) -> None:
    """`<workspaces root>/<instance>` is what Docker bind-mounts; as a symlink it is
    followed by the daemon to wherever it points (the private store, or any other
    place that can be retargeted later). It is refused before any launch."""
    fake = fake_with_task()
    docker = LaunchDocker()
    ws = tmp_path / "ws"
    ws.mkdir()
    worker, _session = _mount_worker(tmp_path, docker, ws, fake)
    canary = _canary(worker)
    cache = worker.dirs.dep_cache
    assert cache is not None
    aim = cache.root if target == "store" else tmp_path / "elsewhere"
    aim.mkdir(exist_ok=True)
    (ws / "inst-1").symlink_to(aim, target_is_directory=True)
    await worker.run()
    assert docker.run_calls == 0 and not _session_creates(docker)
    assert "POST /tasks/{id}/fail" in fake.seen()
    assert canary.read_text() == "private"
    assert cache.launch_tokens("inst-1") == []  # nothing was ever recorded to launch


async def test_an_aliased_workspaces_root_that_resolves_into_the_store_is_refused(
    tmp_path: Path,
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    ws = tmp_path / "ws-alias"
    worker, _session = _mount_worker(tmp_path, docker, ws, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    canary = _canary(worker)
    ws.symlink_to(cache.root, target_is_directory=True)  # the root is an alias of it
    (cache.root / "inst-1").mkdir()  # a real directory, but inside the store
    await worker.run()
    assert docker.run_calls == 0
    assert canary.read_text() == "private"


@pytest.mark.parametrize("alias", [False, True])
async def test_a_real_sibling_workspace_source_runs_normally(
    tmp_path: Path, alias: bool
) -> None:
    """Positive: a real directory beside the store, reached directly or through an
    aliased (symlinked) parent, still works and the daemon reports what was checked."""
    fake = fake_with_task()
    docker = LaunchDocker()
    real = tmp_path / "real-ws"
    (real / "inst-1").mkdir(parents=True)
    ws = tmp_path / "ws-link"
    if alias:
        ws.symlink_to(real, target_is_directory=True)
    worker, session = _mount_worker(tmp_path, docker, ws if alias else real, fake)
    await worker.run()
    assert docker.run_calls == 1 and session.stopped == 1
    assert "POST /tasks/{id}/fail" not in fake.seen()


@pytest.mark.parametrize("which", ["workspace", "ca"])
async def test_a_bind_source_another_user_could_retarget_creates_nothing(
    tmp_path: Path, which: str
) -> None:
    """Docker resolves a bind source by name at start, after every check this worker
    can make. A source whose name someone else may replace is refused up front."""
    fake = fake_with_task()
    docker = LaunchDocker()
    ws = tmp_path / "ws"
    (ws / "inst-1").mkdir(parents=True)
    worker, session = _mount_worker(tmp_path, docker, ws, fake)
    shared = ws if which == "workspace" else tmp_path / "ca-parent"
    shared.mkdir(exist_ok=True)
    shared.chmod(0o777)
    if which == "ca":
        worker.ca = ProxyCa(shared / "ca")
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    assert _session_creates(docker) == [] and not session.started
    assert "POST /tasks/{id}/fail" in fake.seen()
    assert cache.launch_tokens("inst-1") == []


@pytest.mark.parametrize(
    "layout",
    ["separate", "in-mount", "other-instance", "link-into-mount", "link-in-mount"],
)
async def test_a_task_with_the_worker_uid_cannot_retarget_the_ca_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    """A task shares the worker's uid but not its view of the host: it can replace any
    name inside a mounted workspace, of its own or another instance. At the moment
    Docker would resolve the CA source (start), such a task points every name it can
    write at the private store. A CA path that crosses a workspace creates nothing; a
    separate one launches and still means the CA. The refresh at startup already refuses
    such a path; it is replaced here so the launch check is tested on its own."""
    fake = fake_with_task()
    docker = LaunchDocker()
    ws = tmp_path / "ws"
    mounted = ws / ("inst-2" if layout == "other-instance" else "inst-1")
    mounted.mkdir(parents=True)
    (ws / "inst-1").mkdir(exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    directory = mounted / "ca"
    if layout == "separate":
        directory = outside / "ca"
    elif layout == "link-into-mount":
        (outside / "alias").symlink_to(mounted)
        directory = outside / "alias" / "ca"
    elif layout == "link-in-mount":
        (mounted / "ca").symlink_to(outside)
        directory = mounted / "ca" / "real"
    worker, session = _mount_worker(tmp_path, docker, ws, fake)
    worker.ca = ca = ProxyCa(directory)

    async def in_place(*_args: object) -> bool:
        directory.mkdir(parents=True, exist_ok=True)
        ca.path.write_text("ca")
        return True

    monkeypatch.setattr(ca, "refresh", in_place)
    cache = worker.dirs.dep_cache
    assert cache is not None
    cache.use_store()
    loot = cache.root / "loot"
    (loot / "real").mkdir(parents=True)
    for private in (loot, loot / "real"):
        (private / "proxy-ca.pem").write_text("private")
    resolved: list[str] = []
    begin = worker.runner.begin

    async def begin_after_the_swap(container_id: str) -> None:
        name = mounted / "ca"
        if name.is_symlink() or name.exists():
            name.rename(mounted / "moved")
        name.symlink_to(loot, target_is_directory=True)
        resolved.append(os.path.realpath(directory / "proxy-ca.pem"))
        await begin(container_id)

    monkeypatch.setattr(worker.runner, "begin", begin_after_the_swap)
    await worker.run()
    if layout == "separate":
        assert resolved == [str(directory / "proxy-ca.pem")]
        (args,) = _session_creates(docker)
        assert any(a.startswith(f"{directory}/proxy-ca.pem:") for a in args)
        assert session.stopped == 1 and "POST /tasks/{id}/fail" not in fake.seen()
        return
    assert resolved == []  # on a start, this is the path the daemon would have mounted
    assert _session_creates(docker) == [] and not session.started
    assert "POST /tasks/{id}/fail" in fake.seen()
    assert cache.launch_tokens("inst-1") == []


async def test_a_source_retargeted_after_validation_never_runs_the_image(
    tmp_path: Path,
) -> None:
    """The directory is valid when checked and becomes a symlink to the store before
    the daemon resolves it. The container is only *created*: the daemon's report of
    what it bound is compared with what was validated before any image code (a
    hostile entrypoint) can run; on a mismatch it is removed by id, never started."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.launch_mode = "ok"
    ws = tmp_path / "ws"
    (ws / "inst-1").mkdir(parents=True)
    worker, session = _mount_worker(tmp_path, docker, ws, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    canary = _canary(worker)

    def swap(args: tuple[str, ...]) -> None:
        (ws / "inst-1").rmdir()
        (ws / "inst-1").symlink_to(cache.root, target_is_directory=True)

    docker.on_run = swap
    await worker.run()
    assert docker.run_calls == 1
    assert _session_started(docker) == []  # the image's entrypoint never ran
    assert session.stopped == 0 and not session.started  # no task ran
    (cid,) = _session_ids(docker)
    assert _destructive_targets(docker) == {cid}
    assert cid not in docker.by_id  # removed, and confirmed gone
    assert cache.launch_tokens("inst-1") == []
    assert "POST /tasks/{id}/fail" in fake.seen()
    assert canary.read_text() == "private"


async def test_a_valid_launch_validates_the_created_container_before_starting_it(
    tmp_path: Path,
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    ws = tmp_path / "ws"
    (ws / "inst-1").mkdir(parents=True)
    worker, session = _mount_worker(tmp_path, docker, ws, fake)
    await worker.run()
    (cid,) = _session_ids(docker)
    assert _session_started(docker) == [cid] and session.stopped == 1
    order = [
        "create" if c[0] == "create" else "mounts" if c[0] == "inspect" else "start"
        for c in docker.calls
        if (c[0] == "create" and c in _session_creates(docker))
        or (c[0] == "inspect" and ".Mounts" in " ".join(c) and c[-1] == cid)
        or (c[0] == "start" and c[-1] == cid)
    ]
    assert order == ["create", "mounts", "start"]


@pytest.mark.parametrize("hang", ["mounts", "start"])
async def test_cancelled_between_create_and_start_removes_the_container_by_id(
    tmp_path: Path, hang: str
) -> None:
    """Cancelled while the created container's mounts are being read, or while its
    start is in flight: the outcome of a start is unknown, so the container is removed
    by its exact id and confirmed gone (it cannot start later); only then is the
    attempt cleaned. The image never reached a running state on the first path."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_mounts = hang == "mounts"
    docker.hang_start = hang == "start"
    ws = tmp_path / "ws"
    (ws / "inst-1").mkdir(parents=True)
    worker, _session = _mount_worker(tmp_path, docker, ws, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    task = asyncio.ensure_future(worker.run())
    await docker.hung.wait()  # the hung docker call is in flight
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (cid,) = _session_ids(docker)
    assert docker.inflight == 0  # the hung client was cancelled and reaped
    assert _session_started(docker) == []
    assert _destructive_targets(docker) == {cid}
    assert cid not in docker.by_id
    assert cache.launch_tokens("inst-1") == []


async def test_repeated_cancel_during_start_never_cleans_unconfirmed_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("argus_worker.attempt_dirs._DISCARD_TIMEOUT_S", 0.05)
    monkeypatch.setattr("argus_worker.attempt_dirs._LAUNCH_STOP_TIMEOUT_S", 0.05)
    monkeypatch.setattr("argus_worker.attempt_dirs._LAUNCH_REAP_TIMEOUT_S", 0.3)
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_start = True
    docker.hang_verbs = {"rm"}
    ws = tmp_path / "ws"
    (ws / "inst-1").mkdir(parents=True)
    worker, _session = _mount_worker(tmp_path, docker, ws, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    docker.on_run = _sentinel_on_run(cache.root)
    task = asyncio.create_task(worker.run())
    await docker.hung.wait()
    docker.hung.clear()
    task.cancel()
    await docker.hung.wait()  # removal is in flight
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cache.launch_tokens("inst-1")
    assert "leftover" in cache.quarantine_keys("inst-1")
    assert list(cache.root.rglob("sentinel"))
    restarted = _restart(tmp_path, docker, cache.root)
    await restarted.dirs._sweep_quarantine()
    assert list(cache.root.rglob("sentinel"))
    assert not await restarted.dirs._launches_resolved()


async def test_a_start_that_times_out_is_removed_by_id_and_fails_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_start = True
    monkeypatch.setattr("argus_worker.loop._START_TIMEOUT_S", 0.05)
    ws = tmp_path / "ws"
    (ws / "inst-1").mkdir(parents=True)
    worker, session = _mount_worker(tmp_path, docker, ws, fake)
    await worker.run()
    (cid,) = _session_ids(docker)
    assert docker.inflight == 0 and _session_started(docker) == []
    assert _destructive_targets(docker) == {cid}
    assert cid not in docker.by_id and not session.started
    assert "POST /tasks/{id}/fail" in fake.seen()


async def test_an_unconfirmed_removal_keeps_the_record_and_the_attempt_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mismatching container cannot be removed (the daemon hangs on rm): it is
    stopped (never started), but nothing proves it gone, so the launch record stays,
    the mounted attempt is not cleaned and scratch stays blocked, also after a
    restart, until a later pass removes it by id."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_verbs = {"rm"}
    _short_recovery_timeouts(monkeypatch)
    ws = tmp_path / "ws"
    (ws / "inst-1").mkdir(parents=True)
    worker, session = _mount_worker(tmp_path, docker, ws, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    docker.on_run = _sentinel_on_run(cache.root)
    other = ws / "other"
    other.mkdir()

    def swap(args: tuple[str, ...]) -> None:
        _sentinel_on_run(cache.root)(args)
        (ws / "inst-1").rmdir()
        (ws / "inst-1").symlink_to(other, target_is_directory=True)  # not the root

    docker.on_run = swap
    await worker.run()
    (cid,) = _session_ids(docker)
    assert (
        _session_started(docker) == [] and docker.inflight == 0 and not session.started
    )
    assert len(cache.launch_tokens("inst-1")) == 1
    assert _planted(cache) and not await worker.dirs._scratch_is_idle()
    restarted = _restart(tmp_path, docker, cache.root)
    assert not await restarted.dirs._scratch_is_idle()
    assert _planted(cache)
    docker.hang_verbs = set()  # the daemon recovers
    assert await restarted.dirs._scratch_is_idle()
    await restarted.dirs._sweep_quarantine()
    assert cid not in docker.by_id and cache.launch_tokens("inst-1") == []
    assert not _planted(cache) and _session_started(docker) == []


@pytest.mark.parametrize("verb", ["kill", "rm", "wait"])
async def test_a_hung_docker_stop_during_launch_recovery_is_bounded_and_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """The launch left a container visible by its label and the stop of it hangs
    (kill, rm or wait). Recovery is bounded: the hung docker client is cancelled and
    reaped (none left running), the worker moves on (task failed, leases released,
    later work not blocked on it), and the attempt is cleaned only if the container
    is then proved stopped by id. A container that cannot be proved stopped keeps its
    record, the mounted directories untouched and scratch blocked, across a restart,
    until a later pass recovers it. Unrelated containers are never touched."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.launch_mode = "cli_error"
    docker.hang_verbs = {verb}
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    worker.settings = replace(worker.settings, stop_grace_s=0)
    monkeypatch.setattr("argus_worker.attempt_dirs._LAUNCH_STOP_TIMEOUT_S", 0.05)
    monkeypatch.setattr("argus_worker.attempt_dirs._LAUNCH_REAP_TIMEOUT_S", 0.5)
    plant = docker.on_run
    landed: list[str] = []

    def at_run(args: tuple[str, ...]) -> None:
        if plant is not None:
            plant(args)
        token = next(a for a in args if a.startswith(LaunchDocker.LABEL))
        landed.append(docker.land(token[len(LaunchDocker.LABEL) :]))  # it started

    docker.on_run = at_run
    bystander = "b" * 64  # another attempt's container of this instance, same daemon
    docker.by_id[bystander] = ("argus-inst-1-other-9", "inst-1")
    docker.running_ids.add(bystander)
    await worker.run()
    (late,) = landed
    assert docker.inflight == 0  # every hung docker client was cancelled and reaped
    assert "POST /tasks/{id}/fail" in fake.seen() and fake.seen()[-1] == LEAVE
    touched = _destructive_targets(docker)
    assert touched <= {late} and bystander in docker.running_ids
    stopped = late not in docker.running_ids  # kill got through unless it was the hang
    if verb == "rm":
        assert stopped  # the kill went through, but nothing proves it removed
        # unconfirmed: the record stays, the mounted attempt is parked untouched
        assert len(cache.launch_tokens("inst-1")) == 1
        assert _planted(cache) and not await worker.dirs._scratch_is_idle()
        restarted = _restart(tmp_path, docker, cache.root)
        assert (
            not await restarted.dirs._scratch_is_idle()
        )  # still blocked after restart
        assert _planted(cache) and docker.inflight == 0
        docker.hang_verbs = set()  # the daemon recovers
        assert await restarted.dirs._scratch_is_idle()
        await restarted.dirs._sweep_quarantine()
        assert cache.launch_tokens("inst-1") == []
        assert not _planted(cache)
        assert late not in docker.running_ids
    else:
        # `rm -f` itself kills and removes: gone, proved by id, whatever hung before
        assert stopped and late not in docker.by_id
        assert cache.launch_tokens("inst-1") == []
        assert not _planted(cache) and await worker.dirs._scratch_is_idle()
    assert bystander in docker.running_ids and bystander in docker.by_id


def _prep_run_dirs(cache: DepCache) -> list[Path]:
    return list(cache.root.glob("preps/*/uv/tmp/*"))


def _prep_out_creates(docker: PrepDocker) -> list[tuple[str, ...]]:
    return [
        c
        for c in docker.calls
        if c[0] == "create" and any(a.endswith(":/prep/out") for a in c)
    ]


def _prep_is_probe(create_args: tuple[str, ...]) -> bool:
    return "--network" in create_args and "none" in create_args


def _digest_published_dirs(cache: DepCache) -> list[Path]:
    return [
        p
        for p in cache.root.glob("preps/*/uv/*")
        if p.is_dir() and p.name not in ("tmp", ".lock")
    ]


def _short_recovery_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a daemon that hangs until its client gives up: recovery gives up at once."""
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_REMOVE_TIMEOUT_S", 0.05)
    monkeypatch.setattr("argus_worker.attempt_dirs._DISCARD_TIMEOUT_S", 0.05)
    monkeypatch.setattr("argus_worker.attempt_dirs._LAUNCH_STOP_TIMEOUT_S", 0.05)
    monkeypatch.setattr("argus_worker.attempt_dirs._LAUNCH_REAP_TIMEOUT_S", 0.5)


def _prep_worker(
    tmp_path: Path, docker: LaunchDocker, fake: FakeArgus
) -> tuple[Worker, StubResolver, ScriptedFactory]:
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    return worker, resolver, factory


@pytest.mark.parametrize("mode", ["hang", "transport"])
async def test_a_prep_create_that_lands_late_is_never_cleaned_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """The daemon has not answered the prep container's create (no answer in time, or
    a lost connection) and nothing is visible by its label: it may still be created and
    start, mounting the per-run directory. That directory is left exactly as it is, the
    durable launch record stands (also after a restart) and later preps and scratch
    cleanup stay blocked; the task is held and its leases released. When the container
    finally appears it is removed by its id, never anyone else's, and only then is the
    record dropped."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.prep_create_mode = mode
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_CREATE_TIMEOUT_S", 0.05)
    worker, resolver, factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    bystander = "b" * 64  # another attempt's container of this instance
    docker.by_id[bystander] = ("argus-inst-1-other-9", "inst-1")
    docker.running_ids.add(bystander)
    await worker.run()
    assert factory.created == 0 and len(resolver.holds) == 1
    assert "POST /accounts/release" in fake.seen() and fake.seen()[-1] == LEAVE
    assert docker.inflight == 0  # the abandoned docker client was killed and reaped
    (run_dir,) = _prep_run_dirs(cache)  # kept, not removed under a possible container
    assert (run_dir / "input").is_dir()
    (token,) = cache.launch_tokens("inst-1")
    restarted = _restart(tmp_path, docker, cache.root)
    mark = len(docker.calls)
    assert not await restarted.dirs._scratch_is_idle()  # absence proves nothing
    assert _prep_run_dirs(cache) == [run_dir]
    late = docker.land_prep(token)  # it shows up, running, mounting run_dir
    assert await restarted.dirs._scratch_is_idle()  # found by label, removed by id
    removed = {c[-1] for c in docker.calls[mark:] if c[0] in ("kill", "rm")}
    assert removed == {late}
    assert bystander in docker.running_ids and bystander in docker.by_id
    assert cache.launch_tokens("inst-1") == []


async def test_a_cancelled_prep_whose_container_cannot_be_removed_keeps_its_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled while the prep container runs, and the daemon hangs on its removal:
    the run directory it mounts is kept, the record stands, the hung clients are
    cancelled and reaped; once the daemon recovers the container is removed by id."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_prep_start = True
    docker.hang_prep_verbs = {"rm"}
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_REMOVE_TIMEOUT_S", 0.05)
    _short_recovery_timeouts(monkeypatch)
    worker, _resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    task = asyncio.ensure_future(worker.run())
    await docker.hung.wait()  # the prep container is running (its start is attached)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert docker.inflight == 0
    (run_dir,) = _prep_run_dirs(cache)
    assert (run_dir / "input").is_dir() and len(cache.launch_tokens("inst-1")) == 1
    restarted = _restart(tmp_path, docker, cache.root)
    assert not await restarted.dirs._scratch_is_idle()  # still hung: still blocked
    assert _prep_run_dirs(cache) == [run_dir]
    docker.hang_prep_verbs = set()  # the daemon recovers
    assert await restarted.dirs._scratch_is_idle()
    assert cache.launch_tokens("inst-1") == []
    assert not any(i in docker.by_id for i in docker.prep_pending)


async def test_prep_seed_whose_removal_is_unconfirmed_never_probes_or_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seed prep finishes but its container cannot be confirmed removed: fail closed
    — no offline probe, no store validation, no publish; the per-run directory and
    launch record stay until recovery proves the container gone."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_prep_verbs = {"rm"}
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_REMOVE_TIMEOUT_S", 0.05)
    _short_recovery_timeouts(monkeypatch)
    worker, resolver, factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    assert factory.created == 0 and len(resolver.holds) == 1
    creates = _prep_out_creates(docker)
    assert len(creates) == 1 and not _prep_is_probe(creates[0])
    assert _digest_published_dirs(cache) == []
    (run_dir,) = _prep_run_dirs(cache)
    assert (run_dir / "input" / "uv.lock").is_file()
    (token,) = cache.launch_tokens("inst-1")
    assert docker.inflight == 0
    restarted = _restart(tmp_path, docker, cache.root)
    restarted.dirs.dep_prep = DepPrep(cache, docker, "inst-1")
    assert not await restarted.dirs._scratch_is_idle()
    docker.hang_prep_verbs = set()
    assert await restarted.dirs._scratch_is_idle()
    assert cache.launch_tokens("inst-1") == []
    assert token not in docker.prep_pending


async def test_successful_prep_runs_seed_then_probe_before_session(
    tmp_path: Path,
) -> None:
    """Positive control: both prep containers run and the task starts when removals
    are confirmed."""
    fake = fake_with_task()
    docker = LaunchDocker()
    worker, resolver, factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    assert factory.created == 1 and resolver.holds == []
    creates = _prep_out_creates(docker)
    assert len(creates) == 2
    assert not _prep_is_probe(creates[0]) and _prep_is_probe(creates[1])
    assert _digest_published_dirs(cache)


async def test_a_prep_that_times_out_is_removed_by_id_and_then_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive cleanup: the prep run overruns its deadline, the container is removed
    by its exact id and confirmed gone, and only then is the directory deleted."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_prep_start = True
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_TIMEOUT_S", 0.05)
    worker, resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    bystander = "b" * 64
    docker.by_id[bystander] = ("argus-inst-1-other-9", "inst-1")
    docker.running_ids.add(bystander)
    await worker.run()
    assert len(resolver.holds) == 1 and fake.seen()[-1] == LEAVE
    assert docker.inflight == 0
    assert _prep_run_dirs(cache) == []  # removed after the container was
    assert cache.launch_tokens("inst-1") == []
    assert not any(i in docker.by_id for i in docker.prep_pending)
    assert bystander in docker.by_id and bystander in docker.running_ids
    assert {c[-1] for c in docker.calls if c[0] == "rm"} == set(docker.prep_pending)


async def test_unknown_launch_handed_to_recovery_even_if_cleanup_runs_first(
    tmp_path: Path,
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    worker = _launch_worker(tmp_path, docker, ScriptedSession([done()]), fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    token = "b" * 32
    name = "argus-inst-1-late"
    cache.launch_begin("inst-1", token)
    worker.dirs._launch_of[name] = token
    worker.dirs._active_launches.add(token)

    # Model the delayed shielded cleanup: attempt teardown runs before it starts.
    await worker.dirs.finish(name, None, [], None)
    await worker.dirs.launch_unknown(name, asyncio.CancelledError())
    assert token not in worker.dirs._active_launches
    assert token in cache.launch_tokens("inst-1")
    assert not await worker.dirs._launches_resolved()


@pytest.mark.parametrize("overruns", [False, True])
async def test_session_launch_begin_cancelled_with_protect_false_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overruns: bool
) -> None:
    """Cancellation while registering an unprotected launch must propagate; it must not
    fall through like a registration failure (`protect=False` would otherwise return
    the spec on disk errors). A write that outlives the bounded join is settled once it
    lands."""
    fake = fake_with_task()
    docker = LaunchDocker()
    session = ScriptedSession([done()])
    worker = _launch_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    real_to_thread = asyncio.to_thread
    submit_block = asyncio.Event()

    async def gated_to_thread(fn, /, *args, **kwargs):  # type: ignore[no-untyped-def]  # Generic to_thread test shim.
        if isinstance(getattr(fn, "__self__", None), threading.Event):
            return await real_to_thread(fn, *args, **kwargs)
        await submit_block.wait()
        return await real_to_thread(fn, *args, **kwargs)

    dropped: list[str] = []
    real_end = cache.launch_end

    def track_end(instance: str, token: str) -> None:
        dropped.append(token)
        real_end(instance, token)

    monkeypatch.setattr(asyncio, "to_thread", gated_to_thread)
    monkeypatch.setattr(cache, "launch_end", track_end)
    ws = tmp_path / "ws"
    ws.mkdir()
    s = worker.settings
    spec = ContainerSpec(
        name=f"argus-{s.instance_id}-sess",
        image=s.options.agent_image,
        instance_id=s.instance_id,
        task_id="t1",
        mounts=(Mount(str(ws), str(ws)),),
        command=("sleep", "infinity"),
        tmpfs=(),
    )
    task = asyncio.ensure_future(worker.dirs.launch_begin(spec, protect=False))
    if overruns:
        monkeypatch.setattr(launch_write, "JOIN_TIMEOUT_S", 0)
    await asyncio.sleep(0)
    task.cancel()
    if not overruns:
        submit_block.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)
    submit_block.set()
    await asyncio.gather(*launch_write._late)
    assert len(dropped) == 1
    assert cache.launch_tokens("inst-1") == []


async def test_cancelled_during_prep_launch_begin_settles_late_record_without_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation while `launch_begin` runs in a thread: the thread is settled, no
    create is issued, work under input/ stays, and the durable record is dropped once
    nothing carries the token (same worker and after restart)."""
    fake = fake_with_task()
    docker = LaunchDocker()
    worker, _resolver, factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None and worker.dirs.dep_prep is not None
    real_begin = cache.launch_begin
    loop = asyncio.get_running_loop()
    begin_seen = asyncio.Event()
    begin_gate = threading.Event()
    gated_calls = 0

    def gated_begin(instance: str, token: str) -> None:
        nonlocal gated_calls
        gated_calls += 1
        if gated_calls > 1:
            return real_begin(instance, token)
        loop.call_soon_threadsafe(begin_seen.set)  # called in a thread
        begin_gate.wait()
        real_begin(instance, token)

    monkeypatch.setattr(cache, "launch_begin", gated_begin)
    task = asyncio.ensure_future(worker.run())
    await begin_seen.wait()
    task.cancel()
    begin_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not any(c[0] == "create" for c in docker.calls)
    assert factory.created == 0 and docker.inflight == 0
    assert cache.launch_tokens("inst-1") == []
    assert worker.dirs.dep_prep.active_launches == set()
    assert await worker.dirs._scratch_is_idle()
    assert fake.seen()[-1] == LEAVE  # no container could mount attempt paths
    restarted = _restart(tmp_path, docker, cache.root)
    assert await restarted.dirs._scratch_is_idle()


async def test_cancelled_during_prep_label_lookup_keeps_work_and_launch_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create answered nothing; while the worker looks up the container by label the
    task is cancelled. The per-run directory (sentinel under input/) must stay, the
    durable launch record stays, leases are released and scratch stays blocked across
    restart until the container is reaped by id."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.prep_create_mode = "transport"
    docker.hang_prep_label_lookup = True
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_CREATE_TIMEOUT_S", 0.05)
    _short_recovery_timeouts(monkeypatch)
    worker, _resolver, factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    task = asyncio.ensure_future(worker.run())
    await docker.prep_label_lookup.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert docker.inflight == 0 and factory.created == 0
    assert fake.seen()[-1] == LEAVE  # worker backed out; mount tree not deleted
    (run_dir,) = _prep_run_dirs(cache)
    sentinel = run_dir / "input" / "uv.lock"
    assert sentinel.is_file()
    assert len(cache.launch_tokens("inst-1")) >= 1
    restarted = _restart(tmp_path, docker, cache.root)
    assert not await restarted.dirs._scratch_is_idle()
    assert _prep_run_dirs(cache) == [run_dir]
    (token,) = cache.launch_tokens("inst-1")
    docker.hang_prep_label_lookup = False  # recovery must not block on lookup again
    late = docker.land_prep(token)
    assert await restarted.dirs._scratch_is_idle()
    assert late not in docker.by_id and cache.launch_tokens("inst-1") == []
    assert sentinel.is_file()


async def test_cancelled_during_prep_removal_discards_active_launch_for_same_worker_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation mid-remove_created must not leave the token in active_launches,
    or recovery ignores the durable record and scratch can look idle while work
    continues."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_prep_verbs = {"rm"}
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_REMOVE_TIMEOUT_S", 30)
    _short_recovery_timeouts(monkeypatch)
    worker, _resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None and worker.dirs.dep_prep is not None
    task = asyncio.ensure_future(worker.run())
    await docker.hung.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (token,) = cache.launch_tokens("inst-1")
    assert token not in worker.dirs.dep_prep.active_launches
    assert _prep_run_dirs(cache)
    assert not await worker.dirs._scratch_is_idle()
    docker.hang_prep_verbs = set()
    assert await worker.dirs._scratch_is_idle()
    assert cache.launch_tokens("inst-1") == []


async def test_cancelled_during_prep_drop_launch_discards_active_for_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    worker, _resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None and worker.dirs.dep_prep is not None
    drop_seen = asyncio.Event()
    drop_block = asyncio.Event()
    real_to_thread = asyncio.to_thread

    async def gated_to_thread(fn, /, *args, **kwargs):  # type: ignore[no-untyped-def] -- asyncio.to_thread shim for launch_end
        if getattr(fn, "__func__", fn) is DepCache.launch_end:
            drop_seen.set()
            await drop_block.wait()
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", gated_to_thread)
    task = asyncio.ensure_future(worker.run())
    await drop_seen.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (token,) = cache.launch_tokens("inst-1")
    assert token not in worker.dirs.dep_prep.active_launches
    assert not await worker.dirs._scratch_is_idle()
    drop_block.set()
    cache.launch_end("inst-1", token)
    restarted = _restart(tmp_path, docker, cache.root)
    assert await restarted.dirs._scratch_is_idle()


async def test_cancelled_prep_start_in_flight_hands_off_without_false_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_prep_start = True
    docker.hang_prep_verbs = {"rm"}
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_REMOVE_TIMEOUT_S", 0.05)
    _short_recovery_timeouts(monkeypatch)
    worker, _resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None and worker.dirs.dep_prep is not None
    task = asyncio.ensure_future(worker.run())
    await docker.hung.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert worker.dirs.dep_prep.active_launches == set()
    if cache.launch_tokens("inst-1"):
        assert not await worker.dirs._scratch_is_idle()
        (run_dir,) = _prep_run_dirs(cache)
        assert (run_dir / "input").is_dir()


async def test_prep_recovery_ignores_nonzero_ps_listing_even_with_one_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.prep_create_mode = "transport"
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_CREATE_TIMEOUT_S", 0.05)
    worker, _resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    (token,) = cache.launch_tokens("inst-1")
    decoy = "c" * 64
    docker.by_id[decoy] = ("argus-prep-other", "inst-1")
    docker.landed[decoy] = token
    docker.launch_by_id[decoy] = token
    docker.prep_ps_exit_code = 1
    restarted = _restart(tmp_path, docker, cache.root)
    assert not await restarted.dirs._scratch_is_idle()
    assert decoy in docker.by_id
    docker.prep_ps_exit_code = None
    assert await restarted.dirs._scratch_is_idle()
    assert decoy not in docker.by_id


async def test_cancelled_during_prep_removal_keeps_work_until_confirmed_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prep container finished but removal hangs: cancellation must not treat
    background docker as confirmation — the mount directory and launch record stay
    until removal is proved on a later pass."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.hang_prep_verbs = {"rm"}
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_REMOVE_TIMEOUT_S", 30)
    _short_recovery_timeouts(monkeypatch)
    worker, _resolver, factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    task = asyncio.ensure_future(worker.run())
    await docker.hung.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert docker.inflight == 0 and factory.created == 0
    (run_dir,) = _prep_run_dirs(cache)
    sentinel = run_dir / "input" / "uv.lock"
    assert sentinel.is_file()
    (_token,) = cache.launch_tokens("inst-1")
    restarted = _restart(tmp_path, docker, cache.root)
    assert not await restarted.dirs._scratch_is_idle()
    docker.hang_prep_verbs = set()
    assert await restarted.dirs._scratch_is_idle()
    assert cache.launch_tokens("inst-1") == []
    assert sentinel.is_file()  # abandoned per-run dir stays for the operator


async def test_prep_recovery_leaves_foreign_container_with_same_launch_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another instance may reuse a launch label value; recovery acts only on the
    container proved for this instance and never removes the foreign one."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.prep_create_mode = "transport"
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_CREATE_TIMEOUT_S", 0.05)
    worker, _resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    (token,) = cache.launch_tokens("inst-1")
    foreign = "e" * 64
    docker.by_id[foreign] = ("argus-prep-spoof", "someone-else")
    docker.landed[foreign] = token
    docker.launch_by_id[foreign] = token
    docker.running_ids.add(foreign)
    ours = docker.land_prep(token)
    restarted = _restart(tmp_path, docker, cache.root)
    assert await restarted.dirs._scratch_is_idle()
    assert foreign in docker.by_id and foreign in docker.running_ids
    assert ours not in docker.by_id
    assert cache.launch_tokens("inst-1") == []


async def test_prep_ambiguous_launch_matches_block_recovery_without_touching_any(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.prep_create_mode = "transport"
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_CREATE_TIMEOUT_S", 0.05)
    worker, _resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    (token,) = cache.launch_tokens("inst-1")
    one, two = "a" * 64, "b" * 64
    for cid in (one, two):
        docker.by_id[cid] = (f"dup-{cid[:8]}", "inst-1")
        docker.landed[cid] = token
        docker.launch_by_id[cid] = token
        docker.running_ids.add(cid)
    restarted = _restart(tmp_path, docker, cache.root)
    assert not await restarted.dirs._scratch_is_idle()
    assert one in docker.by_id and two in docker.by_id
    assert cache.launch_tokens("inst-1") == [token]
    assert not {c[-1] for c in docker.calls if c[0] in ("kill", "rm")} & {one, two}


async def test_prep_recovery_acts_only_on_proved_id_not_a_namesake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Container names are not proof; recovery removes only the id proved by instance
    and launch labels, never a foreign namesake."""
    fake = fake_with_task()
    docker = LaunchDocker()
    docker.prep_create_mode = "transport"
    monkeypatch.setattr("argus_worker.workspace.depprep.PREP_CREATE_TIMEOUT_S", 0.05)
    worker, _resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    (token,) = cache.launch_tokens("inst-1")
    spoof_name = docker.prep_tokens[token]
    decoy = "d" * 64
    docker.by_id[decoy] = (spoof_name, "someone-else")
    docker.landed[decoy] = token
    docker.launch_by_id[decoy] = token
    ours = docker.land_prep(token)
    restarted = _restart(tmp_path, docker, cache.root)
    mark = len(docker.calls)
    assert await restarted.dirs._scratch_is_idle()
    touched = {c[-1] for c in docker.calls[mark:] if c[0] in ("kill", "rm")}
    assert touched <= {ours}
    assert decoy in docker.by_id and ours not in docker.by_id


async def test_a_prep_that_the_daemon_refuses_settles_and_cleans(
    tmp_path: Path,
) -> None:
    fake = fake_with_task()
    docker = LaunchDocker()
    real_run = docker.run

    async def refuse(*args: str, **kw: object) -> tuple[int, str, str]:
        if args[0] == "create" and any(a.endswith(":/prep/out") for a in args):
            return 125, "", "docker: Error response from daemon: no such image"
        return await real_run(*args)

    docker.run = refuse  # type: ignore[method-assign] -- a daemon that refuses the create
    worker, resolver, _factory = _prep_worker(tmp_path, docker, fake)
    cache = worker.dirs.dep_cache
    assert cache is not None
    await worker.run()
    assert len(resolver.holds) == 1
    assert _prep_run_dirs(cache) == [] and cache.launch_tokens("inst-1") == []


def _scrub_worker(tmp_path: Path, docker: StateDocker) -> Worker:
    session = ScriptedSession([done()])
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session
    )
    return worker


def _unrelated_helper(docker: StateDocker) -> None:
    """Another attempt's concurrent helper (a different token): must stay alive."""
    docker.scrubs["other-1"] = "someone-elses-token"
    docker.running_scrubs.add("other-1")


def _assert_only_ours_removed(docker: StateDocker) -> None:
    assert docker.scrubs == {"other-1": "someone-elses-token"}
    assert docker.running_scrubs == {"other-1"}
    removed = [i for c in docker.calls if c[0] == "rm" for i in c[2:]]
    assert removed and "other-1" not in removed


@pytest.mark.parametrize("how", ["timeout", "cancel"])
async def test_reown_helper_is_bounded_and_confirmed_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    docker = StateDocker()
    docker.hang_helper = True
    worker = _scrub_worker(tmp_path, docker)
    _unrelated_helper(docker)
    monkeypatch.setattr(
        "argus_worker.attempt_dirs._REOWN_TIMEOUT_S", 0.01 if how == "timeout" else 60
    )
    task = asyncio.ensure_future(worker.dirs._reown_attempt("/src", 1001, 1001))
    if how == "cancel":
        await docker.helper_started.wait()
        task.cancel()
    expected = TimeoutError if how == "timeout" else asyncio.CancelledError
    with pytest.raises(expected):
        await task
    _assert_only_ours_removed(docker)
    verbs = [c[0] for c in docker.calls if c[0] in ("create", "start", "rm", "ps")]
    assert verbs.index("create") < verbs.index("start") < verbs.index("rm")
    assert verbs[-1] == "ps"  # absence was confirmed after the removal


async def test_cancel_while_creating_waits_for_the_creation_and_removes_it(
    tmp_path: Path,
) -> None:
    """The create is still in flight when the cancel lands and only completes
    afterwards: it is awaited, never started, and removed before returning."""
    docker = StateDocker()
    docker.create_gate = asyncio.Event()
    worker = _scrub_worker(tmp_path, docker)
    _unrelated_helper(docker)
    task = asyncio.ensure_future(worker.dirs._reown_attempt("/src", 1001, 1001))
    await docker.create_started.wait()
    task.cancel()
    docker.create_gate.set()  # the daemon creates the container after the cancel
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _helper_starts(docker.calls)
    _assert_only_ours_removed(docker)


async def test_create_that_outlives_its_timeouts_is_still_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = StateDocker()
    docker.hang_create = True
    worker = _scrub_worker(tmp_path, docker)
    _unrelated_helper(docker)
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_CREATE_TIMEOUT_S", 0.01)
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_SETTLE_TIMEOUT_S", 0.01)
    with pytest.raises(TimeoutError):
        await worker.dirs._reown_attempt("/src", 1001, 1001)
    assert docker.late_creates == 1  # the abandoned create landed anyway
    assert not _helper_starts(docker.calls)
    _assert_only_ours_removed(docker)


async def test_hung_helper_quarantines_and_still_releases_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = fake_with_task()
    docker = StateDocker()
    docker.hang_helper = True
    session = ScriptedSession([done()])
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_TIMEOUT_S", 0.01)
    worker.dirs.dep_cache.discard_attempt = lambda path: frozenset({(4242, 4242)})  # type: ignore[method-assign] -- pretend foreign debris
    await worker.run()
    assert session.stopped == 1
    assert "POST /accounts/release" in fake.seen()
    assert fake.seen()[-1] == LEAVE
    assert worker.dirs.dep_cache.quarantine_keys("inst-1")  # parked, not lost


def _disown(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Let `path` pass for another uid's, which the worker may neither repair nor
    remove as long as its own mode refuses."""
    ino, owns = path.stat().st_ino, depcache._worker_owns
    monkeypatch.setattr(
        depcache, "_worker_owns", lambda st: st.st_ino != ino and owns(st)
    )


async def test_undeletable_download_debris_is_quarantined_after_the_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = StateDocker()
    session = ScriptedSession([])

    def plant() -> None:
        locked = Path(session.env["ARGUS_DEP_WHEELHOUSE"]) / "locked"
        (locked / "inner").mkdir(parents=True)
        locked.chmod(0)
        _disown(monkeypatch, locked)

    session.steps = [Call(plant), done()]
    worker, _factory, _resolver = _eco_worker(tmp_path, docker, [], session)
    await worker.run()
    cache = worker.dirs.dep_cache
    assert not Path(session.env["ARGUS_DEP_WHEELHOUSE"]).exists()
    (entry,) = cache.quarantine_entries("inst-1", docker.last_id)
    (entry / "wheelhouse" / "locked").chmod(0o700)


@pytest.mark.parametrize("fault", ["raises", "stays"])
async def test_a_group_that_cannot_be_removed_does_not_starve_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    worker, _factory, _resolver = _eco_worker(
        tmp_path, StateDocker(), [], ScriptedSession([done()])
    )
    cache = worker.dirs.dep_cache
    cache.use_store()
    for key in ("a-stuck", "b-next", "c-last"):
        cache.quarantine_attempt(_mk_attempt(cache, key), key)
    cache.quarantine_attempt(_mk_attempt(cache, "z-sibling"), "a-stuck")
    (stuck, _sibling) = cache.quarantine_entries("inst-1", "a-stuck")
    discard = worker.dirs._discard_attempt

    async def refuse(cache: DepCache, path: Path, key: str, **kw: bool) -> None:
        if path != stuck:
            await discard(cache, path, key, **kw)
        elif fault == "raises":
            raise PermissionError("worker-owned attempt directory refused")

    monkeypatch.setattr(worker.dirs, "_discard_attempt", refuse)
    left = []
    for _ in range(3):
        await worker.dirs._sweep_quarantine()
        left.append(cache.quarantine_keys("inst-1"))
    # one group per sweep, and the stuck entry held up neither its sibling nor the rest
    assert left == [["a-stuck", "b-next", "c-last"], ["a-stuck", "c-last"], ["a-stuck"]]
    assert cache.quarantine_entries("inst-1", "a-stuck") == [stuck]


async def test_any_cache_error_leaves_the_install_cold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = ScriptedSession([done()])
    worker, factory, _resolver = _eco_worker(tmp_path, StateDocker(), [], session)

    def broken(*_args: object) -> None:
        raise RecursionError("maximum recursion depth exceeded")

    for name in ("prepare", "make_session_scratch"):
        monkeypatch.setattr(worker.dirs.dep_cache, name, broken)
    await worker.run()
    assert factory.created == 1 and "ARGUS_DEP_WHEELHOUSE" not in session.env


async def test_undeletable_scratch_leftover_is_parked_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = StateDocker()
    session = ScriptedSession([done()])
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session
    )
    cache = worker.dirs.dep_cache
    cache.use_store()
    leftover = cache.root / "scratch" / "inst-1" / "old-attempt"
    cache._mkdir_private(leftover)
    (leftover / "locked").mkdir()
    (leftover / "locked" / "f").write_text("x")
    (leftover / "locked").chmod(0)  # another uid's: the host cannot repair it
    _disown(monkeypatch, leftover / "locked")
    task = SimpleNamespace(project="demo", prompt_trust="orchestrator")
    deps = await worker.dirs.prepare_deps(
        task, "argus-inst-1-t-1", str(tmp_path / "workspace")
    )  # type: ignore[arg-type] -- minimal task stand-in
    assert deps is not None  # the cache still works for the new task
    assert cache.quarantine_keys("inst-1") == ["leftover"]
    (entry,) = cache.quarantine_entries("inst-1", "leftover")
    (entry / "locked").chmod(0o700)


class ForeignNamesDocker(StateDocker):
    """Every container name that is asked about belongs to a running namesake."""

    label = "someone-else"

    async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
        if args[0] == "inspect" and "--type" in args:
            self.calls.append(args)
            ref = args[-1]
            return 0, f"{'f' * 64}|/{ref}|{self.label}|true\n", ""
        return await super().run(*args)


def _touched(docker: StateDocker, *names: str) -> list[tuple[str, ...]]:
    return [
        c
        for c in docker.calls
        if c[0] in ("kill", "rm", "stop") and any(n in c for n in names)
    ]


@pytest.mark.parametrize("label", ["someone-else", "inst-1"])
async def test_never_launched_attempt_with_a_running_namesake_kills_nothing(
    tmp_path: Path, label: str
) -> None:
    """A required prep failure holds the task before any container exists; a stranger
    that happens to carry the attempt's name is neither killed nor removed, and the
    attempt's directories are quarantined rather than deleted."""
    fake = fake_with_task()
    docker = ForeignNamesDocker()
    docker.label = label  # a foreign one, or a newer attempt of this instance
    docker.fail = True
    session = ScriptedSession([done()])
    worker, factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    await worker.run()
    assert factory.created == 0 and len(resolver.holds) == 1
    inspected = [
        c[-1]
        for c in docker.calls
        if c[0] == "inspect" and c[-1] not in docker.prep_pending
    ]
    assert inspected and all(n.startswith("argus-inst-1-") for n in inspected)
    assert _touched(docker, *inspected, "f" * 64) == []
    assert fake.seen()[-1] == LEAVE


async def test_own_container_is_removed_by_recorded_id_not_name(
    tmp_path: Path,
) -> None:
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])

    def plant() -> None:
        docker.alive = True  # outlives the polite stop, dies to SIGKILL by id

    session.steps = [Call(plant), done()]
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    await worker.run()
    assert ("rm", "-f", docker.last_id) in docker.calls
    targets = _destructive_targets(docker)
    assert targets == {docker.last_id}  # only the recorded id, never a name
    assert (
        worker.dirs.dep_cache.quarantine_keys("inst-1") == []
    )  # confirmed, so deleted
    assert not _session_attempt(session).exists()


async def test_synthetic_leftover_key_never_asks_docker_about_a_namesake(
    tmp_path: Path,
) -> None:
    docker = ForeignNamesDocker()
    session = ScriptedSession([done()])
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session
    )
    cache = worker.dirs.dep_cache
    cache.use_store()
    parked = cache.root / "scratch" / "inst-1" / "old-attempt"
    cache._mkdir_private(parked)
    (parked / "f").write_text("x")
    cache.quarantine_attempt(parked, "leftover")
    await worker.dirs._sweep_quarantine()
    assert cache.quarantine_keys("inst-1") == []  # swept without any container proof
    assert not any(c[0] in ("inspect", "kill", "rm") for c in docker.calls)
    # a key that is not an exact container id is only swept when nothing of this
    # instance is alive, and its text never reaches docker as a container reference
    cache.quarantine_attempt(_mk_attempt(cache, "other"), "postgres")
    await worker.dirs._sweep_quarantine()
    assert cache.quarantine_keys("inst-1") == []
    assert not any(c[0] in ("inspect", "kill", "rm") for c in docker.calls)
    assert not any("postgres" in a for c in docker.calls for a in c)


def _mk_attempt(cache: DepCache, name: str) -> Path:
    path = cache.root / "scratch" / "inst-1" / name
    cache._mkdir_private(path)
    return path


async def test_failed_quarantine_of_a_live_container_stays_untouched_until_it_stops(
    tmp_path: Path,
) -> None:
    """The container survives its stop and quarantine fails: the next attempt, a
    restarted worker and an unanswering daemon all leave the live mount alone, with no
    kill; once docker reports the container stopped the debris is removed."""
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])
    sentinel: list[Path] = []

    def plant() -> None:
        attempt = _session_attempt(session)
        sentinel.append(attempt / "cache" / "sentinel")
        sentinel[0].write_text("live")
        docker.alive = True
        docker.kill_works = False

    session.steps = [Call(plant), done()]
    worker, _factory, resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )

    def refuse(path: Path, key: str) -> Path | None:
        raise OSError("quarantine unavailable")

    worker.dirs.dep_cache.quarantine_attempt = refuse  # type: ignore[method-assign] -- force the failure path
    await worker.run()
    assert sentinel[0].read_text() == "live"  # unconfirmed and not moved: still there
    after_run = len(docker.calls)
    task = SimpleNamespace(project="demo", prompt_trust="orchestrator")
    ws = str(tmp_path / "workspace")
    scratch_inst = worker.dirs.dep_cache.root / "scratch" / "inst-1"

    async def next_attempt(w: Worker) -> None:
        assert await w.dirs.prepare_deps(task, "argus-inst-1-next-1", ws) is None  # type: ignore[arg-type] -- minimal task stand-in
        assert await w.dirs.prepare_ecosystems(  # type: ignore[arg-type] -- minimal task stand-in
            task, "argus-inst-1-next-1", ws, resolver.selection
        ) == ([], [PrepFailure(resolver.selection.ecosystems[0], ANY_REASON)])
        assert sentinel[0].read_text() == "live"

    ANY_REASON = (
        "an earlier container of this worker may still be running; "
        "its dependency directories are left untouched"
    )
    await next_attempt(worker)  # a later task of the same worker
    (tmp_path / "restart").mkdir()
    restarted, _f2, resolver2 = _eco_worker(
        tmp_path / "restart", docker, [EcosystemRef(id="uv", lockfile="uv.lock")],
        ScriptedSession([]),
    )  # fmt: skip
    restarted.dirs.dep_cache = DepCache(
        worker.dirs.dep_cache.root
    )  # same store, new process
    restarted.dirs.dep_prep = DepPrep(restarted.dirs.dep_cache, docker, "inst-1")
    await next_attempt(restarted)
    docker.ps_fails = True  # docker cannot say: still fail-closed
    await next_attempt(restarted)
    docker.ps_fails = False
    # a synthetic leftover entry is not swept while anything may be alive either
    leftover = _mk_attempt(restarted.dirs.dep_cache, "old")
    restarted.dirs.dep_cache.quarantine_attempt(leftover, "leftover")
    await restarted.dirs._sweep_quarantine()
    assert restarted.dirs.dep_cache.quarantine_keys("inst-1") == ["leftover"]
    assert sentinel[0].read_text() == "live"
    assert [c for c in docker.calls[after_run:] if c[0] in ("kill", "rm", "stop")] == []
    # confirmed stopped: the next attempt clears the old scratch and gets a cache
    docker.alive = False
    deps = await restarted.dirs.prepare_deps(task, "argus-inst-1-next-1", ws)  # type: ignore[arg-type] -- minimal task stand-in
    assert deps is not None
    assert not sentinel[0].exists() and scratch_inst.is_dir()
    await restarted.dirs._sweep_quarantine()
    assert restarted.dirs.dep_cache.quarantine_keys("inst-1") == []
    assert resolver2.holds == []


def _preps_done(docker: StateDocker) -> bool:
    """Both prep containers (seed, probe) ran and are gone."""
    return len(docker.prep_pending) >= 2 and not any(
        i in docker.by_id for i in docker.prep_pending
    )


def _session_creates(docker: StateDocker) -> list[tuple[str, ...]]:
    return [
        c
        for c in docker.calls
        if c[0] in ("run", "create")
        and "--entrypoint" not in c
        and not any(a.endswith(":/prep/out") for a in c)
    ]


def _session_ids(docker: StateDocker) -> list[str]:
    """Ids of session containers created (not the prep containers)."""
    return [i for i in docker.mounts if i not in docker.prep_pending]


def _session_started(docker: StateDocker) -> list[str]:
    return [i for i in docker.started if i not in docker.prep_pending]


def _helper_calls(calls: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
    """Re-own helper creates and starts (not the session container's)."""
    return [
        c
        for c in calls
        if (c[0] == "create" and "--entrypoint" in c)
        or (c[0] == "start" and c[-1].startswith("scrub-"))
    ]


def _helper_starts(calls: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
    return [c for c in _helper_calls(calls) if c[0] == "start"]


def _destructive_targets(docker: StateDocker, start: int = 0) -> set[str]:
    prep = set(getattr(docker, "prep_pending", {}))  # prep containers are removed by id
    return {
        c[-1]
        for c in docker.calls[start:]
        if c[0] in ("kill", "rm", "stop") and c[-1] not in prep
    }


@pytest.mark.parametrize("label", ["someone-else", "inst-1"])
async def test_teardown_never_touches_a_replacement_that_reuses_the_name(
    tmp_path: Path, label: str
) -> None:
    """The original container is gone and a running replacement (a foreign one, or
    a newer attempt with this instance's label) carries the same name: teardown and
    cleanup act on the original's id only, so the replacement is left alone."""
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])
    replacement = "9" * 64

    def swap() -> None:
        del docker.by_id[docker.last_id]
        docker.by_id[replacement] = (docker.task_name, label)
        docker.running_ids.add(replacement)

    session.steps = [Call(swap), done()]
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    await worker.run()
    assert session.stopped == 1
    assert "POST /accounts/release" in fake.seen()
    assert fake.seen()[-1] == LEAVE
    assert replacement in docker.by_id and replacement in docker.running_ids
    assert replacement not in _destructive_targets(docker)
    assert docker.task_name not in _destructive_targets(docker)
    assert not _session_attempt(session).exists()  # the original is gone: cleaned up


@pytest.mark.parametrize("original", ["stopped", "absent", "alive"])
async def test_quarantine_keeps_the_exact_id_and_a_restart_recovers_by_it(
    tmp_path: Path, original: str
) -> None:
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])

    def plant() -> None:
        _session_attempt(session).joinpath("cache", "live-write").write_text("x")
        docker.alive = True
        docker.kill_works = False  # the stop cannot be confirmed

    session.steps = [Call(plant), done()]
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake
    )
    await worker.run()
    original_id = docker.last_id
    assert worker.dirs.dep_cache.quarantine_keys("inst-1") == [original_id]  # exact id
    # later: a newer attempt reuses the name with this instance's label
    newer = "9" * 64
    docker.by_id[newer] = (docker.task_name, "inst-1")
    docker.running_ids.add(newer)
    docker.kill_works = True
    if original == "stopped":
        docker.alive = False
    elif original == "absent":
        docker.alive = False
        del docker.by_id[original_id]
    mark = len(docker.calls)
    (tmp_path / "restart").mkdir()
    restarted, _f2, _r2 = _eco_worker(
        tmp_path / "restart", docker, [EcosystemRef(id="uv", lockfile="uv.lock")],
        ScriptedSession([]),
    )  # fmt: skip
    restarted.dirs.dep_cache = DepCache(worker.dirs.dep_cache.root)
    await restarted.dirs._sweep_quarantine()
    if original == "alive":  # killed by its id this round; confirmed the next
        assert restarted.dirs.dep_cache.quarantine_keys("inst-1") == [original_id]
        await restarted.dirs._sweep_quarantine()
    assert restarted.dirs.dep_cache.quarantine_keys("inst-1") == []  # recovered
    assert newer in docker.by_id and newer in docker.running_ids
    expected = {original_id} if original == "alive" else set()
    assert _destructive_targets(docker, mark) == expected


def _fenced_worker(
    tmp_path: Path, docker: StateDocker, session: ScriptedSession, fake: FakeArgus
) -> tuple[Worker, dict[str, bool], list[Path]]:
    """A real Worker whose attempt always shows foreign-uid debris (until switched
    off), so the re-own helper path is taken. Returns the worker, the switch, and the
    list of paths `discard_attempt` was asked about."""
    worker, _factory, _resolver = _eco_worker(
        tmp_path, docker, [EcosystemRef(id="uv", lockfile="uv.lock")], session, fake,
        {"ARGUS_WORKER_SCRATCH_DIR": "off"},  # one attempt directory: the prepared one
    )  # fmt: skip
    cache = worker.dirs.dep_cache
    real = cache.discard_attempt
    foreign = {"on": True}
    asked: list[Path] = []

    def discard(path: Path) -> frozenset[tuple[int, int]]:
        if (path / "wheelhouse").is_dir():  # the download cache: no foreign debris
            return real(path)
        asked.append(path)
        return frozenset({(4242, 4242)}) if foreign["on"] else real(path)

    cache.discard_attempt = discard  # type: ignore[method-assign] -- pretend foreign debris
    return worker, foreign, asked


def _restart(tmp_path: Path, docker: StateDocker, store: Path) -> Worker:
    home = tmp_path / "restart" / uuid4().hex
    home.mkdir(parents=True)
    worker, _f, _r = _eco_worker(
        home, docker, [EcosystemRef(id="uv", lockfile="uv.lock")],
        ScriptedSession([]),
    )  # fmt: skip
    worker.dirs.dep_cache = DepCache(store)
    return worker


@pytest.mark.parametrize("mode", ["hang", "transport", "raise"])
@pytest.mark.parametrize("lands", [True, False])
async def test_unsettled_helper_create_fences_the_attempt_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lands: bool, mode: str
) -> None:
    """The helper create times out, fails at the transport (a nonzero exit with no
    daemon response) or its client raises, and no container was seen when looked
    for: the daemon may still create it, so the attempt was
    already fenced by an atomic rename, nothing is mutated or deleted and no start is
    issued, in the same worker and after a restart. Only observing the late container
    (removed by id, never started) lifts the fence; its absence never does."""
    fake = fake_with_task()
    docker = StateDocker()
    if mode == "hang":
        docker.hang_create = True
        docker.register_on_cancel = False
    else:
        docker.create_mode = mode
    session = ScriptedSession([])
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_CREATE_TIMEOUT_S", 0.01)
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_SETTLE_TIMEOUT_S", 0.01)

    def plant() -> None:
        (_session_attempt(session) / "cache" / "sentinel").write_text("keep")

    session.steps = [Call(plant), done()]
    worker, foreign, asked = _fenced_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    await worker.run()
    assert session.stopped == 1
    assert "POST /accounts/release" in fake.seen()
    assert fake.seen()[-1] == LEAVE
    assert not _session_attempt(session).exists()
    (token,) = docker.pending_tokens
    (key,) = cache.quarantine_keys("inst-1")
    (entry,) = cache.quarantine_entries("inst-1", key)
    assert (entry / "cache" / "sentinel").read_text() == "keep"  # untouched
    assert cache.fence_token(entry) == token  # the fence is the entry's name
    assert not _helper_starts(docker.calls)
    mark, seen_asked = len(docker.calls), len(asked)

    restarted = _restart(tmp_path, docker, cache.root)
    restarted.dirs.dep_cache.discard_attempt = cache.discard_attempt  # type: ignore[method-assign] -- same spy
    for w in (worker, restarted):  # the same worker, then a restarted one
        await w.dirs._sweep_quarantine()
        assert (entry / "cache" / "sentinel").read_text() == "keep"
        assert cache.fence_token(entry) == token  # absence is no proof
        assert len(asked) == seen_asked  # not even a removal attempt
    assert _destructive_targets(docker, mark) == set()
    if not lands:
        assert not _helper_starts(docker.calls)
        return
    late = docker.land_late(token)  # the daemon completes the create much later
    foreign["on"] = False
    await restarted.dirs._sweep_quarantine()
    assert _destructive_targets(docker, mark) == {late}  # removed by id only
    assert not _helper_starts(docker.calls)  # never started
    assert docker.scrubs == {}
    assert (
        restarted.dirs.dep_cache.quarantine_keys("inst-1") == []
    )  # lifted and cleaned


async def test_a_positive_daemon_rejection_settles_the_helper_create(
    tmp_path: Path,
) -> None:
    """The daemon itself refused the create (`Error response from daemon`): nothing
    can land later, so the fence is lifted again and nothing is left fenced."""
    fake = fake_with_task()
    docker = StateDocker()
    docker.create_mode = "rejected"
    session = ScriptedSession([])

    def plant() -> None:
        (_session_attempt(session) / "cache" / "sentinel").write_text("keep")

    session.steps = [Call(plant), done()]
    worker, _foreign, _asked = _fenced_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    await worker.run()
    assert session.stopped == 1 and fake.seen()[-1] == LEAVE
    assert not docker.pending_tokens and not _helper_starts(docker.calls)
    assert not any(".f-" in str(p) for p in cache.root.rglob("*"))  # fence lifted


@pytest.mark.parametrize("how", ["timeout", "cancel"])
@pytest.mark.parametrize("observed", [False, True])
async def test_unsettled_create_is_reported_unless_the_container_was_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, observed: bool
) -> None:
    docker = StateDocker()
    docker.hang_create = True
    docker.register_on_cancel = observed
    worker = _scrub_worker(tmp_path, docker)
    monkeypatch.setattr(
        "argus_worker.attempt_dirs._REOWN_CREATE_TIMEOUT_S",
        0.01 if how == "timeout" else 60,
    )
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_SETTLE_TIMEOUT_S", 0.01)
    state = ScrubState()
    task = asyncio.ensure_future(
        worker.dirs._reown_attempt("/src", 1001, 1001, "a" * 32, state)
    )
    if how == "cancel":
        await docker.create_started.wait()
        task.cancel()
    if how == "timeout" and not observed:
        expected: type[BaseException] = ScrubUnsettled
    elif how == "cancel":
        expected = asyncio.CancelledError
    else:
        expected = TimeoutError
    with pytest.raises(expected):
        await task
    assert not _helper_starts(docker.calls)
    assert state.settled is observed  # only seeing the container settles it


@pytest.mark.parametrize("rm_mode", ["hang", "error", "raise"])
async def test_a_helper_that_cannot_be_removed_keeps_the_fence_until_it_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rm_mode: str
) -> None:
    """The helper was created (so its creation is settled) but removing it times out,
    errors or the daemon is gone: it may still mount the tree, so the fence stays,
    nothing is read, changed or deleted, and a restart does not guess. Only when a
    later pass removes the helper by id and confirms it gone is the fence lifted."""
    fake = fake_with_task()
    docker = StateDocker()
    docker.rm_mode = rm_mode
    docker.hang_helper = True  # the helper outlives its CLI, still mounting the tree
    session = ScriptedSession([])
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_TIMEOUT_S", 0.01)
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_REMOVE_TIMEOUT_S", 0.01)

    def plant() -> None:
        (_session_attempt(session) / "cache" / "sentinel").write_text("keep")

    session.steps = [Call(plant), done()]
    worker, foreign, asked = _fenced_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    await worker.run()
    assert session.stopped == 1
    assert "POST /accounts/release" in fake.seen()
    assert fake.seen()[-1] == LEAVE
    (key,) = cache.quarantine_keys("inst-1")
    (entry,) = cache.quarantine_entries("inst-1", key)
    assert cache.fence_token(entry) is not None  # the fence was not lifted
    assert (entry / "cache" / "sentinel").read_text() == "keep"
    assert len(asked) == 1  # the tree was never inspected or deleted again
    (late,) = docker.scrubs  # the helper is still there, still holding the tree
    mark = len(docker.calls)

    restarted = _restart(tmp_path, docker, cache.root)
    await restarted.dirs._sweep_quarantine()  # daemon still failing: still fenced
    assert (entry / "cache" / "sentinel").read_text() == "keep"
    assert cache.fence_token(entry) is not None
    assert not _helper_starts(docker.calls[mark:])

    docker.rm_mode = "ok"  # the daemon recovers
    foreign["on"] = False
    await restarted.dirs._sweep_quarantine()
    assert docker.scrubs == {}
    assert late in {i for c in docker.calls[mark:] if c[0] == "rm" for i in c[2:]}
    assert restarted.dirs.dep_cache.quarantine_keys("inst-1") == []  # real recovery


async def test_a_cancelled_removal_keeps_the_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled while the helper removal is in flight: the fence is not lifted."""
    docker = StateDocker()
    docker.rm_mode = "hang"
    docker.hang_helper = True
    monkeypatch.setattr("argus_worker.attempt_dirs._REOWN_TIMEOUT_S", 0.01)
    session = ScriptedSession([])
    worker, _foreign, asked = _fenced_worker(
        tmp_path, docker, session, fake_with_task()
    )
    cache = worker.dirs.dep_cache
    cache.use_store()
    attempt = cache.root / "scratch" / "inst-1" / "c-1-preps" / "uv-abc"
    cache._mkdir_private(attempt)
    (attempt / "sentinel").write_text("keep")
    task = asyncio.ensure_future(worker.dirs._discard_attempt(cache, attempt, "k" * 8))
    await docker.rm_started.wait()  # the removal is in flight
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (entry,) = cache.quarantine_entries("inst-1", "k" * 8)
    assert cache.fence_token(entry) is not None
    assert (entry / "sentinel").read_text() == "keep"
    assert len(asked) == 1


@pytest.mark.parametrize("nth", [1, 2, 3, 4, 5, 6])
async def test_a_fence_whose_ancestors_are_not_durable_never_creates_the_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nth: int
) -> None:
    """The fence needs `quarantine/<instance>/<key>`; an fsync error on any of those
    new directories (or the entry rename) blocks the helper, leaves the attempt
    untouched in scratch and nothing fenced or half-made behind."""
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])
    holder: dict[str, Path] = {}

    def plant() -> None:
        (_session_attempt(session) / "cache" / "sentinel").write_text("keep")
        _fail_nth_fsync_under(monkeypatch, holder["root"], "quarantine", nth)

    session.steps = [Call(plant), done()]
    worker, _foreign, asked = _fenced_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    holder["root"] = cache.root
    await worker.run()
    assert session.stopped == 1 and "POST /accounts/release" in fake.seen()
    assert not _helper_calls(docker.calls)
    found = [p for p in cache.root.rglob("sentinel") if p.is_file()]
    assert [p.read_text() for p in found] == ["keep"]
    assert not any(".f-" in str(p) for p in cache.root.rglob("*"))
    assert len(asked) == 1  # the tree was not inspected again after the failure


@pytest.mark.parametrize("failure", ["rename", "fsync"])
async def test_a_fence_that_cannot_be_persisted_prevents_the_helper_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """If the fence cannot be written (rename or fsync fails) no helper is created at
    all, so there is no unknown creation to protect and nothing in memory to lose; the
    attempt is untouched and a restarted worker still recovers it for real."""
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])
    real_rename, real_fsync = os.rename, os.fsync
    sibling = tmp_path / "store" / "scratch" / "inst-1" / "unrelated-attempt"

    def rename(src: object, dst: object, **kw: Any) -> None:
        if ".f-" in str(dst):
            raise OSError(5, "EIO on rename")
        real_rename(src, dst, **kw)  # type: ignore[arg-type] -- object-typed shim

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "EIO on fsync")
        real_fsync(fd)

    def plant() -> None:
        (_session_attempt(session) / "cache" / "sentinel").write_text("keep")
        sibling.mkdir(mode=0o700)  # an unrelated attempt of the same instance
        (sibling / "keep").write_text("keep")
        if failure == "rename":
            monkeypatch.setattr(os, "rename", rename)
        else:
            monkeypatch.setattr(os, "fsync", fsync)

    session.steps = [Call(plant), done()]
    worker, foreign, _asked = _fenced_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    await worker.run()
    monkeypatch.setattr(os, "rename", real_rename)
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert session.stopped == 1
    assert "POST /accounts/release" in fake.seen()
    assert not _helper_calls(docker.calls)  # no helper
    assert (sibling / "keep").read_text() == "keep"  # unrelated attempt untouched
    # the attempt is intact wherever it ended up, with no fence name anywhere
    found = [p for p in cache.root.rglob("sentinel") if p.is_file()]
    assert [p.read_text() for p in found] == ["keep"]
    assert not any(".f-" in str(p) for p in cache.root.rglob("*"))
    foreign["on"] = False
    restarted = _restart(tmp_path, docker, cache.root)
    await restarted.dirs._sweep_quarantine()  # real recovery: stopped owner, no fence
    assert not any(p.is_file() for p in cache.root.rglob("sentinel"))
    assert (sibling / "keep").read_text() == "keep"


async def test_a_fence_that_cannot_be_lifted_stays_fenced_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The helper settles but renaming the fence away fails: the entry stays fenced
    (the safe direction), nothing is deleted, and a restart does not guess."""
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])
    real_rename = os.rename

    def rename(src: object, dst: object, **kw: Any) -> None:
        if ".f-" in str(src):
            raise OSError(5, "EIO lifting the fence")
        real_rename(src, dst, **kw)  # type: ignore[arg-type] -- object-typed shim

    def plant() -> None:
        (_session_attempt(session) / "cache" / "sentinel").write_text("keep")
        monkeypatch.setattr(os, "rename", rename)

    session.steps = [Call(plant), done()]
    worker, _foreign, _asked = _fenced_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    await worker.run()
    monkeypatch.setattr(os, "rename", real_rename)
    assert session.stopped == 1 and "POST /accounts/release" in fake.seen()
    (key,) = cache.quarantine_keys("inst-1")
    (entry,) = cache.quarantine_entries("inst-1", key)
    assert cache.fence_token(entry) is not None
    assert (entry / "cache" / "sentinel").read_text() == "keep"
    restarted = _restart(tmp_path, docker, cache.root)
    mark = len(docker.calls)
    await restarted.dirs._sweep_quarantine()
    assert (entry / "cache" / "sentinel").read_text() == "keep"  # still protected
    assert _destructive_targets(docker, mark) == set()


async def test_crash_mid_helper_is_recovered_from_the_on_disk_image(
    tmp_path: Path,
) -> None:
    """Freeze the disk and the daemon at the instant the helper is started (what a
    crash would leave), then restart a worker on that image: the attempt is already
    quarantined and fenced by name, never in between, and the restart removes the
    running helper by id (never starting anything) before cleaning the attempt."""
    fake = fake_with_task()
    docker = StateDocker()
    session = ScriptedSession([])
    image: dict[str, Any] = {}

    def plant() -> None:
        (_session_attempt(session) / "cache" / "sentinel").write_text("keep")

    def freeze() -> None:
        assert not _session_attempt(session).exists()  # already moved...
        (entry,) = list(cache.root.glob("quarantine/inst-1/*/*"))
        assert DepCache.fence_token(entry) is not None  # ...and fenced by that move
        image["store"] = tmp_path / "frozen"
        shutil.copytree(cache.root, image["store"], symlinks=True)
        image["scrubs"] = dict(docker.scrubs)
        image["token"] = DepCache.fence_token(entry)

    session.steps = [Call(plant), done()]
    worker, foreign, _asked = _fenced_worker(tmp_path, docker, session, fake)
    cache = worker.dirs.dep_cache
    docker.on_start = freeze
    await worker.run()
    assert image["scrubs"] and set(image["scrubs"].values()) == {image["token"]}
    # a new daemon holding exactly what existed at the crash, a new worker, new disk
    survivor = StateDocker()
    survivor.scrubs = dict(image["scrubs"])
    survivor.running_scrubs = set(image["scrubs"])
    foreign["on"] = False
    restarted = _restart(tmp_path, survivor, image["store"])
    await restarted.dirs._sweep_quarantine()
    assert survivor.scrubs == {}  # the running helper was removed by id
    assert not _helper_starts(survivor.calls)
    assert {c[-1] for c in survivor.calls if c[0] == "rm"} == set(image["scrubs"])
    assert restarted.dirs.dep_cache.quarantine_keys("inst-1") == []  # cleaned for real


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
    # every engine's `docker exec -e` carries the prepared cache, not a default over it
    assert session.ctx is not None
    assert base_env(session.ctx.proxy)["UV_CACHE_DIR"] == str(cache_dir)
    session_runs = [c for c in docker.calls if "sleep" in c]
    assert session_runs and f"{cache_dir.parent}:{cache_dir.parent}" in session_runs[0]
    flat = " ".join(" ".join(c) for c in session_runs)
    assert "/preps/" not in flat  # the published store is never mounted
    assert not cache_dir.parent.exists()  # the private copy is discarded afterwards


@pytest.mark.parametrize(
    ("result", "settled"),
    [
        ((0, "scrub-1\n", ""), True),  # made: found and removed by its label
        ((0, "", ""), False),  # exit 0 but no id: says nothing
        ((125, "", "docker: Error response from daemon: no such image"), True),
        ((1, "", "error during connect: EOF"), False),  # transport failure
        ((1, "", ""), False),
        ((137, "", "killed"), False),
    ],
)
def test_only_a_made_container_or_a_daemon_rejection_settles_a_create(
    result: tuple[int, str, str], settled: bool
) -> None:
    from argus_worker.attempt_dirs import _create_settled

    assert _create_settled(result) is settled


@pytest.mark.parametrize(
    ("outcome", "settled"),
    [
        ((0, "scrub-1\n", ""), True),
        ((1, "", "error during connect: EOF"), False),
        (DockerError("client crashed"), False),
    ],
)
async def test_settling_a_creation_that_finished_checks_what_it_said(
    tmp_path: Path, outcome: object, settled: bool
) -> None:
    """A creation future that finishes with an exception or a transport failure is not
    "an answer": only a made container or a daemon rejection settles it."""
    worker = _scrub_worker(tmp_path, StateDocker())
    create: asyncio.Future[tuple[int, str, str]] = (
        asyncio.get_running_loop().create_future()
    )
    if isinstance(outcome, BaseException):
        create.set_exception(outcome)
    else:
        create.set_result(outcome)  # type: ignore[arg-type] -- a (code, out, err) tuple
    assert await worker.dirs._settle(create) is settled
