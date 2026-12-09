"""The attempt hooks in the loop, and the workspace lifecycle plugged into them."""

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from argus_core.tasks import ClaimedTask, TaskResult
from argus_worker.api_client import ArgusClient
from argus_worker.loop import Refusal
from argus_worker.sessions.base import Directive, ScriptedSession
from argus_worker.workspace.lifecycle import WorkspaceLifecycle
from worker_support import FakeArgus, err, make_worker, task_json

CLAIM = "POST /tasks/claim"
COMPLETE = "POST /tasks/{id}/complete"
BLOCK = "POST /tasks/{id}/block"
CHECKPOINT = "POST /tasks/{id}/checkpoint"
LEASE = "POST /accounts/lease"
RELEASE = "POST /accounts/release"
TASK_ID = "3f2a9c1e-5b7d-4e8a-9c3b-1d2e4f6a8b0c"


class Hooks:
    def __init__(self, refusal: Refusal | None = None) -> None:
        self.refusal = refusal
        self.events: list[str] = []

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
    assert "run" in docker.verbs()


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
