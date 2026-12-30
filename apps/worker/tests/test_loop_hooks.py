"""The attempt hooks in the loop, and the workspace lifecycle plugged into them."""

import asyncio
import hashlib
import os
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

import httpx2 as httpx
import pytest
from argus_core.tasks import ClaimedTask, TaskResult
from argus_worker.api_client import ArgusClient
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.loop import Claim, Refusal
from argus_worker.sessions.base import Directive, ScriptedSession
from argus_worker.workspace.lifecycle import WorkspaceLifecycle
from worker_support import (
    FakeArgus,
    StubDocker,
    end_claim,
    err,
    heartbeat_reply,
    make_worker,
    task_json,
)

CLAIM = "POST /tasks/claim"
COMPLETE = "POST /tasks/{id}/complete"
BLOCK = "POST /tasks/{id}/block"
ASK = "POST /tasks/{id}/ask"
CHECKPOINT = "POST /tasks/{id}/checkpoint"
LEASE = "POST /accounts/lease"
RELEASE = "POST /accounts/release"
TASK_ID = "3f2a9c1e-5b7d-4e8a-9c3b-1d2e4f6a8b0c"


class Hooks:
    def __init__(self, refusal: Refusal | None = None) -> None:
        self.refusal = refusal
        self.events: list[str] = []
        self.sessions: list[object] = []

    def bind_session(self, session: object) -> None:
        self.sessions.append(session)

    async def before_start(self, task: ClaimedTask) -> Refusal | None:
        self.events.append("before")
        return self.refusal

    async def after_attempt(self, task: ClaimedTask, *, completed: bool) -> None:
        self.events.append(f"after:{completed}")


def done() -> Directive:
    return Directive("complete", result=TaskResult(summary="ok"))


def with_hooks(fake: FakeArgus, hooks: Hooks, sessions: list[ScriptedSession]) -> Any:
    worker, docker, _ = make_worker(fake, sessions)
    worker.hooks = hooks
    return worker, docker


async def test_hooks_wrap_the_container_and_see_the_completion() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    hooks = Hooks()
    worker, docker = with_hooks(fake, hooks, [ScriptedSession([done()])])
    await worker.run()
    assert hooks.events == ["before", "after:True"]
    assert len(hooks.sessions) == 1  # the usage relay reads this session's turns
    assert "run" in docker.verbs()


async def test_idle_housekeeping_runs_before_each_claim_and_never_blocks_it() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())

    class Idle(Hooks):
        async def on_idle(self) -> None:
            self.events.append(
                f"idle:{CLAIM in fake.seen()}:{HEARTBEAT in fake.seen()}"
            )
            raise RuntimeError("sweep broke")

    hooks = Idle()
    worker, _ = with_hooks(fake, hooks, [ScriptedSession([done()])])
    await worker.run()
    # Before each claim, after the initial heartbeat publishes node_id; a failure still claims.
    assert hooks.events == ["idle:False:True", "before", "after:True", "idle:True:True"]


async def test_the_live_log_is_drained_before_an_ask_is_sent() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    fake.on(ASK, {"id": "d1", "paused": False})

    class Draining(Hooks):
        async def drain_live_log(self) -> None:
            self.events.append(f"drain:{ASK in fake.seen()}")

    hooks = Draining()
    session = ScriptedSession([Directive("ask", "which db?"), done()])
    worker, _ = with_hooks(fake, hooks, [session])
    await worker.run()
    assert "drain:False" in hooks.events  # before the ask reached the API
    assert ASK in fake.seen()


async def test_a_lost_claim_still_runs_the_after_step_as_not_completed() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    fake.on(COMPLETE, err(409, "stale_attempt"))
    hooks = Hooks()
    worker, _ = with_hooks(fake, hooks, [ScriptedSession([done()])])
    await worker.run()
    assert hooks.events == ["before", "after:False"]


async def test_a_refusal_blocks_with_the_flag_and_never_starts_a_container() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    hooks = Hooks(Refusal("env_workspace_prior_unproven", "nope", True))
    worker, docker = with_hooks(fake, hooks, [ScriptedSession([done()])])
    await worker.run()
    body = fake.bodies(BLOCK)[0]
    assert body["workspace_refused"] is True
    assert "run" not in docker.verbs()
    assert hooks.events == ["before"]
    assert RELEASE in fake.seen()
    # The fallback report for an older server follows the block that ended the claim:
    # before it, the API refuses it (`claim_open`).
    seen = fake.seen()
    assert [b["state"] for b in fake.bodies(CHECKPOINT)] == [
        "running",
        "nothing_to_save",
    ]
    assert seen.index(BLOCK) < seen.index(CHECKPOINT)


async def test_a_refusal_with_work_sends_no_checkpoint_report() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    hooks = Hooks(Refusal("env_workspace_prior_unavailable", "nope", False))
    worker, _ = with_hooks(fake, hooks, [ScriptedSession([done()])])
    await worker.run()
    assert fake.bodies(BLOCK)[0].get("workspace_refused") is None
    assert fake.bodies(CHECKPOINT) == []


async def test_the_claim_is_renewed_while_the_preflight_runs() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())

    class SlowPreflight(Hooks):
        async def before_start(self, task: ClaimedTask) -> Refusal | None:
            await worker.beat()
            return await super().before_start(task)

    worker, _ = with_hooks(fake, SlowPreflight(), [ScriptedSession([done()])])
    await worker.run()
    held = [{"task_id": "t1", "attempt": 1}]
    beats = [b["leases"] for b in fake.bodies("POST /agents/me/heartbeat")]
    assert held in [[{k: x[k] for k in held[0]} for x in beat] for beat in beats]


HEARTBEAT = "POST /agents/me/heartbeat"
FAIL = "POST /tasks/{id}/fail"
ENDINGS = ["claim_rejected", "agent_lost", "stop"]


def assert_nothing_reported(fake: FakeArgus) -> None:
    assert not {COMPLETE, FAIL, BLOCK} & set(fake.seen())
    assert RELEASE in fake.seen()


@pytest.mark.parametrize("ending", ENDINGS)
async def test_a_claim_that_ends_during_the_preflight_interrupts_it(
    ending: str,
) -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())

    class Suspended(Hooks):
        async def before_start(self, task: ClaimedTask) -> Refusal | None:
            self.events.append("before")
            try:
                await end_claim(worker, fake, ending)
                await asyncio.Event().wait()  # only a cancellation gets out
            finally:
                self.events.append("interrupted")
            return None

    hooks = Suspended()
    worker, docker, factory = make_worker(fake, [ScriptedSession([done()])])
    worker.hooks = hooks
    await worker.run()

    assert hooks.events == ["before", "interrupted", "after:False"]
    assert "run" not in docker.verbs()
    assert factory.created == 0
    assert_nothing_reported(fake)


async def test_a_cancellation_while_waiters_are_joined_still_interrupts_the_preflight() -> (
    None
):
    joining = asyncio.Event()

    class SlowToCancel(asyncio.Event):
        async def wait(self) -> Literal[True]:
            try:
                return await super().wait()
            except asyncio.CancelledError:
                joining.set()
                return await super().wait()  # holds the join until cancelled again

    class Suspended(Hooks):
        async def before_start(self, task: ClaimedTask) -> Refusal | None:
            self.events.append("before")
            claim.lost.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.events.append("interrupted")
            return None

    hooks = Suspended()
    worker, _, _ = make_worker(FakeArgus(), [])
    worker.stop = SlowToCancel()
    task = ClaimedTask.model_validate(task_json())
    claim = Claim(task)
    preflight = asyncio.ensure_future(worker._preflight(claim, hooks, task))
    await joining.wait()
    preflight.cancel()
    with pytest.raises(asyncio.CancelledError):
        await preflight

    assert hooks.events == ["before", "interrupted"]


@pytest.mark.parametrize("ending", ["claim_rejected", "agent_lost", "unconfirmed"])
async def test_the_claim_is_confirmed_after_the_preflight_before_anything_starts(
    ending: str,
) -> None:
    """The claim ended, or cannot be confirmed, without any heartbeat noticing yet."""
    fake = FakeArgus()
    fake.on(CLAIM, task_json())

    def rejects(body: dict[str, Any]) -> Any:
        if ending == "agent_lost":
            return heartbeat_reply(state="lost")
        if ending == "unconfirmed":
            return err(503, "unavailable") if body["leases"] else heartbeat_reply()
        return heartbeat_reply(
            rejected=[x | {"code": "not_claimed"} for x in body["leases"]]
        )

    class EndedQuietly(Hooks):
        async def before_start(self, task: ClaimedTask) -> Refusal | None:
            fake.on(HEARTBEAT, rejects)
            return await super().before_start(task)

    hooks = EndedQuietly()
    worker, docker, factory = make_worker(fake, [ScriptedSession([done()])])
    worker.hooks = hooks
    await worker.run()

    assert hooks.events == ["before", "after:False"]
    assert "run" not in docker.verbs()
    assert factory.created == 0
    assert_nothing_reported(fake)


async def test_a_refusal_after_the_claim_ended_is_not_reported() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())

    class RefusesLate(Hooks):
        async def before_start(self, task: ClaimedTask) -> Refusal | None:
            await end_claim(worker, fake, "claim_rejected")
            return Refusal("env_workspace_invalid", "nope")

    worker, _ = with_hooks(fake, RefusesLate(), [ScriptedSession([done()])])
    await worker.run()

    assert_nothing_reported(fake)


@pytest.mark.parametrize("ending", ENDINGS)
async def test_a_claim_that_ends_while_the_container_starts_gets_no_session(
    ending: str,
) -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())

    class SlowStart(StubDocker):
        async def run(self, *args: str) -> tuple[int, str, str]:
            if args[0] in ("run", "create"):
                await end_claim(worker, fake, ending)
            return await super().run(*args)

    hooks = Hooks()
    worker, docker, factory = make_worker(
        fake, [ScriptedSession([done()])], docker=SlowStart()
    )
    worker.hooks = hooks
    await worker.run()

    assert "kill" in docker.verbs()  # the container that did start is stopped
    assert factory.created == 0
    assert hooks.events == ["before", "after:False"]
    assert_nothing_reported(fake)


@pytest.mark.parametrize("ending", ENDINGS)
async def test_a_claim_that_ends_while_the_session_starts_interrupts_it(
    ending: str,
) -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    events: list[str] = []

    class Wiring(ScriptedSession):
        async def start(self, task: ClaimedTask, env: dict[str, str]) -> None:
            try:
                await end_claim(worker, fake, ending)
                await asyncio.Event().wait()  # the model would launch after this
                events.append("launched")
            finally:
                events.append("interrupted")

    worker, docker, _ = make_worker(fake, [Wiring([done()])])
    worker.hooks = Hooks()
    await worker.run()

    assert events == ["interrupted"]
    assert "kill" in docker.verbs()
    assert_nothing_reported(fake)


@pytest.mark.parametrize(
    "reply",
    [
        heartbeat_reply(state="draining"),
        heartbeat_reply(
            rejected=[{"task_id": "t1", "attempt": 99, "code": "stale_attempt"}]
        ),
    ],
    ids=["drain", "another_attempt"],
)
async def test_a_drain_or_another_attempts_rejection_lets_the_held_task_run(
    reply: dict[str, Any],
) -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())

    class Beats(Hooks):
        async def before_start(self, task: ClaimedTask) -> Refusal | None:
            fake.on(HEARTBEAT, reply)
            await worker.beat()
            return await super().before_start(task)

    hooks = Beats()
    worker, _ = with_hooks(fake, hooks, [ScriptedSession([done()])])
    await worker.run()

    assert hooks.events == ["before", "after:True"]
    assert fake.bodies(COMPLETE)


def git(cwd: Path, *args: str) -> str:
    cfg = cwd.parent / "gitconfig"
    cfg.write_text("[user]\n\tname = T\n\temail = t@example.invalid\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_SYSTEM": "/dev/null"}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("seed\n")
    git(seed, "add", "a.txt")
    git(seed, "commit", "-q", "-m", "seed")
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    return f"file://{bare}"


def lifecycle(
    fake: FakeArgus, tmp_path: Path, store: bool = True
) -> WorkspaceLifecycle:
    client = ArgusClient("http://argus.test", transport=fake.transport())
    client.agent_id = "agent-1"
    return WorkspaceLifecycle(
        client,
        group_dir=str(tmp_path / "group"),
        checkpoint_dir=str(tmp_path / "store") if store else None,
        prior_recheck_s=0,
    )


def claimed(remote: str, **over: Any) -> ClaimedTask:
    return ClaimedTask.model_validate(
        task_json(
            TASK_ID,
            project_repository=remote,
            required_capabilities=["repository:write"],
            **over,
        )
    )


async def test_unpublished_work_is_checkpointed_after_the_claim_ended(
    tmp_path: Path, remote: str
) -> None:
    fake = FakeArgus()
    life = lifecycle(fake, tmp_path)
    task = claimed(remote)
    assert await life.before_start(task) is None
    assert life.workspace is not None
    Path(life.workspace.path, "wip.txt").write_text("unpublished\n")
    await life.after_attempt(task, completed=False)
    posts = fake.bodies(CHECKPOINT)
    assert [b["state"] for b in posts] == ["running", "saved"]
    assert posts[1]["detail"].startswith("checkpoint:")


async def test_a_clean_workspace_reports_nothing_to_save_with_proof(
    tmp_path: Path, remote: str
) -> None:
    fake = FakeArgus()
    life = lifecycle(fake, tmp_path)
    task = claimed(remote)
    assert await life.before_start(task) is None
    await life.after_attempt(task, completed=False)
    assert [b["state"] for b in fake.bodies(CHECKPOINT)] == [
        "running",
        "nothing_to_save",
    ]


async def test_a_completed_attempt_with_unpublished_work_reports_failed(
    tmp_path: Path, remote: str
) -> None:
    fake = FakeArgus()
    life = lifecycle(fake, tmp_path)
    task = claimed(remote)
    await life.before_start(task)
    assert life.workspace is not None
    Path(life.workspace.path, "wip.txt").write_text("x\n")
    await life.after_attempt(task, completed=True)
    states = [(b["state"], b.get("detail")) for b in fake.bodies(CHECKPOINT)]
    assert states == [("running", None), ("failed", "env_checkpoint_unpublished_work")]


async def test_tasks_without_write_access_report_no_checkpoint_step(
    tmp_path: Path, remote: str
) -> None:
    fake = FakeArgus()
    life = lifecycle(fake, tmp_path)
    task = ClaimedTask.model_validate(task_json(TASK_ID, project_repository=remote))
    assert await life.before_start(task) is None
    await life.after_attempt(task, completed=False)
    assert fake.bodies(CHECKPOINT) == []


async def test_a_refused_workspace_comes_back_as_a_refusal(tmp_path: Path) -> None:
    fake = FakeArgus()
    life = lifecycle(fake, tmp_path)
    task = claimed("https://user:secret@git.example.test/o/r.git")
    refusal = await life.before_start(task)
    assert refusal is not None
    assert refusal.reason == "env_workspace_remote_mismatch"
    assert refusal.workspace_refused is False


# -- a checkpoint saved after the claim: the restore re-runs while the fence waits ----

PRIOR = "GET /tasks/3f2a9c1e-5b7d-4e8a-9c3b-1d2e4f6a8b0c/prior-workspaces"


def late_save_setup(
    tmp_path: Path, remote: str, *, existing: bool = False
) -> tuple[WorkspaceLifecycle, WorkspaceLifecycle, Path]:
    """`old` (another agent, its own group) saves into `staged`; `new` claims attempt 2
    on the same node with an empty store until the test copies `staged` over."""
    old_fake = FakeArgus()
    old_client = ArgusClient("http://argus.test", transport=old_fake.transport())
    old_client.agent_id = "agent-0"
    staged = tmp_path / "staged"
    old = WorkspaceLifecycle(
        old_client,
        group_dir=str(tmp_path / "old-group"),
        checkpoint_dir=str(staged),
        prior_recheck_s=0,
    )
    new = lifecycle(FakeArgus(), tmp_path)
    return old, new, staged


async def save_prior_work(old: WorkspaceLifecycle, remote: str) -> None:
    first = claimed(remote)
    assert await old.before_start(first) is None
    assert old.workspace is not None
    Path(old.workspace.path, "wip.txt").write_text("unpublished\n")
    await old.after_attempt(first, completed=False)


def prior_row(node_id: str, state: str | None) -> dict[str, Any]:
    return {
        "attempt": 1,
        "owner_agent_id": "agent-0",
        "owner_node_id": node_id,
        "owner_status": "ended",
        "checkpoint_state": state,
    }


def lifecycle_with_fake(
    tmp_path: Path,
) -> tuple[WorkspaceLifecycle, FakeArgus]:
    fake = FakeArgus()
    return lifecycle(fake, tmp_path), fake


@pytest.mark.parametrize("ticks", [5, 20])
async def test_a_checkpoint_saved_after_the_claim_is_restored_not_refused(
    tmp_path: Path, remote: str, ticks: int
) -> None:
    import shutil

    old, _, staged = late_save_setup(tmp_path, remote)
    await save_prior_work(old, remote)
    new, fake = lifecycle_with_fake(tmp_path)
    store = tmp_path / "store"
    reads = 0

    def reply(_: dict[str, Any]) -> Any:
        nonlocal reads
        reads += 1
        if reads < ticks:
            return [prior_row(new.node_id, "running")]
        shutil.copytree(staged, store, dirs_exist_ok=True)
        return [prior_row(new.node_id, "saved")]

    fake.on(PRIOR, reply)
    task = claimed(remote, attempt=2, prior_workspaces=[prior_row(new.node_id, None)])
    assert await new.before_start(task) is None
    assert new.workspace is not None
    assert Path(new.workspace.path, "wip.txt").read_text() == "unpublished\n"
    assert reads == ticks


async def test_a_checkpoint_that_never_appears_blocks_after_the_window(
    tmp_path: Path, remote: str
) -> None:
    from argus_worker.workspace.lifecycle import PRIOR_RECHECKS

    new, fake = lifecycle_with_fake(tmp_path)
    fake.on(PRIOR, lambda _: [prior_row(new.node_id, "running")])
    task = claimed(remote, attempt=2, prior_workspaces=[prior_row(new.node_id, None)])
    refusal = await new.before_start(task)
    assert refusal is not None
    assert refusal.reason == "env_workspace_prior_unverified"
    assert refusal.workspace_refused is True
    assert fake.seen().count(PRIOR) == PRIOR_RECHECKS
    # The claim is still open here: a report now would only be refused `claim_open`.
    assert fake.bodies(CHECKPOINT) == []


async def test_a_prior_row_that_turns_nothing_to_save_ends_the_wait(
    tmp_path: Path, remote: str
) -> None:
    new, fake = lifecycle_with_fake(tmp_path)
    rows = iter(["running", "running", "nothing_to_save"])
    fake.on(PRIOR, lambda _: [prior_row(new.node_id, next(rows))])
    task = claimed(remote, attempt=2, prior_workspaces=[prior_row(new.node_id, None)])
    assert await new.before_start(task) is None
    assert fake.seen().count(PRIOR) == 3


async def test_a_late_checkpoint_that_conflicts_replaces_nothing(
    tmp_path: Path, remote: str
) -> None:
    import shutil

    old, _, staged = late_save_setup(tmp_path, remote)
    await save_prior_work(old, remote)
    new, fake = lifecycle_with_fake(tmp_path)
    store = tmp_path / "store"
    # This instance already holds different unpublished work at the claim.
    first = claimed(remote)
    assert await new.before_start(first) is None
    assert new.workspace is not None
    path = new.workspace.path
    own = Path(path, "other.txt")
    own.write_text("mine\n")
    reads = 0

    def reply(_: dict[str, Any]) -> Any:
        nonlocal reads
        reads += 1
        if reads < 3:
            return [prior_row(new.node_id, "running")]
        shutil.copytree(staged, store, dirs_exist_ok=True)
        return [prior_row(new.node_id, "saved")]

    fake.on(PRIOR, reply)
    task = claimed(remote, attempt=2, prior_workspaces=[prior_row(new.node_id, None)])
    refusal = await new.before_start(task)
    assert refusal is not None
    assert refusal.reason.startswith("env_checkpoint")
    assert own.read_text() == "mine\n"
    assert not Path(path, "wip.txt").exists()


async def test_the_session_gets_the_attempts_inputs_and_knowledge(
    tmp_path: Path,
) -> None:
    patch = b"diff --git a/x b/x\n"

    async def body() -> AsyncIterator[bytes]:  # the worker streams it
        yield patch

    fake = FakeArgus()
    ref = {"project": "demo", "summary": "", "stale": False}
    fake.on(
        CLAIM,
        task_json(
            TASK_ID,
            knowledge_refs=[
                ref | {"page_id": "gone", "title": "Gone", "why": "match"},
                ref | {"page_id": "long", "title": "Long", "why": "pinned"},
            ],
        ),
    )
    fake.on(
        f"GET /tasks/{TASK_ID}/inputs",
        lambda _: {
            "inputs": [
                {
                    "id": "7d0f3c52-1f0b-4a58-8f0e-2b7f5a0c9d11",
                    "task_id": TASK_ID,
                    "name": "fix.patch",
                    "media_type": "text/x-diff",
                    "size": len(patch),
                    "sha256": hashlib.sha256(patch).hexdigest(),
                    "attached_by": "admin",
                    "created_at": "2026-12-29T00:00:00Z",
                    "receipts": [],
                }
            ]
        },
    )
    fake.on(
        "GET /artifacts/7d0f3c52-1f0b-4a58-8f0e-2b7f5a0c9d11/content",
        httpx.Response(200, content=body()),
    )
    fake.on("GET /knowledge/pages/long", {"body": "x" * 5_000})
    fake.on("GET /knowledge/pages/gone", err(404, "not_found"))
    session = ScriptedSession([done()])
    worker, _, _ = make_worker(fake, [session])
    group = tmp_path / "group"
    worker.hooks = NativeAttemptHooks(worker.client, group_dir=str(group))
    await worker.run()

    assert session.ctx is not None
    context = session.ctx.prompt
    # The container mounts the instance directory at the host's path.
    path = group / "task-inputs" / TASK_ID / "fix.patch"
    assert f"- {path} · {len(patch)} bytes" in "\n".join(context.lines)
    pinned, unread = context.knowledge
    assert (pinned["title"], len(pinned["body"]), pinned["truncated"]) == (
        "Long",
        4_000,
        True,
    )
    assert unread["title"] == "Gone" and "body" not in unread
