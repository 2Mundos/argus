"""A scripted task through the supervisor loop with the real workspace lifecycle.

The first test runs against the real API app over ASGI (claim, fail and checkpoint
are the server's own); the account lease is answered locally, since the credential
proxy is not under test here. The second plays a paused ask against the scripted API.
The last group sends an engine's final reply through the real session adapter, loop,
hooks and API to a routine's findings (task deliverable 3.4.1, routines 3.3).
"""

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_api.secrets import MemorySecretStore
from argus_api.tasks.delivery import PrChecker
from argus_core.accounts import AccountLease
from argus_core.tasks import ClaimedTask, TaskResult
from argus_worker.api_client import ArgusClient
from argus_worker.delivery import FORGE_TOKEN_VARS
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.loop import Worker
from argus_worker.relays.changes import CHANGES_RELAY_FILE
from argus_worker.relays.milestones import MILESTONE_RELAY_FILE
from argus_worker.relays.stderr_tail import STDERR_TAIL_ARTIFACT, STDERR_TAIL_POINTER
from argus_worker.runner import ContainerRunner
from argus_worker.sessions.base import (
    Call,
    Directive,
    ScriptedFactory,
    ScriptedSession,
    SessionContext,
    Step,
)
from argus_worker.sessions.engine import Command, EngineSession, Outcome, Run
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.wiring import Wiring
from argus_worker.workspace.checkout import task_workspace_path
from argus_worker.workspace.lifecycle import WorkspaceLifecycle
from worker_support import (
    FakeArgus,
    StubDocker,
    free_port,
    lease_json,
    make_settings,
    make_worker,
    task_json,
)

ADMIN_TOKEN = "native-task-admin-" + "n" * 32
URL = "https://git.example.test/org/repo"
TASK_ID = "7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f"


def git(cwd: Path, *args: str) -> str:
    cfg = cwd.parent / "gitconfig"
    cfg.write_text("[user]\n\tname = T\n\temail = t@example.invalid\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_SYSTEM": "/dev/null"}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A remote that `URL` resolves to, through the HOME gitconfig the worker's git reads."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("seed\n")
    git(seed, "add", "a.txt")
    git(seed, "commit", "-q", "-m", "seed")
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    h = tmp_path / "home"
    h.mkdir()
    (h / ".gitconfig").write_text(f'[url "file://{bare}"]\n\tinsteadOf = {URL}\n')
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(h))
    return h


class LeaseLocally(httpx.AsyncBaseTransport):
    """The real API for everything but the account lease and release."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/accounts/lease"):
            import json

            body = json.loads(request.content)
            return httpx.Response(200, json=lease_json(body["role"]))
        if path.endswith("/accounts/release"):
            return httpx.Response(204)
        return await self.inner.handle_async_request(request)


async def test_failed_attempt_checkpoints_after_the_claim_ended_on_the_real_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")
    async with app.router.lifespan_context(app):
        asgi = httpx.ASGITransport(app=app)
        admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
        boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
        await admin._call(
            "PUT", "/projects/demo", {"name": "Demo", "repository_url": URL}
        )
        created = await admin._call(
            "POST",
            "/tasks",
            {
                "project": "demo",
                "title": "t",
                "required_capabilities": ["repository:write"],
                "max_attempts": 1,
            },
        )
        task_id = created["id"]
        settings = make_settings(
            ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
            ARGUS_BOOTSTRAP_TOKEN=boot["token"],
            ARGUS_KEEP_ALIVE="0",
        )
        client = ArgusClient(settings.api_url, transport=LeaseLocally(asgi))
        group = f"{settings.options.workspaces_root}/{settings.instance_id}"
        store = tmp_path / "store"
        lifecycle = WorkspaceLifecycle(
            client, group_dir=group, checkpoint_dir=str(store), prior_recheck_s=0
        )

        def write_wip() -> None:
            Path(task_workspace_path(group, task_id), "wip.txt").write_text("wip\n")

        session = ScriptedSession(
            [Call(write_wip), Directive("fail", "boom", reason="verification_failed")]
        )
        runner = ContainerRunner(StubDocker(), settings.instance_id)
        worker = Worker(
            settings, client, ScriptedFactory([session]), runner, hooks=lifecycle
        )
        await worker.run()

        state = await admin._call("GET", f"/tasks/{task_id}")
        assert state["finalization"]["checkpoint"]["state"] == "saved"
        assert state["finalization"]["checkpoint"]["detail"].startswith("checkpoint:")
        assert any((store / task_id).iterdir())
        await admin.aclose()
        await client.aclose()


async def test_native_retry_restores_the_checkpoint_from_argus_checkpoint_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    """The launcher's ARGUS_CHECKPOINT_DIR: attempt 1 saves, attempt 2 restores."""
    # One host: the agent registration and the checkpoint name the same node.
    monkeypatch.setenv("ARGUS_NODE_ID", "node-1")
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")
    async with app.router.lifespan_context(app):
        asgi = httpx.ASGITransport(app=app)
        admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
        await admin._call(
            "PUT", "/projects/demo", {"name": "Demo", "repository_url": URL}
        )
        created = await admin._call(
            "POST",
            "/tasks",
            {
                "project": "demo",
                "title": "t",
                "required_capabilities": ["repository:write"],
                "max_attempts": 2,
            },
        )
        task_id = created["id"]
        store = tmp_path / "checkpoints"
        seen: list[str] = []

        async def attempt(steps: list[Step]) -> str:
            boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
            settings = make_settings(
                ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
                ARGUS_CHECKPOINT_DIR=str(store),
                ARGUS_WORKER_INSTANCE="native",
                ARGUS_BOOTSTRAP_TOKEN=boot["token"],
                ARGUS_KEEP_ALIVE="0",
            )
            group = f"{settings.options.workspaces_root}/{settings.instance_id}"
            Path(group).mkdir(parents=True, exist_ok=True)
            client = ArgusClient(settings.api_url, transport=LeaseLocally(asgi))
            hooks = WorkspaceLifecycle(
                client,
                group_dir=group,
                checkpoint_dir=settings.options.checkpoint_dir,
                prior_recheck_s=0,
            )
            runner = ContainerRunner(StubDocker(), settings.instance_id)
            session = ScriptedSession(steps)
            worker = Worker(
                settings, client, ScriptedFactory([session]), runner, hooks=hooks
            )
            await worker.run()
            await client.aclose()
            return group

        def write_wip() -> None:
            ws = task_workspace_path(f"{tmp_path}/ws/native", task_id)
            Path(ws, "wip.txt").write_text("wip\n")

        def read_wip() -> None:
            ws = task_workspace_path(f"{tmp_path}/ws/native", task_id)
            seen.append(Path(ws, "wip.txt").read_text())

        group = await attempt(
            [Call(write_wip), Directive("fail", "boom", reason="verification_failed")]
        )
        state = await admin._call("GET", f"/tasks/{task_id}")
        checkpoint = state["finalization"]["checkpoint"]
        assert checkpoint["state"] == "saved", checkpoint
        assert checkpoint["detail"] != "env_checkpoint_store_missing"
        assert any((store / task_id).iterdir())

        # The next attempt starts from a fresh workspace and restores the work.
        import shutil

        shutil.rmtree(task_workspace_path(group, task_id))
        await attempt(
            [Call(read_wip), Directive("fail", "boom", reason="verification_failed")]
        )
        assert seen == ["wip\n"]
        await admin.aclose()


async def test_a_paused_ask_that_ends_without_an_answer_still_checkpoints(
    tmp_path: Path, home: Path
) -> None:
    fake = FakeArgus()
    fake.on(
        "POST /tasks/claim",
        task_json(
            TASK_ID,
            project_repository=URL,
            required_capabilities=["repository:write"],
        ),
    )
    session = ScriptedSession([Directive("ask", "which db?")])
    worker, _, _ = make_worker(
        fake, [session], ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws")
    )
    fake.hooks["POST /tasks/{id}/ask"] = worker.request_stop
    settings = make_settings(ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"))
    group = f"{settings.options.workspaces_root}/{settings.instance_id}"
    worker.hooks = WorkspaceLifecycle(
        worker.client, group_dir=group, checkpoint_dir=str(tmp_path / "store")
    )
    worker.client.agent_id = "agent-1"

    def write_wip() -> None:
        Path(task_workspace_path(group, TASK_ID), "wip.txt").write_text("wip\n")

    session.steps.insert(0, Call(write_wip))
    await worker.run()

    keys = fake.seen()
    assert keys.index("POST /tasks/{id}/ask") < keys.index(
        "POST /tasks/{id}/checkpoint"
    )
    assert [b["state"] for b in fake.bodies("POST /tasks/{id}/checkpoint")] == [
        "running",
        "saved",
    ]


def test_worker_settings_accepts_long_workspaces_root_and_checkpoint_recovery_dirs(
    tmp_path: Path,
) -> None:
    long_root = str(tmp_path / ("long-workspaces-root-" + "x" * 60))
    assert len(long_root) > 56
    ckpt_dir = str(tmp_path / "ckpt")
    rec_dir = str(tmp_path / "recovery")
    settings = make_settings(
        ARGUS_WORKSPACES_ROOT=long_root,
        ARGUS_CHECKPOINT_DIR=ckpt_dir,
        ARGUS_WORKSPACE_RECOVERY_DIR=rec_dir,
    )
    assert settings.options.workspaces_root == long_root
    assert settings.options.checkpoint_dir == ckpt_dir
    assert settings.options.workspace_recovery_dir == rec_dir


async def test_end_to_end_native_hooks_through_real_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")
    async with app.router.lifespan_context(app):
        mem_store = MemorySecretStore()
        app.state.secrets = mem_store
        app.state.secrets_ok = True
        app.state.credential_proxy.resolver._secrets = mem_store
        asgi = httpx.ASGITransport(app=app)
        admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
        boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
        await admin._call(
            "PUT",
            "/projects/demo",
            {
                "name": "Demo",
                "repository_url": URL,
            },
        )
        await admin._call(
            "POST",
            "/projects/demo/integrations",
            {
                "kind": "forge",
                "name": "forge",
                "access": "read_write",
                "config": {"host": "git.example.test", "username": "bot"},
                "secret": {"token": "forge-test-token-never-exposed"},
            },
        )
        await admin._call(
            "PUT",
            "/settings/git.identity",
            {"value": {"name": "Worker Bot", "email": "bot@example.test"}},
        )
        created = await admin._call(
            "POST",
            "/tasks",
            {
                "project": "demo",
                "title": "ship feature",
                "required_capabilities": ["repository:write"],
                "deliverable": "pr_merged",
                "max_attempts": 1,
            },
        )
        task_id = created["id"]
        long_root = str(tmp_path / ("native-workspaces-" + "w" * 50))
        settings = make_settings(
            ARGUS_WORKSPACES_ROOT=long_root,
            ARGUS_BOOTSTRAP_TOKEN=boot["token"],
            ARGUS_CHECKPOINT_DIR=str(tmp_path / "store"),
            ARGUS_KEEP_ALIVE="0",
        )
        client = ArgusClient(settings.api_url, transport=LeaseLocally(asgi))
        group = f"{settings.options.workspaces_root}/{settings.instance_id}"
        Path(group).mkdir(parents=True, exist_ok=True)
        hooks = NativeAttemptHooks(
            client,
            group_dir=group,
            checkpoint_dir=settings.options.checkpoint_dir,
            prior_recheck_s=0,
            relay_interval_s=0.05,
        )
        seen_env: dict[str, str] = {}
        session_holder: dict[str, ScriptedSession] = {}

        def emit_relays() -> None:
            seen_env.update(session_holder["s"].env)
            sha = "a" * 40
            Path(group, CHANGES_RELAY_FILE).write_text(
                json.dumps(
                    {
                        "v": 1,
                        "task_id": task_id,
                        "attempt": 1,
                        "at": "2026-12-09T10:00:00Z",
                        "branch": f"argus/task-{task_id[:8]}",
                        "base": {"ref": "origin/main", "sha": sha},
                        "head": sha,
                        "commits": [{"sha": sha, "subject": "feat: x"}],
                        "files": [
                            {
                                "path": "a.txt",
                                "status": "M",
                                "added": 1,
                                "deleted": 0,
                                "binary": False,
                            }
                        ],
                        "untracked": [],
                        "patch": "diff --git a/a.txt b/a.txt\n",
                        "truncated": {"files": False, "patch": False},
                    }
                )
            )
            Path(group, MILESTONE_RELAY_FILE).write_text(
                json.dumps(
                    {
                        "v": 1,
                        "task_id": task_id,
                        "attempt": 1,
                        "run_key": f"r1:{task_id}:a:claude:claude:s",
                        "kind": "commit_created",
                        "message": "Committed changes",
                        "at": "2026-12-09T10:00:01Z",
                        "data": {"branch": "feat/x", "sha": "a" * 40},
                    }
                )
                + "\n"
            )

        summary = f"Opened {URL}/pull/42"
        session = ScriptedSession(
            [
                Call(emit_relays),
                Directive("complete", result=TaskResult(summary=summary)),
            ]
        )
        session_holder["s"] = session
        runner = ContainerRunner(StubDocker(), settings.instance_id)
        worker = Worker(
            settings, client, ScriptedFactory([session]), runner, hooks=hooks
        )
        await worker.run()

        assert seen_env["ARGUS_FORGE_REVIEW"] in ("required", "off")
        assert seen_env["ARGUS_GIT_AUTHOR_NAME"] == "Worker Bot"
        assert seen_env["ARGUS_GIT_AUTHOR_EMAIL"] == "bot@example.test"
        for var in FORGE_TOKEN_VARS:
            assert var not in seen_env

        state = await admin._call("GET", f"/tasks/{task_id}")
        assert state["state"] in ("done", "in_review")
        assert state["finalization"]["checkpoint"]["state"] == "nothing_to_save"
        assert state["progress_kind"] == "pr_opened"
        assert state["progress_data"]["url"] == f"{URL}/pull/42"
        changes = await admin._call("GET", f"/tasks/{task_id}/changes")
        assert changes["files"][0]["path"] == "a.txt"
        await admin.aclose()
        await client.aclose()


async def test_session_lost_uploads_stderr_tail_and_includes_excerpt(
    tmp_path: Path, home: Path
) -> None:
    fake = FakeArgus()
    fake.on(
        "POST /tasks/claim",
        task_json(
            TASK_ID,
            project_repository=URL,
            required_capabilities=["repository:write"],
        ),
    )
    settings = make_settings(
        ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"), ARGUS_KEEP_ALIVE="0"
    )
    group = f"{settings.options.workspaces_root}/{settings.instance_id}"
    Path(group).mkdir(parents=True, exist_ok=True)
    session = ScriptedSession([None])
    worker, _, _ = make_worker(
        fake,
        [session],
        ARGUS_WORKSPACES_ROOT=settings.options.workspaces_root,
        ARGUS_KEEP_ALIVE="0",
    )
    worker.client.agent_id = "agent-1"

    async def fake_docker_run(args: list[str]) -> tuple[str, str]:
        if args[0] == "inspect":
            return f"137|false|false|/argus-{settings.instance_id}-{TASK_ID[:12]}-1", ""
        return "stdout line\n", "fatal: synthetic crash\n"

    worker.hooks = NativeAttemptHooks(
        worker.client,
        group_dir=group,
        checkpoint_dir=str(tmp_path / "store"),
        docker_run=fake_docker_run,
        prior_recheck_s=0,
    )
    await worker.run()

    keys = fake.seen()
    assert keys.index("POST /tasks/{id}/artifacts") < keys.index(
        "POST /tasks/{id}/fail"
    )
    fail_body = fake.bodies("POST /tasks/{id}/fail")[0]
    assert fail_body["reason"] == "session_lost"
    assert "fatal: synthetic crash" in fail_body["error"]
    assert fail_body["error"].endswith(STDERR_TAIL_POINTER)
    assert STDERR_TAIL_ARTIFACT in fail_body["error"]


# -- a routine run's structured completion, engine reply to findings -------------------

FINDING = {
    "key": "pip:GHSA-xxxx",
    "title": "Decide on the major upgrade of examplelib",
    "spec": "The advisory is fixed only in 3.0, a major upgrade.",
    "acceptance": ["the owner accepts the upgrade or the risk"],
    "priority": 5,
}
NOOP = {
    "outcome": "noop",
    "reason": "no safe minimal fix: the only fixed version is a major upgrade",
    "evidence": ["uv run pip-audit: GHSA-xxxx, fixed in 3.0.0 (locked 2.9.1)"],
}
PULL = f"{URL}/pulls/42"
SHA = "d" * 40


def reply(data: object = None, *, summary: str = "audited", prose: str = "") -> str:
    body = {"summary": summary} | ({} if data is None else {"data": data})
    return f"{prose}COMPLETE: {json.dumps(body)}"


class ReplyEngine:
    """An engine that answers each turn with the next reply; `act` edits the checkout."""

    name = "claude"
    resumable = True

    def __init__(self, replies: list[str], act: Callable[[Path], object]) -> None:
        self.replies = list(replies)
        self.act: Callable[[Path], object] | None = act
        self.prompts: list[str] = []
        self.workdir = Path()

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        self.workdir = Path(ctx.workdir)
        return Wiring()

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        pass

    def command(self, run: Run) -> Command:
        self.prompts.append(run.prompt)
        return Command(("engine",))

    def parse(self, result: ExecResult, now: datetime) -> Outcome:
        if self.act is not None:
            self.act(self.workdir)
            self.act = None
        return Outcome("complete", self.replies.pop(0), session_id="s-1")

    async def close(self) -> None:
        pass


class EngineFactory:
    def __init__(self, engine: ReplyEngine) -> None:
        self.runtime_providers = ["anthropic"]
        self.engine = engine

    def create(self, task: ClaimedTask) -> EngineSession:
        return EngineSession(self.engine, task)


class GitDocker(StubDocker):
    """Runs a `git` exec for real: the workspace has the same path in the container."""

    async def run(self, *args: str, **kw: Any) -> tuple[int, str, str]:
        if args[0] == "exec" and "git" in args:
            argv = args[args.index("git") :]
            res = subprocess.run(
                argv, cwd=args[args.index("-w") + 1], capture_output=True, text=True
            )
            return res.returncode, res.stdout, res.stderr
        return await super().run(*args, stdin=kw.get("stdin"))


class Forge:
    """The project's Gitea: at most one task branch and one pull request for it (#42),
    and an older merged one from somebody else's branch (#7)."""

    def __init__(self, *, branch: bool = False, pr: str | None = None) -> None:
        self.branch, self.pr = branch, pr
        self.task_branch = ""
        self.writes: list[str] = []

    def _pull(self) -> dict[str, Any]:
        merged = self.pr == "merged"
        return {
            "number": 42,
            "state": "closed" if merged else self.pr,
            "merged": merged,
            "merged_at": "2030-01-02T00:00:00Z" if merged else None,
            "created_at": "2030-01-01T00:00:00Z",
            "html_url": PULL,
            "head": {"sha": SHA, "ref": self.task_branch},
            "base": {"sha": "e" * 40, "ref": "main"},
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method != "GET":
            self.writes.append(f"{request.method} {path}")
        if path.endswith("/branches/main"):
            return httpx.Response(200, json={"commit": {"id": "e" * 40}})
        if path.endswith(f"/branches/{self.task_branch}") and self.branch:
            return httpx.Response(200, json={"commit": {"id": SHA}})
        if path.endswith("/pulls"):
            return httpx.Response(200, json=[self._pull()] if self.pr else [])
        if path.endswith("/pulls/42") and self.pr:
            return httpx.Response(200, json=self._pull())
        if path.endswith("/pulls/7"):
            other = {
                "number": 7,
                "state": "closed",
                "merged": True,
                "merged_at": "2020-01-02T00:00:00Z",
                "created_at": "2020-01-01T00:00:00Z",
                "head": {"sha": "f" * 40, "ref": "feat/node-bump"},
            }
            return httpx.Response(200, json=other)
        if path.endswith("/repos/org/repo"):
            return httpx.Response(200, json={"default_branch": "main"})
        return httpx.Response(404, json={})


async def run_routine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: list[str],
    *,
    forge: Forge | None = None,
    act: Callable[[Path], object] = lambda ws: None,
    template: Mapping[str, Any] | None = None,
    review: str = "off",
) -> tuple[dict[str, Any], list[dict[str, Any]], ReplyEngine]:
    """One run of a findings routine whose engine gives `replies`: the run task, every
    other task it led to (its findings) and the engine."""
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")
    forge = forge or Forge()
    async with app.router.lifespan_context(app):
        store = MemorySecretStore()
        app.state.secrets = store
        app.state.secrets_ok = True
        app.state.credential_proxy.resolver._secrets = store
        app.state.pr_checker = PrChecker(store, transport=httpx.MockTransport(forge))
        asgi = httpx.ASGITransport(app=app)
        admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
        call = admin._call
        boot = await call("POST", "/agents/bootstrap-tokens", {})
        await call("PUT", "/projects/demo", {"name": "Demo", "repository_url": URL})
        await call(
            "POST",
            "/projects/demo/integrations",
            {
                "kind": "forge",
                "name": "forge",
                "access": "read_write",
                "config": {"host": "git.example.test", "username": "bot"},
                "secret": {"token": "forge-test-token-never-exposed"},
            },
        )
        await call("PUT", "/settings/review.acceptance", {"value": False})
        await call(
            "PUT",
            "/settings/review.independent",
            {"value": {"mode": review, "max_rounds": 3}},
        )
        routine = await call(
            "PUT",
            "/projects/demo/routines/dependency-audit-fix",
            {
                "title": "Dependency audit",
                "schedule": "@daily",
                "findings": "approval",
                "template": {
                    "required_capabilities": ["repository:write"],
                    "deliverable": "pr_merged",
                    "allow_noop": True,
                    "max_attempts": 1,
                    **(template or {}),
                },
            },
        )
        run = await call("POST", f"/routines/{routine['id']}/run", {})
        task_id = run["task_id"]
        forge.task_branch = f"argus/task-{task_id[:8]}"
        settings = make_settings(
            ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
            ARGUS_BOOTSTRAP_TOKEN=boot["token"],
            ARGUS_KEEP_ALIVE="0",
        )
        client = ArgusClient(settings.api_url, transport=LeaseLocally(asgi))
        group = f"{settings.options.workspaces_root}/{settings.instance_id}"
        Path(group).mkdir(parents=True, exist_ok=True)
        engine = ReplyEngine(replies, act)
        worker = Worker(
            settings,
            client,
            EngineFactory(engine),
            ContainerRunner(GitDocker(), settings.instance_id),
            hooks=NativeAttemptHooks(
                client,
                group_dir=group,
                checkpoint_dir=str(tmp_path / "store"),
                prior_recheck_s=0,
                relay_interval_s=0.05,
            ),
        )
        await worker.run()
        task = await call("GET", f"/tasks/{task_id}")
        listed = (await call("GET", "/tasks"))["items"]
        found = [
            await call("GET", f"/tasks/{t['id']}") for t in listed if t["id"] != task_id
        ]
        await admin.aclose()
        await client.aclose()
    assert forge.writes == []  # Argus opened and merged nothing on the forge
    return task, found, engine


@pytest.mark.parametrize("review", ["off", "different_model"])
async def test_a_native_noop_run_files_its_findings_without_a_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, review: str
) -> None:
    # The summary names somebody else's PR: it must become neither this task's PR nor
    # something for the independent reviewer to read.
    text = reply(
        NOOP | {"findings": [FINDING]},
        summary=f"No safe fix; the Node advisory was fixed in {URL}/pulls/7",
        prose="Audited both lockfiles.\n\n",
    )
    task, found, engine = await run_routine(
        tmp_path, monkeypatch, [text], review=review
    )

    assert (task["state"], task["delivery_outcome"]) == ("succeeded", "noop")
    assert task["result"]["data"] == NOOP | {"findings": [FINDING]}
    assert task["result"]["summary"].startswith("No safe fix")
    assert task["continuation"]["artifacts"] == []
    [finding] = found
    assert finding["state"] == "awaiting_approval"  # a human still decides
    assert finding["deliverable"] == "response"
    assert finding["required_capabilities"] == []
    assert finding["input"]["routine_finding"]["key"] == FINDING["key"]
    assert len(engine.prompts) == 1  # understood at once
    assert '"outcome": "noop"' in engine.prompts[0]
    assert "`data.findings` is always present" in engine.prompts[0]


async def test_a_refused_noop_is_corrected_in_the_same_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    task, found, engine = await run_routine(
        tmp_path,
        monkeypatch,
        ["No safe minimal PR.", reply(NOOP | {"findings": [FINDING]})],
    )
    assert (task["state"], task["attempt"]) == ("succeeded", 1)
    assert len(found) == 1
    assert '"outcome": "noop"' in engine.prompts[1]  # the refusal says how


def commit(ws: Path) -> None:
    (ws / "a.txt").write_text("bumped\n")
    git(ws, "commit", "-qam", "bump")


@pytest.mark.parametrize(
    ("text", "setup", "why"),
    [
        ("No safe minimal PR is available.", {}, "deliverable_missing"),
        (reply(NOOP)[:-1], {}, "deliverable_missing"),  # truncated JSON
        (reply(NOOP | {"evidence": []}), {}, "a no-op needs result.data.evidence"),
        (reply(NOOP | {"reason": " "}), {}, "a no-op needs result.data.reason"),
        (reply(NOOP), {"template": {"allow_noop": False}}, "allow_noop is off"),
        (reply(NOOP), {"forge": Forge(branch=True)}, "differs from its base"),
        (reply(NOOP), {"forge": Forge(branch=True, pr="open")}, "has a pull request"),
        (
            reply(NOOP),
            {"act": lambda ws: (ws / "a.txt").write_text("bumped\n")},
            "uncommitted changes",
        ),
        (
            reply(NOOP),
            {"act": lambda ws: (ws / "fix.py").write_text("x = 1\n")},
            "uncommitted changes",
        ),
        (reply(NOOP), {"act": commit}, "unpublished commit"),
    ],
    ids=[
        "prose",
        "malformed",
        "no-evidence",
        "no-reason",
        "not-opted-in",
        "pushed-branch",
        "open-pr",
        "modified-file",
        "new-file",
        "local-commit",
    ],
)
async def test_an_invalid_native_noop_never_completes_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    text: str,
    setup: dict[str, Any],
    why: str,
) -> None:
    task, found, _ = await run_routine(tmp_path, monkeypatch, [text] * 6, **setup)
    assert task["state"] == "failed"
    assert why in task["error"]
    assert task["delivery_outcome"] is None
    assert found == []


async def test_a_native_run_that_fixes_code_still_needs_its_pr_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    # The PR is named in the prose only, before the JSON object that carries the data.
    text = reply({"findings": [FINDING]}, prose=f"Merged {PULL}\n")
    ok, found, _ = await run_routine(
        tmp_path / "a",
        monkeypatch,
        [text],
        act=commit,
        forge=Forge(branch=True, pr="merged"),
    )
    assert (ok["state"], ok["delivery_outcome"]) == ("succeeded", None)
    assert ok["progress_data"]["url"] == PULL
    assert len(found) == 1

    refused, found, _ = await run_routine(
        tmp_path / "b",
        monkeypatch,
        [text] * 6,
        act=commit,
        forge=Forge(branch=True, pr="open"),
    )
    assert refused["state"] == "failed"
    assert "not merged" in refused["error"]
    assert found == []


# -- an artifact deliverable ------------------------------------------------------------


class AttachingEngine(ReplyEngine):
    """Stores `report` in the claimed attempt before its first reply, with the upload
    `argus-task attach` ends in. The reply names no artifact id."""

    def __init__(self, replies: list[str], report: Callable[[], Any] | None) -> None:
        super().__init__(replies, lambda ws: None)
        self.report = report

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        if self.report is not None:
            await self.report()
            self.report = None


@pytest.mark.parametrize("attaches", [True, False], ids=["attached", "nothing"])
async def test_a_native_artifact_task_completes_with_what_its_attempt_attached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path, attaches: bool
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")

    async def docker_logs(args: list[str]) -> tuple[str, str]:
        # A session that logged something: the host stores its own `stderr-tail`.
        return ("0|true|false|/c", "") if args[0] == "inspect" else ("log line\n", "")

    async with app.router.lifespan_context(app):
        store = MemorySecretStore()
        app.state.secrets = store
        app.state.secrets_ok = True
        app.state.credential_proxy.resolver._secrets = store
        asgi = httpx.ASGITransport(app=app)
        admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
        boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
        await admin._call("PUT", "/projects/demo", {"name": "Demo"})
        created = await admin._call(
            "POST",
            "/tasks",
            {
                "project": "demo",
                "title": "write the report",
                "deliverable": "artifact",
                "max_attempts": 1,
            },
        )
        task_id = created["id"]
        settings = make_settings(
            ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
            ARGUS_BOOTSTRAP_TOKEN=boot["token"],
            ARGUS_KEEP_ALIVE="0",
        )
        client = ArgusClient(settings.api_url, transport=LeaseLocally(asgi))
        group = f"{settings.options.workspaces_root}/{settings.instance_id}"
        Path(group).mkdir(parents=True, exist_ok=True)

        async def report() -> None:
            await client.attach(task_id, 1, "report.md", b"# report", "text/markdown")

        engine = AttachingEngine(
            ["COMPLETE: report stored"] * 6, report if attaches else None
        )
        worker = Worker(
            settings,
            client,
            EngineFactory(engine),
            ContainerRunner(GitDocker(), settings.instance_id),
            hooks=NativeAttemptHooks(
                client,
                group_dir=group,
                checkpoint_dir=str(tmp_path / "store"),
                docker_run=docker_logs,
                prior_recheck_s=0,
                relay_interval_s=0.05,
            ),
        )
        await worker.run()
        task = await admin._call("GET", f"/tasks/{task_id}")
        stored = await admin._call("GET", f"/tasks/{task_id}/artifacts")
        await admin.aclose()
        await client.aclose()

    by_name = {a["name"]: a["id"] for a in stored}
    assert STDERR_TAIL_ARTIFACT in by_name  # stored, but never a result
    if attaches:
        assert task["state"] == "succeeded", task["error"]
        assert task["result"]["artifacts"] == [by_name["report.md"]]
    else:
        assert task["state"] == "failed"
        assert "attach an artifact" in task["error"]
