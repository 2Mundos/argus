"""A scripted task through the supervisor loop with the real workspace lifecycle.

The first test runs against the real API app over ASGI (claim, fail and checkpoint
are the server's own); the account lease is answered locally, since the credential
proxy is not under test here. The second plays a paused ask against the scripted API.
"""

import json
import os
import subprocess
from pathlib import Path

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_api.secrets import MemorySecretStore
from argus_core.tasks import TaskResult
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
    Step,
)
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
