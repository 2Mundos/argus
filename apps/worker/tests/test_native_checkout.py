"""A repository task starts its engine inside a populated task checkout.

The real worker loop, `NativeAttemptHooks`, session factory, Claude adapter and host
git run. The Argus API and Docker are fakes, and the forge is a local bare repository
that a temporary HOME maps the HTTPS URL to.
"""

import asyncio
import contextlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.loop import Worker
from argus_worker.sessions.paired import NativeSessionFactory
from argus_worker.workspace import checkout
from argus_worker.workspace.checkout import WorkspaceReady
from argus_worker.workspace.git import GitError, default_git
from worker_support import (
    FakeArgus,
    StubDocker,
    end_claim,
    lease_json,
    make_worker,
    task_json,
)

CLAIM = "POST /tasks/claim"
BLOCK = "POST /tasks/{id}/block"
COMPLETE = "POST /tasks/{id}/complete"
HEARTBEAT = "POST /agents/me/heartbeat"
CREDENTIAL = "POST /tasks/{id}/repository/credential"
TASK_ID = "3f2a9c1e-5b7d-4e8a-9c3b-1d2e4f6a8b0c"
BRANCH = "argus/task-3f2a9c1e"
REPOSITORY = "https://git.example.test/org/repo.git"
PASSWORD = "connect-pw-9f3a"
CONNECT = f"http://agent-1:{PASSWORD}@127.0.0.1:10256"


def git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def commit(bare: Path, branch: str, name: str, parent: str | None = None) -> str:
    """Add one commit holding the file `name` to `branch`. The author is part of the
    imported stream, so no git identity is configured anywhere."""
    message = f"add {name}"
    body = f"{name}\n"
    stream = (
        f"commit refs/heads/{branch}\n"
        "committer Fixture <fixture@example.invalid> 1700000000 +0000\n"
        f"data {len(message)}\n{message}\n"
        + (f"from {parent}\n" if parent else "")
        + f"M 100644 inline {name}\ndata {len(body)}\n{body}\n"
    )
    git(bare, "fast-import", "--quiet", stdin=stream)
    return git(bare, "rev-parse", f"refs/heads/{branch}")


def refs(repo: Path) -> str:
    return git(repo, "for-each-ref", "--format=%(refname) %(objectname)")


@dataclass
class Forge:
    bare: Path
    main: str


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Forge:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    (home / ".gitconfig").write_text(
        f'[url "file://{bare}"]\n\tinsteadOf = {REPOSITORY}\n'
    )
    return Forge(bare, commit(bare, "main", "README.md"))


class EngineDocker(StubDocker):
    """Answers the engine's `docker exec` and records what the model would have seen
    in the working directory it was started in. The path is the same on both sides of
    the workspace mount."""

    def __init__(self) -> None:
        super().__init__()
        self.turns: list[dict[str, Any]] = []

    async def run(self, *args: str, stdin: str | None = None) -> tuple[int, str, str]:
        if args[0] != "exec" or "claude" not in args:
            return await super().run(*args)
        self.calls.append(args)
        cwd = Path(args[args.index("-w") + 1])
        turn: dict[str, Any] = {"cwd": str(cwd)}
        if (cwd / ".git").is_dir():
            turn |= {
                "head": git(cwd, "rev-parse", "HEAD"),
                "branch": git(cwd, "symbolic-ref", "--short", "HEAD"),
                "status": git(cwd, "status", "--porcelain"),
                "files": sorted(p.name for p in cwd.iterdir() if p.name != ".git"),
            }
        self.turns.append(turn)
        result = {"type": "result", "is_error": False, "result": "done"}
        return 0, json.dumps(result) + "\n", ""


@dataclass
class Native:
    fake: FakeArgus
    docker: EngineDocker
    root: Path  # the instance directory

    @property
    def workspace(self) -> Path:
        return self.root / "task-workspaces" / TASK_ID

    def refusal(self) -> tuple[str, str]:
        (body,) = self.fake.bodies(BLOCK)
        return body["reason"], body["error"]


def native_worker(
    tmp_path: Path, repository: str | None = REPOSITORY, **task: Any
) -> tuple[Worker, Native]:
    fake = FakeArgus()
    fake.on(
        CLAIM,
        task_json(
            TASK_ID,
            project_repository=repository,
            command_guard_enabled=False,
            engine_lease=lease_json(connect_url=CONNECT),
            **task,
        ),
    )
    fake.on(f"GET /tasks/{TASK_ID}/inputs", lambda _: [])
    docker = EngineDocker()
    worker, _, _ = make_worker(
        fake, [], docker=docker, ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws")
    )
    root = tmp_path / "ws" / "inst-1"
    worker.factory = NativeSessionFactory()
    worker.hooks = NativeAttemptHooks(
        worker.client, group_dir=str(root), prior_recheck_s=0, probe_repository=True
    )
    return worker, Native(fake, docker, root)


async def run_native(
    tmp_path: Path, repository: str | None = REPOSITORY, **task: Any
) -> Native:
    worker, native = native_worker(tmp_path, repository, **task)
    await worker.run()
    return native


def unborn_workspace(tmp_path: Path) -> Path:
    """What an earlier worker left: initialized on the task branch, never fetched."""
    ws = tmp_path / "ws" / "inst-1" / "task-workspaces" / TASK_ID
    ws.mkdir(parents=True, mode=0o700)
    git(ws, "init", "-q", "--template=", "-b", BRANCH)
    git(ws, "remote", "add", "origin", REPOSITORY)
    return ws


def files_containing(root: Path, needle: str) -> list[Path]:
    return [
        p
        for p in root.rglob("*")
        if p.is_file() and not p.is_symlink() and needle.encode() in p.read_bytes()
    ]


@pytest.mark.parametrize("left_unborn", [False, True], ids=["new", "unborn"])
@pytest.mark.parametrize("capabilities", [[], ["repository:write"]], ids=["ro", "rw"])
async def test_the_engine_starts_in_a_checkout_of_the_default_branch(
    tmp_path: Path, forge: Forge, left_unborn: bool, capabilities: list[str]
) -> None:
    if left_unborn:
        unborn_workspace(tmp_path)
    before = refs(forge.bare)

    run = await run_native(tmp_path, required_capabilities=capabilities)

    assert run.docker.turns == [
        {
            "cwd": str(run.workspace),
            "head": forge.main,
            "branch": BRANCH,
            "status": "",
            "files": ["README.md"],
        }
    ]
    assert run.fake.bodies(COMPLETE)
    assert refs(forge.bare) == before  # preparation never writes to the forge
    assert files_containing(run.root, PASSWORD) == []
    assert files_containing(run.root, "pt-repository") == []


async def test_a_published_task_branch_is_checked_out_instead_of_the_default(
    tmp_path: Path, forge: Forge
) -> None:
    published = commit(forge.bare, BRANCH, "earlier.txt", forge.main)

    run = await run_native(tmp_path)

    (turn,) = run.docker.turns
    assert (turn["head"], turn["branch"]) == (published, BRANCH)
    assert turn["files"] == ["README.md", "earlier.txt"]


async def test_a_task_without_a_repository_stays_in_the_instance_directory(
    tmp_path: Path, forge: Forge
) -> None:
    run = await run_native(tmp_path, repository=None)

    assert run.docker.turns == [{"cwd": str(run.root)}]
    assert CREDENTIAL not in run.fake.seen()


async def test_work_in_an_existing_checkout_is_resumed_untouched(
    tmp_path: Path, forge: Forge
) -> None:
    ws = unborn_workspace(tmp_path)
    git(ws, "fetch", "-q", f"file://{forge.bare}", "main")
    git(ws, "checkout", "-q", "-B", BRANCH, forge.main)
    local = commit(ws, "scratch", "local.txt", forge.main)
    git(ws, "reset", "-q", "--hard", local)  # a commit only this workspace holds
    (ws / "staged.txt").write_text("staged\n")
    git(ws, "add", "staged.txt")
    (ws / "README.md").write_text("edited\n")
    (ws / "untracked.txt").write_text("untracked\n")
    status = git(ws, "status", "--porcelain")
    commit(forge.bare, "main", "newer.txt", forge.main)

    run = await run_native(tmp_path)

    (turn,) = run.docker.turns
    assert (turn["cwd"], turn["head"], turn["status"]) == (str(ws), local, status)
    assert (ws / "README.md").read_text() == "edited\n"


def untracked(ws: Path, _: Forge) -> None:
    (ws / "notes.txt").write_text("only copy\n")


def staged(ws: Path, _: Forge) -> None:
    (ws / "notes.txt").write_text("only copy\n")
    git(ws, "add", "notes.txt")
    (ws / "notes.txt").unlink()


def other_branch(ws: Path, forge: Forge) -> None:
    commit(ws, "side", "side.txt")


def broken_task_branch(ws: Path, _: Forge) -> None:
    ref = ws / ".git" / "refs" / "heads" / BRANCH
    ref.parent.mkdir(parents=True)
    ref.write_text("1" * 40 + "\n")  # names an object the workspace does not have


def tree(root: Path) -> dict[str, bytes]:
    """Every file below `root` except the hook path the worker may set in the config."""
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and p != root / ".git" / "config"
    }


@pytest.mark.parametrize("leave", [untracked, staged, other_branch, broken_task_branch])
async def test_an_unborn_checkout_holding_anything_blocks_and_is_not_touched(
    tmp_path: Path, forge: Forge, leave: Any
) -> None:
    ws = unborn_workspace(tmp_path)
    leave(ws, forge)
    before = tree(ws)

    run = await run_native(tmp_path)

    reason, error = run.refusal()
    assert reason == "env_workspace_invalid"
    assert "left untouched" in error
    assert run.docker.turns == []
    assert "run" not in run.docker.verbs()
    assert tree(ws) == before


async def test_an_unsafe_git_config_blocks_before_host_git_acts_on_it(
    tmp_path: Path, forge: Forge
) -> None:
    ws = unborn_workspace(tmp_path)
    git(ws, "config", "filter.x.smudge", "false")

    run = await run_native(tmp_path)

    assert run.refusal()[0] == "env_workspace_invalid"
    assert run.docker.turns == []


async def test_an_empty_repository_blocks_instead_of_starting_without_a_head(
    tmp_path: Path, forge: Forge
) -> None:
    git(forge.bare, "update-ref", "-d", "refs/heads/main")

    run = await run_native(tmp_path)

    reason, error = run.refusal()
    assert reason == "env_repository_unavailable"
    assert "default branch" in error
    assert run.docker.turns == []


async def test_a_failed_fetch_blocks_without_leaking_and_a_retry_recovers(
    tmp_path: Path, forge: Forge
) -> None:
    # The advertisement still answers, but the commit it names cannot be sent.
    loose = forge.bare / "objects"
    hidden = tmp_path / "objects-away"
    loose.rename(hidden)
    loose.mkdir()

    run = await run_native(tmp_path)

    reason, error = run.refusal()
    assert reason == "env_repository_unavailable"
    assert PASSWORD not in error
    assert run.docker.turns == []

    loose.rmdir()
    hidden.rename(loose)
    retry = await run_native(tmp_path)

    assert [t["head"] for t in retry.docker.turns] == [forge.main]


class HungFetch:
    """Makes every fetch from the forge hang in a real grandchild of `git fetch` (git's
    `uploadpack.packObjectsHook`). The hook holds `alive` open while it lives, and
    writes `marker` if it is ever allowed to continue."""

    def __init__(self, tmp_path: Path) -> None:
        self.alive = tmp_path / "alive"
        self.go = tmp_path / "go"
        self.marker = tmp_path / "written-after-interrupt"
        os.mkfifo(self.alive)
        os.mkfifo(self.go)
        hook = tmp_path / "pack-hook"
        hook.write_text(
            "#!/bin/sh\n"
            f'exec 3>"{self.alive}" 4<>"{self.go}"\n'
            "echo ready >&3\n"
            "read _ <&4\n"
            f'echo late > "{self.marker}"\n'
        )
        hook.chmod(0o755)
        with (tmp_path / "home" / ".gitconfig").open("a") as config:
            config.write(f"[uploadpack]\n\tpackObjectsHook = {hook}\n")

    async def started(self) -> None:
        self.stream = await asyncio.to_thread(self.alive.open, "rb")
        assert await asyncio.to_thread(self.stream.readline) == b"ready\n"

    async def assert_gone(self) -> None:
        # A survivor is waiting on `go`: let it continue, so it writes and exits.
        # With nobody left, opening or writing the pipe fails.
        with contextlib.suppress(OSError):
            fd = os.open(self.go, os.O_WRONLY | os.O_NONBLOCK)
            try:
                os.write(fd, b"go\n")
            finally:
                os.close(fd)
        with self.stream:
            assert await asyncio.to_thread(self.stream.read) == b""  # all exited
        assert not self.marker.exists()


@pytest.mark.parametrize("how", ["cancel", "cancel_again", "timeout"])
async def test_interrupted_git_takes_its_transport_down_before_returning(
    tmp_path: Path, forge: Forge, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    hung = HungFetch(tmp_path)
    ws = unborn_workspace(tmp_path)
    expired: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    if how == "timeout":  # the limit runs out exactly when the test says so

        async def wait_for(awaitable: Any, _limit: float) -> Any:
            work = asyncio.ensure_future(awaitable)
            await asyncio.wait({work, expired}, return_when=asyncio.FIRST_COMPLETED)
            work.cancel()
            await asyncio.wait({work})
            raise TimeoutError

        monkeypatch.setattr(asyncio, "wait_for", wait_for)
    fetch = asyncio.ensure_future(
        default_git(["fetch", f"file://{forge.bare}", "main"], str(ws), str(ws.parent))
    )
    await hung.started()
    if how == "cancel_again":  # a second cancel lands while the first is cleaning up
        killpg = os.killpg

        def kill_then_cancel(pgid: int, sig: int) -> None:
            killpg(pgid, sig)
            fetch.cancel()

        monkeypatch.setattr(os, "killpg", kill_then_cancel)

    if how == "timeout":
        expired.set_result(None)
    else:
        fetch.cancel()
    with pytest.raises(GitError if how == "timeout" else asyncio.CancelledError):
        await fetch

    await hung.assert_gone()


@pytest.mark.parametrize("ending", ["claim_rejected", "agent_lost", "stop"])
async def test_a_claim_that_ends_during_the_fetch_stops_git_and_starts_nothing(
    tmp_path: Path, forge: Forge, ending: str
) -> None:
    hung = HungFetch(tmp_path)
    worker, native = native_worker(tmp_path, required_capabilities=["repository:write"])
    running = asyncio.ensure_future(worker.run())
    await hung.started()

    await end_claim(worker, native.fake, ending)
    await running

    await hung.assert_gone()
    assert "run" not in native.docker.verbs()
    assert native.docker.turns == []
    assert not {BLOCK, COMPLETE, "POST /tasks/{id}/fail"} & set(native.fake.seen())
    assert "POST /accounts/release" in native.fake.seen()


class FlakyFetch:
    """Makes the forge's pack transport fail (git's `uploadpack.packObjectsHook`): the
    first `failures` packs are cut off, the rest are the real pack. Each
    run is appended to `runs`."""

    def __init__(self, tmp_path: Path, failures: int) -> None:
        self.runs = tmp_path / "pack-runs"
        hook = tmp_path / "flaky-hook"
        hook.write_text(
            "#!/bin/sh\n"
            f'echo run >> "{self.runs}"\n'
            f'if [ "$(wc -l < "{self.runs}")" -le {failures} ]; then\n'
            '  "$@" | head -c 40\n'  # the real pack, cut off after its header
            "  exit 0\n"
            "fi\n"
            'exec "$@"\n'
        )
        hook.chmod(0o755)
        with (tmp_path / "home" / ".gitconfig").open("a") as config:
            config.write(f"[uploadpack]\n\tpackObjectsHook = {hook}\n")

    @property
    def attempts(self) -> int:
        return len(self.runs.read_text().split()) if self.runs.exists() else 0


@pytest.mark.parametrize(
    ("failures", "attempts", "recovers"),
    [(0, 1, True), (1, 2, True), (2, 3, True), (3, 3, False)],
    ids=["clean", "once", "twice", "every_time"],
)
async def test_a_first_checkout_survives_an_interrupted_transfer_within_its_bounds(
    tmp_path: Path,
    forge: Forge,
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
    attempts: int,
    recovers: bool,
) -> None:
    flaky = FlakyFetch(tmp_path, failures)
    monkeypatch.setattr(checkout, "FETCH_BACKOFF_S", (0.0, 0.0))  # no waiting

    run = await run_native(tmp_path)

    assert flaky.attempts == attempts
    if recovers:
        assert [t["head"] for t in run.docker.turns] == [forge.main]
        assert BLOCK not in run.fake.seen()
        return
    reason, error = run.refusal()
    assert reason == "env_repository_unavailable"
    assert "after 3 attempts" in error
    assert PASSWORD not in error
    assert run.docker.turns == []


class ScriptedGit:
    """A GitRunner that answers `ls-remote` with a default branch, fails `fetch` with
    `stderr` each time and counts the fetches; other commands run for real."""

    def __init__(self, stderr: str) -> None:
        self.stderr = stderr
        self.fetches = 0
        self.failed = asyncio.Event()

    async def __call__(self, args: list[str], cwd: str, ceiling: str) -> str:
        if args[0] == "ls-remote":
            return "ref: refs/heads/main\tHEAD"
        if args[0] != "fetch":
            return await default_git(args, cwd, ceiling)
        self.fetches += 1
        self.failed.set()
        raise GitError("git fetch failed", code=128, stderr=self.stderr)


@pytest.mark.parametrize(
    ("stderr", "fetches"),
    [
        ("error: RPC failed; curl 56 OpenSSL SSL_read: unexpected eof", 3),
        ("fatal: early EOF\nfatal: index-pack failed", 3),
        ("fatal: unable to access 'x': Could not resolve host: git.example", 3),
        ("fatal: Authentication failed for 'https://git.example/'", 1),
        ("remote: Repository not found.", 1),
        ("fatal: could not read Username for 'https://git.example'", 1),
        ("fatal: unable to access 'x': The requested URL returned error: 403", 1),
        ("fatal: couldn't find remote ref refs/heads/x", 1),
        ("fatal: something nobody has classified", 1),
        ("fatal: RPC failed but Permission denied", 1),
    ],
)
async def test_only_a_transient_transfer_failure_is_retried(
    tmp_path: Path, stderr: str, fetches: int
) -> None:
    ws = unborn_workspace(tmp_path)
    scripted = ScriptedGit(stderr)
    ready = WorkspaceReady(str(ws), str(ws), BRANCH, False)

    refused = await checkout.populate_unborn_workspace(
        ready, f"https://user:{PASSWORD}@git.example/r.git", scripted, backoff_s=(0, 0)
    )

    assert scripted.fetches == fetches
    assert refused is not None
    assert refused.reason == "env_repository_unavailable"
    assert PASSWORD not in refused.error
    assert ("after 3 attempts" in refused.error) == (fetches == 3)


async def test_a_cancel_during_the_backoff_is_not_retried(tmp_path: Path) -> None:
    ws = unborn_workspace(tmp_path)
    scripted = ScriptedGit("fatal: early EOF")
    ready = WorkspaceReady(str(ws), str(ws), BRANCH, False)

    populating = asyncio.ensure_future(
        checkout.populate_unborn_workspace(
            ready, REPOSITORY, scripted, backoff_s=(3600, 3600)
        )
    )
    await scripted.failed.wait()  # the first fetch failed; the task waits to retry
    populating.cancel()

    with pytest.raises(asyncio.CancelledError):
        await populating
    assert scripted.fetches == 1


async def test_a_retry_never_overwrites_what_appeared_in_the_workspace(
    tmp_path: Path, forge: Forge
) -> None:
    ws = unborn_workspace(tmp_path)

    async def git_that_drops_a_file(args: list[str], cwd: str, ceiling: str) -> str:
        if args[0] == "fetch" and not (ws / "README.md").exists():
            (ws / "README.md").write_text("only copy\n")  # during the first attempt
            raise GitError("fetch", code=128, stderr="fatal: early EOF")
        return await default_git(args, cwd, ceiling)

    refused = await checkout.populate_unborn_workspace(
        WorkspaceReady(str(ws), str(ws), BRANCH, False),
        f"file://{forge.bare}",
        git_that_drops_a_file,
        backoff_s=(0, 0),
    )

    assert refused is not None
    assert refused.reason == "env_repository_unavailable"
    assert (ws / "README.md").read_text() == "only copy\n"
    assert refs(ws) == f"refs/remotes/origin/main {forge.main}"
