"""A repository task starts its engine inside a populated task checkout.

The real worker loop, `NativeAttemptHooks`, session factory, Claude adapter and host
git run. The Argus API and Docker are fakes, and the forge is a local bare repository
that a temporary HOME maps the HTTPS URL to.
"""

import asyncio
import contextlib
import errno
import json
import os
import select
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.loop import Worker
from argus_worker.sessions.paired import NativeSessionFactory
from argus_worker.workspace import checkout
from argus_worker.workspace import git as git_module
from argus_worker.workspace.checkout import WorkspaceReady, WorkspaceRefused
from argus_worker.workspace.git import GitError, default_git
from argus_worker.workspace.preflight import _push_denied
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

    async def run(
        self, *args: str, stdin: str | None = None, on_stdout: Any = None
    ) -> tuple[int, str, str]:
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


@pytest.mark.parametrize(
    ("repository", "failure", "reason", "text"),
    [
        (
            REPOSITORY,
            GitError("git failed", stderr=f"403 for https://u:{PASSWORD}@git.example"),
            "env_repository_unreachable",
            "repository preflight forge_denied: 403 for https://[redacted]@git.example",
        ),
        (
            REPOSITORY,
            GitError("timed out"),
            "env_repository_unreachable",
            "repository preflight network_failure: timed out",
        ),
        (
            REPOSITORY,
            RuntimeError(f"token={PASSWORD}"),
            "env_repository_unreachable",
            "repository preflight session_failure: token=[redacted]",
        ),
        (
            REPOSITORY,
            None,
            "env_repository_unavailable",
            "repository preflight assignment_missing",
        ),
        (  # a forge's names differ in case only: the lease is for this repository
            REPOSITORY.replace("org/", "Org/"),
            GitError("timed out"),
            "env_repository_unreachable",
            "repository preflight network_failure: timed out",
        ),
    ],
    ids=["denied", "network", "other", "other-repository", "other-case"],
)
async def test_an_unusable_repository_blocks_before_the_workspace_is_touched(
    tmp_path: Path, repository: str, failure: Exception | None, reason: str, text: str
) -> None:
    async def broken_git(args: list[str], cwd: str, ceiling: str) -> str:
        assert failure is not None, "a lease for another repository is never probed"
        raise failure

    worker, native = native_worker(tmp_path, repository)
    assert isinstance(worker.hooks, NativeAttemptHooks)
    worker.hooks._base_git = broken_git
    if failure is None:
        lease = native.fake._next(CREDENTIAL, {})
        assert isinstance(lease, dict)
        native.fake.on(CREDENTIAL, lease | {"repo": "elsewhere"})
    await worker.run()

    got, error = native.refusal()
    assert got == reason
    assert error.startswith(text)
    assert native.docker.turns == []
    assert not (native.root / "task-workspaces").exists()


@pytest.mark.parametrize(
    ("capabilities", "answer", "blocked"),
    [
        (["repository:write"], "The requested URL returned error: 403", True),
        (["repository:write"], "timed out", False),  # proves nothing: the task starts
        ([], "The requested URL returned error: 403", False),  # never probed
    ],
    ids=["denied", "unproven", "read-only"],
)
async def test_a_credential_that_cannot_push_blocks_a_write_task_before_it_starts(
    tmp_path: Path, forge: Forge, capabilities: list[str], answer: str, blocked: bool
) -> None:
    pushes: list[list[str]] = []

    async def no_push(args: list[str], cwd: str, ceiling: str) -> str:
        if args[0] == "push":
            pushes.append(args)
            raise GitError("git push failed", stderr=f"https://u:{PASSWORD}@h {answer}")
        return await default_git(args, cwd, ceiling)

    worker, native = native_worker(tmp_path, required_capabilities=capabilities)
    assert isinstance(worker.hooks, NativeAttemptHooks)
    worker.hooks._base_git = no_push
    await worker.run()

    assert len(pushes) == (1 if capabilities else 0)
    if not blocked:
        assert native.docker.turns
        return
    reason, error = native.refusal()
    assert reason == "env_repository_unavailable"
    assert error.startswith("repository preflight write_denied")
    assert PASSWORD not in error
    assert native.docker.turns == []


async def test_the_push_check_leaves_nothing_on_the_forge(
    tmp_path: Path, forge: Forge
) -> None:
    before = git(forge.bare, "for-each-ref")
    assert await _push_denied(REPOSITORY, default_git) is None
    assert git(forge.bare, "for-each-ref") == before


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

    def __init__(self, tmp_path: Path, *, hook_config: bool = True) -> None:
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
        if hook_config:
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
        (
            "error: RPC failed; curl 18 transfer closed with outstanding read data "
            "remaining\nfetch-pack: unexpected disconnect while reading sideband "
            "packet\nfatal: early EOF\nfatal: fetch-pack: invalid index-pack output",
            3,
        ),
        ("fatal: early EOF\nfatal: unpack-objects failed", 3),  # a real cut-off pack
        ("fatal: early EOF\nfatal: index-pack failed", 3),
        # Pack tools alone, a full disk and a corrupt pack are local, not transport.
        ("fatal: index-pack failed", 1),
        ("error: unpack-objects abnormal exit", 1),
        ("fatal: fetch-pack: invalid index-pack output", 1),
        ("fatal: write error: No space left on device\nfatal: index-pack failed", 1),
        ("fatal: early EOF\nerror: unable to write file x: No space left on device", 1),
        (
            "error: inflate: data stream error (incorrect header check)\nfatal: index-pack failed",
            1,
        ),
        ("fatal: pack has bad object at offset 12: inflate returned -3", 1),
        ("error: object file x is empty\nfatal: loose object is corrupt", 1),
        ("fatal: unable to create temporary file: Disk quota exceeded", 1),
        # Unverified or permanent: a bare "RPC failed" also carries these.
        (
            "error: RPC failed; HTTP 400 curl 22 The requested URL returned error: 400",
            1,
        ),
        (
            "error: RPC failed; HTTP 407 curl 22 The requested URL returned error: 407",
            1,
        ),
        ("error: RPC failed; HTTP 400 curl 22 error: 400\nfatal: early EOF", 1),
        ("error: RPC failed; curl 22 The requested URL returned error: 502", 1),
        ("fatal: RPC failed; the remote end hung up unexpectedly", 1),
        ("fatal: unable to access 'x': Could not resolve host: git.example", 1),
        ("fatal: unable to access 'x': Connection timed out after 30000 ms", 1),
        ("fatal: unable to access 'x': Proxy Authentication Required", 1),
        ("fatal: Authentication failed for 'https://git.example/'", 1),
        ("remote: Repository not found.", 1),
        ("fatal: could not read Username for 'https://git.example'", 1),
        ("fatal: unable to access 'x': The requested URL returned error: 403", 1),
        ("fatal: couldn't find remote ref refs/heads/x", 1),
        ("fatal: something nobody has classified", 1),
        ("fatal: RPC failed; curl 56 but Permission denied", 1),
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
    assert refused.reason == "env_workspace_invalid"
    assert "files in its working tree" in refused.error
    assert (ws / "README.md").read_text() == "only copy\n"
    assert refs(ws) == f"refs/remotes/origin/main {forge.main}"


def commit_on_task_branch(ws: Path) -> str:
    """An empty commit on the task branch via fast-import (argus-git blocks `-c user.*`)."""
    message = "work in progress"
    stream = (
        f"commit refs/heads/{BRANCH}\n"
        "committer Fixture <fixture@example.invalid> 1700000001 +0000\n"
        f"data {len(message)}\n{message}\n"
    )
    try:
        parent = git(ws, "rev-parse", "HEAD")
        stream = (
            f"commit refs/heads/{BRANCH}\n"
            "committer Fixture <fixture@example.invalid> 1700000001 +0000\n"
            f"from {parent}\n"
            f"data {len(message)}\n{message}\n"
        )
    except subprocess.CalledProcessError:
        pass
    git(ws, "fast-import", "--quiet", stdin=stream)
    return git(ws, "rev-parse", "HEAD")


def racing(
    before: Callable[[list[str]], bool], act: Callable[[], None]
) -> Callable[[list[str], str, str], Awaitable[str]]:
    """A GitRunner that runs `act` once, just before the first git command `before`
    accepts: the barrier at which another actor changes the workspace."""
    done = False

    async def run(args: list[str], cwd: str, ceiling: str) -> str:
        nonlocal done
        if not done and before(args):
            done = True
            act()
        return await default_git(args, cwd, ceiling)

    return run


async def populate_during(
    ws: Path, forge: Forge, before: Callable[[list[str]], bool], act: Callable[[], None]
) -> WorkspaceRefused | None:
    return await checkout.populate_unborn_workspace(
        WorkspaceReady(str(ws), str(ws), BRANCH, False),
        f"file://{forge.bare}",
        racing(before, act),
        backoff_s=(0, 0),
    )


def on(*prefix: str) -> Callable[[list[str]], bool]:
    return lambda args: args[: len(prefix)] == list(prefix)


def checked_out_other_branch(ws: Path, forge: Forge) -> None:
    """Another actor moves HEAD to a born branch `other` with a clean README.md."""
    git(ws, "fetch", "-q", f"file://{forge.bare}", "refs/heads/main")
    git(ws, "checkout", "-q", "-b", "other", "FETCH_HEAD")


async def test_a_task_commit_that_appears_during_the_fetch_is_kept(
    tmp_path: Path, forge: Forge
) -> None:
    ws = unborn_workspace(tmp_path)
    mine: list[str] = []

    refused = await populate_during(
        ws, forge, on("fetch"), lambda: mine.append(commit_on_task_branch(ws))
    )

    assert refused is None  # a workspace with a commit is left as it is
    assert git(ws, "rev-parse", f"refs/heads/{BRANCH}") == mine[0] != forge.main


async def test_another_local_ref_that_appears_during_the_fetch_blocks_the_checkout(
    tmp_path: Path, forge: Forge
) -> None:
    ws = unborn_workspace(tmp_path)

    def other_ref() -> None:
        git(ws, "fetch", "-q", f"file://{forge.bare}", "refs/heads/main")
        git(ws, "update-ref", "refs/heads/other", "FETCH_HEAD")

    refused = await populate_during(ws, forge, on("fetch"), other_ref)

    assert refused is not None
    assert refused.reason == "env_workspace_invalid"
    assert "local refs" in refused.error
    assert git(ws, "rev-parse", "refs/heads/other") == forge.main
    assert f"refs/heads/{BRANCH}" not in refs(ws)


HAS_PROC = Path("/proc/self/stat").exists()


def is_dead(pid: int) -> bool:
    """Absent, or a zombie (dead but unreaped: an orphan whose adopter never waits,
    such as a bare PID 1 in some CI containers, stays one for good). Reads /proc
    only and never signals; without /proc it cannot tell, so it says False.
    Limit: this identifies a PID, not a process. If the helper's PID was reused,
    a live stranger reads as alive (a false failure) but a stranger that is itself
    a zombie or gone reads as dead (a false pass); neither is excluded here."""
    if not HAS_PROC:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    return stat.rpartition(")")[2].split()[0] in ("Z", "X")


def wait_dead(pid: int, timeout_s: float = 5.0) -> bool:
    """True once `pid` is dead, False otherwise: fail closed. An exit can be in
    flight, and the only event to wait on for a process that is not our child is
    a pidfd, which turns readable at termination. Only ESRCH from `pidfd_open`
    means dead. If a pidfd is unavailable or denied (ENOSYS, EPERM) a process
    still exiting is reported alive: a false failure, accepted over a false pass.
    Resource errors (EMFILE, ENOMEM, ...) are raised, not read as either answer.
    Same PID-identity limit as `is_dead`. Observes only; nothing is signalled."""
    if is_dead(pid):
        return True
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    except AttributeError:
        return False
    except OSError as err:
        if err.errno in (errno.ENOSYS, errno.EPERM, errno.EINVAL):
            return False
        raise
    try:
        waiter = select.poll()
        waiter.register(fd, select.POLLIN)
        return bool(waiter.poll(timeout_s * 1000))
    finally:
        os.close(fd)


@pytest.mark.skipif(
    not (HAS_PROC and hasattr(os, "waitid")),
    reason="needs /proc and waitid to see a zombie without reaping it",
)
def test_is_dead_rejects_a_live_process_and_accepts_a_zombie() -> None:
    child = subprocess.Popen(["sleep", "300"])  # ours: cleaned through its own handle
    try:
        assert not is_dead(child.pid)  # negative control: a live process
        child.kill()
        # Wait for the exit without reaping: the child is now a zombie, for certain.
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        assert is_dead(child.pid)
        assert wait_dead(child.pid)
        os.kill(child.pid, 0)  # the old probe still sees it: why it was replaced
        child.wait()
        assert is_dead(child.pid)  # reaped: absent
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize("error", [errno.ENOSYS, errno.EPERM])
@pytest.mark.skipif(not HAS_PROC, reason="needs /proc to observe the child")
def test_a_live_process_is_never_dead_when_a_pidfd_is_unavailable(
    error: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(pid: int) -> int:
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(os, "pidfd_open", refuse, raising=False)
    child = subprocess.Popen(["sleep", "300"])  # ours: cleaned through its handle
    try:
        assert not wait_dead(child.pid)  # fail closed
        child.kill()
        child.wait()
        assert wait_dead(child.pid)  # reaped: absent in /proc, needs no pidfd
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(not HAS_PROC, reason="needs /proc to observe the child")
def test_a_resource_error_is_raised_not_read_as_an_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exhausted(pid: int) -> int:
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    monkeypatch.setattr(os, "pidfd_open", exhausted, raising=False)
    child = subprocess.Popen(["sleep", "300"])
    try:
        with pytest.raises(OSError, match="Too many open files"):
            wait_dead(child.pid)
    finally:
        child.kill()
        child.wait()


async def test_a_hung_fetch_is_killed_with_its_helpers_and_retried_once(
    tmp_path: Path, forge: Forge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real timeout: the forge's pack hook hangs on a descendant of its own."""
    runs, pids = tmp_path / "pack-runs", tmp_path / "pack-pids"
    hook = tmp_path / "hang-hook"
    hook.write_text(
        f'#!/bin/sh\necho run >> "{runs}"\nsleep 300 & echo $! >> "{pids}"\nwait\n'
    )
    hook.chmod(0o755)
    with (tmp_path / "home" / ".gitconfig").open("a") as config:
        config.write(f"[uploadpack]\n\tpackObjectsHook = {hook}\n")
    monkeypatch.setattr(git_module, "TRANSFER_TIMEOUT_S", 2.0)
    ws = unborn_workspace(tmp_path)

    refused = await checkout.populate_unborn_workspace(
        WorkspaceReady(str(ws), str(ws), BRANCH, False),
        f"file://{forge.bare}",
        backoff_s=(0, 0),
    )

    assert refused is not None
    assert refused.reason == "env_repository_unavailable"
    assert "after 2 attempts" in refused.error  # a hang is retried once, not twice
    assert len(runs.read_text().split()) == 2
    helpers = [int(pid) for pid in pids.read_text().split()]
    assert len(helpers) == 2
    assert refs(ws) == ""
    assert [pid for pid in helpers if not wait_dead(pid)] == []  # killed with the group


async def test_a_task_branch_created_just_before_the_checkout_is_never_reset(
    tmp_path: Path, forge: Forge
) -> None:
    ws = unborn_workspace(tmp_path)
    mine: list[str] = []

    # Past the second look: only git's create-if-absent can protect the ref now.
    refused = await populate_during(
        ws, forge, on("checkout"), lambda: mine.append(commit_on_task_branch(ws))
    )

    assert refused is not None
    assert refused.reason == "env_workspace_invalid"  # not a forge problem
    assert git(ws, "rev-parse", f"refs/heads/{BRANCH}") == mine[0] != forge.main


async def test_a_file_that_appears_just_before_the_checkout_is_a_workspace_problem(
    tmp_path: Path, forge: Forge
) -> None:
    ws = unborn_workspace(tmp_path)

    refused = await populate_during(
        ws, forge, on("checkout"), lambda: (ws / "README.md").write_text("only copy\n")
    )

    assert refused is not None
    assert refused.reason == "env_workspace_invalid"
    assert "files in its working tree" in refused.error
    assert (ws / "README.md").read_text() == "only copy\n"
    assert f"refs/heads/{BRANCH}" not in refs(ws)  # still unborn: a retry can recover


async def test_an_ignored_file_that_appears_just_before_the_checkout_is_not_overwritten(
    tmp_path: Path, forge: Forge
) -> None:
    """git's default replaces an ignored file silently; `--no-overwrite-ignore` makes
    it refuse like any other file."""
    ws = unborn_workspace(tmp_path)
    (ws / ".git" / "info").mkdir(exist_ok=True)
    (ws / ".git" / "info" / "exclude").write_text("README.md\n")

    refused = await populate_during(
        ws, forge, on("checkout"), lambda: (ws / "README.md").write_text("mine\n")
    )

    assert refused is not None
    assert refused.reason == "env_workspace_invalid"
    assert "files in its working tree" in refused.error
    assert (ws / "README.md").read_text() == "mine\n"
    assert f"refs/heads/{BRANCH}" not in refs(ws)  # still unborn: a retry can recover


async def test_staged_work_that_appears_just_before_the_checkout_is_carried_not_lost(
    tmp_path: Path, forge: Forge
) -> None:
    """Not a block: the last look and git's own checkout are two steps, and `checkout
    -b` carries an unrelated staged file along. What is guaranteed is that it is
    neither committed, reset nor deleted."""
    ws = unborn_workspace(tmp_path)

    def stage_wip() -> None:
        (ws / "wip.txt").write_text("unsaved\n")
        (ws / "notes.txt").write_text("untracked\n")
        git(ws, "add", "wip.txt")

    refused = await populate_during(ws, forge, on("checkout"), stage_wip)

    assert refused is None
    assert git(ws, "rev-parse", "HEAD") == forge.main
    assert "wip.txt" not in git(ws, "ls-tree", "-r", "--name-only", "HEAD")
    assert git(ws, "status", "--porcelain").splitlines() == [
        "A  wip.txt",
        "?? notes.txt",
    ]
    assert (ws / "wip.txt").read_text() == "unsaved\n"
    assert (ws / "notes.txt").read_text() == "untracked\n"


async def test_an_index_lock_alone_blocks_and_is_left_for_its_owner(
    tmp_path: Path, forge: Forge
) -> None:
    ws = unborn_workspace(tmp_path)
    (ws / ".git" / "index.lock").write_text("theirs")

    refused = await populate_during(ws, forge, lambda _: False, lambda: None)

    assert refused is not None
    assert refused.reason == "env_workspace_invalid"
    assert "index.lock" in refused.error
    assert (ws / ".git" / "index.lock").read_text() == "theirs"
    assert refs(ws) == ""  # nothing fetched: the look came before the network


def _git_worktree_supports_orphan() -> bool:
    """Real git on PATH may be the argus-git wrapper, which rejects some subcommands."""
    git_bin = Path("/usr/bin/git")
    exe = str(git_bin) if git_bin.is_file() else "git"
    out = subprocess.run(
        [exe, "worktree", "add", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    return "--orphan" in out.stdout + out.stderr


@pytest.mark.skipif(
    not _git_worktree_supports_orphan(),
    reason="git worktree add --orphan requires Git 2.45+ (ubuntu-latest CI has it)",
)
async def test_a_linked_worktree_is_blocked_and_its_own_index_lock_is_found(
    tmp_path: Path, forge: Forge
) -> None:
    main = tmp_path / "main"
    git(tmp_path, "init", "-q", "-b", "trunk", str(main))
    ws = tmp_path / "ws" / "inst-1" / "task-workspaces" / TASK_ID
    ws.parent.mkdir(parents=True, mode=0o700)
    git(main, "worktree", "add", "-q", "--orphan", "-b", BRANCH, str(ws))
    git(ws, "remote", "add", "origin", REPOSITORY)
    assert (ws / ".git").is_file()  # a gitfile: the real git dir is elsewhere
    git_dir = git(ws, "rev-parse", "--absolute-git-dir")
    lock = Path(git_dir) / "index.lock"
    lock.write_text("theirs")

    # The helper looks where git keeps this worktree's index, not at `<ws>/.git`.
    held = checkout._held_by_unborn(str(ws), "", "", git_dir)
    assert held is not None and "index.lock" in held
    assert checkout._held_by_unborn(str(ws), "", "", str(ws / ".git")) is None
    # A gitfile workspace never gets that far: the config gate refuses it first.
    refused = await populate_during(ws, forge, lambda _: False, lambda: None)
    assert refused is not None
    assert refused.reason == "env_workspace_invalid"
    assert lock.read_text() == "theirs"


async def test_a_cancel_that_lands_after_the_checkout_finished_leaves_a_whole_checkout(
    tmp_path: Path, forge: Forge
) -> None:
    """The latest a cancel can land short of killing git inside its last step: the
    process has exited, the await has not returned. What is left is a complete
    checkout, never a branch without its files."""
    ws = unborn_workspace(tmp_path)

    async def cancelled_as_checkout_returns(
        args: list[str], cwd: str, ceiling: str
    ) -> str:
        out = await default_git(args, cwd, ceiling)
        if args[0] == "checkout":
            raise asyncio.CancelledError
        return out

    with pytest.raises(asyncio.CancelledError):
        await checkout.populate_unborn_workspace(
            WorkspaceReady(str(ws), str(ws), BRANCH, False),
            f"file://{forge.bare}",
            cancelled_as_checkout_returns,
            backoff_s=(0, 0),
        )

    assert git(ws, "rev-parse", f"refs/heads/{BRANCH}") == forge.main
    assert (ws / "README.md").exists()
    assert git(ws, "status", "--porcelain") == ""
    again = await checkout.populate_unborn_workspace(
        WorkspaceReady(str(ws), str(ws), BRANCH, False), f"file://{forge.bare}"
    )
    assert again is None  # an ordinary workspace with a commit, left as it is


@pytest.mark.parametrize("detached", [False, True], ids=["other_branch", "detached"])
@pytest.mark.parametrize("when", ["fetch", "first_look"])
async def test_a_head_that_leaves_the_task_branch_never_reaches_a_model(
    tmp_path: Path, forge: Forge, detached: bool, when: str
) -> None:
    """Through the real worker: the barrier moves HEAD off the task branch either
    before the first look at it or while the fetch runs."""
    ws = tmp_path / "ws" / "inst-1" / "task-workspaces" / TASK_ID
    unborn_workspace(tmp_path)
    worker, native = native_worker(tmp_path)

    def move() -> None:
        checked_out_other_branch(ws, forge)
        if detached:
            git(ws, "checkout", "-q", "--detach")

    before = (
        on("fetch")
        if when == "fetch"
        else lambda a: a[-1] == "HEAD^{commit}"  # populate's first look
    )
    worker.hooks._base_git = worker.hooks.workspace.git = racing(before, move)

    await worker.run()

    assert native.docker.turns == []
    assert "run" not in native.docker.verbs()
    assert native.refusal()[0] == "env_workspace_branch_mismatch"
    assert git(ws, "rev-parse", "HEAD") == forge.main
    assert git(ws, "status", "--porcelain") == ""
    assert f"refs/heads/{BRANCH}" not in refs(ws)


class HungCheckout(HungFetch):
    """Makes the checkout hang while it writes a file, in the real helper process git
    starts for it (a `smudge` filter), which holds `alive` open while it lives."""

    def __init__(self, tmp_path: Path, forge: Forge) -> None:
        super().__init__(tmp_path, hook_config=False)
        script = tmp_path / "smudge"
        script.write_text(
            "#!/bin/sh\n"
            f'exec 3>"{self.alive}" 4<>"{self.go}"\n'
            "echo ready >&3\n"
            "read _ <&4\n"
            f'echo late > "{self.marker}"\n'
        )
        script.chmod(0o755)
        with (tmp_path / "home" / ".gitconfig").open("a") as config:
            config.write(f'[filter "hang"]\n\tsmudge = {script}\n')
        attributes, body = "*.dat filter=hang\n", "z\n"
        stream = (
            "commit refs/heads/main\n"
            "committer Fixture <fixture@example.invalid> 1700000001 +0000\n"
            "data 4\nhang\n"
            f"from {forge.main}\n"
            f"M 100644 inline .gitattributes\ndata {len(attributes)}\n{attributes}\n"
            f"M 100644 inline z.dat\ndata {len(body)}\n{body}\n"
        )
        git(forge.bare, "fast-import", "--quiet", stdin=stream)


@pytest.mark.parametrize("ending", ["cancel", "timeout"])
async def test_a_checkout_stopped_while_it_writes_leaves_the_workspace_unborn_and_blocked(
    tmp_path: Path, forge: Forge, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    hung = HungCheckout(tmp_path, forge)
    ws = unborn_workspace(tmp_path)
    if ending == "timeout":
        monkeypatch.setattr(git_module, "TRANSFER_TIMEOUT_S", 3.0)
    populating = asyncio.ensure_future(
        checkout.populate_unborn_workspace(
            WorkspaceReady(str(ws), str(ws), BRANCH, False), f"file://{forge.bare}"
        )
    )
    await hung.started()
    if ending == "cancel":
        populating.cancel()
        with pytest.raises(asyncio.CancelledError):
            await populating
    else:
        refused = await populating
        assert refused is not None
        assert refused.reason == "env_workspace_invalid"  # git wrote files first

    await hung.assert_gone()  # the filter and everything under git is reaped
    assert git(ws, "symbolic-ref", "HEAD") == f"refs/heads/{BRANCH}"
    assert f"refs/heads/{BRANCH}" not in refs(ws)  # HEAD never became a commit
    written = sorted(p.name for p in ws.iterdir() if p.name != ".git")
    # The next attempt sees what git wrote and refuses it, deleting nothing.
    retry = await checkout.populate_unborn_workspace(
        WorkspaceReady(str(ws), str(ws), BRANCH, False), f"file://{forge.bare}"
    )
    assert retry is not None
    assert retry.reason == "env_workspace_invalid"
    assert sorted(p.name for p in ws.iterdir() if p.name != ".git") == written


@pytest.mark.parametrize("ending", ["claim_rejected", "agent_lost", "stop"])
async def test_a_claim_that_ends_during_the_checkout_stops_git_and_starts_nothing(
    tmp_path: Path, forge: Forge, ending: str
) -> None:
    hung = HungCheckout(tmp_path, forge)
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


async def test_a_write_task_without_a_repository_starts_no_session(
    tmp_path: Path,
) -> None:
    native = await run_native(
        tmp_path, None, required_capabilities=["repository:write"]
    )
    reason, error = native.refusal()
    assert reason == "env_repository_unconfigured"
    assert "demo" in error
    assert native.docker.turns == [] and "run" not in native.docker.verbs()
