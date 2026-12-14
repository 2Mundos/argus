"""Port of `integrations/nanoclaw/argus-workspace.test.ts`."""

import asyncio
import hashlib
import os
import re
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from argus_core.tasks import PriorWorkspace
from argus_worker.workspace.checkout import (
    TASK_WORKSPACES_DIR,
    WORKER_GIT_HOOKS_PATH,
    BranchProbe,
    ExpectedCheckpoint,
    FenceRefusal,
    PreservationProof,
    ReviewedHead,
    WorkspaceCleanResult,
    WorkspaceReady,
    WorkspaceRefused,
    branch_wip_claim,
    check_workspace_clean,
    fence_prior_workspaces,
    max_workspaces_from_env,
    prepare_task_workspace,
    prior_reconciled_by_preservation_proof,
    prior_saved_reconciled_by_restore_proof,
    probe_task_branch,
    review_head_published,
    task_branch,
    task_workspace_container_path,
    task_workspace_path,
)
from argus_worker.workspace.git import default_git

REPO = "https://git.example.test/org/repo.git"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> None:
    """Isolate git from the developer's config and hooks: the module strips GIT_* and
    reads $HOME/.gitconfig, so point HOME at an empty directory; fixture commands
    below also pin GIT_CONFIG_GLOBAL/SYSTEM to /dev/null and a test identity."""
    home = tmp_path_factory.mktemp("argus-ws-home-")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))


def _identity_config() -> str:
    """Identity through a config file: the worker git hooks reject GIT_AUTHOR_* vars.

    Auto-maintenance and auto-gc stay off: a commit can spawn a detached git
    that transiently holds `.git/objects/maintenance.lock`, which races the
    snapshots that assert a workspace is left untouched.
    """
    path = os.path.join(
        tempfile.gettempdir(), f"argus-test-gitconfig-{os.getuid()}-{os.getpid()}"
    )
    content = (
        "[user]\n\tname = Argus Test\n\temail = test@example.invalid\n"
        "[maintenance]\n\tauto = false\n[gc]\n\tauto = 0\n"
    )
    if not os.path.exists(path) or Path(path).read_text() != content:
        Path(path).write_text(content)
    return path


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=_identity_config(),
        GIT_CONFIG_SYSTEM="/dev/null",
        GIT_TERMINAL_PROMPT="0",
    )
    return env


def git(cwd: str | Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=git_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def workspace_git_config(ws: str, key: str) -> str:
    """Read a key from the workspace `.git/config` (host git pins hooksPath)."""
    return git(ws, "config", "--file", os.path.join(".git", "config"), "--get", key)


def snapshot(directory: str | Path) -> dict[str, str]:
    """Every entry under `directory` (not following symlinks): content hashes, link
    targets, modes."""
    root = Path(directory)
    out: dict[str, str] = {}

    def walk(p: Path) -> None:
        st = p.lstat()
        rel = os.path.relpath(p, root)
        if stat.S_ISLNK(st.st_mode):
            out[rel] = f"link:{os.readlink(p)}"
        elif stat.S_ISDIR(st.st_mode):
            out[rel] = f"dir:{st.st_mode & 0o7777:o}"
            for name in sorted(os.listdir(p)):
                walk(p / name)
        else:
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
            out[rel] = f"file:{st.st_mode & 0o7777:o}:{sha}"

    walk(root)
    return out


def new_id() -> str:
    return str(uuid.uuid4())


async def prepare(
    group_dir: str | Path | None, task_id: str, repository_url: str = REPO
) -> WorkspaceReady | WorkspaceRefused:
    return await prepare_task_workspace(
        group_dir=None if group_dir is None else str(group_dir),
        task_id=task_id,
        repository_url=repository_url,
    )


async def prepare_ok(
    group_dir: str | Path, task_id: str, repository_url: str = REPO
) -> WorkspaceReady:
    r = await prepare(group_dir, task_id, repository_url)
    assert isinstance(r, WorkspaceReady), r
    return r


def write(path: str | Path, *parts: str, content: str) -> None:
    Path(path, *parts).write_text(content)


def commit(cwd: str, file: str) -> str:
    write(cwd, file, content=f"{file}\n")
    git(cwd, "add", file)
    git(cwd, "commit", "-q", "-m", file)
    return git(cwd, "rev-parse", "HEAD")


class TestTaskWorkspacePaths:
    def test_keys_path_and_branch_by_canonical_task_id(self) -> None:
        tid = "0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
        assert task_workspace_path("/g", tid) == f"/g/{TASK_WORKSPACES_DIR}/{tid}"
        assert (
            task_workspace_container_path(tid)
            == f"/workspace/agent/task-workspaces/{tid}"
        )
        assert task_branch(tid) == "argus/task-0f1e2d3c"
        for bad in ["../escape", "t1", tid.upper(), f"{tid}/..", ""]:
            with pytest.raises(ValueError, match="canonical lowercase UUID"):
                task_workspace_path("/g", bad)

    def test_workspace_cap_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ARGUS_TASK_WORKSPACE_MAX", "")
        assert max_workspaces_from_env() == 200
        monkeypatch.setenv("ARGUS_TASK_WORKSPACE_MAX", "7")
        assert max_workspaces_from_env() == 7
        monkeypatch.setenv("ARGUS_TASK_WORKSPACE_MAX", "-1")
        assert max_workspaces_from_env() == 200


class TestPrepareTaskWorkspace:
    async def test_creates_unborn_repository_on_task_branch(
        self, tmp_path: Path
    ) -> None:
        group = tmp_path
        tid = new_id()
        r = await prepare(group, tid)
        assert r == WorkspaceReady(
            path=os.path.join(group, TASK_WORKSPACES_DIR, tid),
            container_path=f"/workspace/agent/task-workspaces/{tid}",
            branch=f"argus/task-{tid[:8]}",
            created=True,
        )
        assert isinstance(r, WorkspaceReady)
        assert os.stat(r.path).st_mode & 0o777 == 0o700
        assert git(r.path, "symbolic-ref", "HEAD") == f"refs/heads/argus/task-{tid[:8]}"
        with pytest.raises(subprocess.CalledProcessError):
            git(r.path, "rev-parse", "--verify", "-q", "HEAD")  # unborn
        assert git(r.path, "config", "--get", "remote.origin.url") == REPO
        assert workspace_git_config(r.path, "core.hooksPath") == WORKER_GIT_HOOKS_PATH
        assert os.listdir(group / TASK_WORKSPACES_DIR) == [tid]

    async def test_sets_hooks_path_on_existing_workspace_when_missing(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        git(r.path, "config", "--unset", "core.hooksPath")
        with pytest.raises(subprocess.CalledProcessError):
            workspace_git_config(r.path, "core.hooksPath")
        again = await prepare(tmp_path, tid)
        assert isinstance(again, WorkspaceReady)
        assert again.created is False
        assert workspace_git_config(r.path, "core.hooksPath") == WORKER_GIT_HOOKS_PATH

    async def test_later_attempt_gets_same_workspace_and_work_intact(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        first = await prepare_ok(tmp_path, tid)
        untouched = snapshot(first.path)
        second = await prepare(tmp_path, tid)
        assert second == replace(first, created=False)
        assert snapshot(first.path) == untouched

        # Work in progress: a commit on the task branch, a staged and an untracked file.
        write(first.path, "done.txt", content="committed\n")
        git(first.path, "add", "done.txt")
        git(first.path, "commit", "-q", "-m", "wip")
        write(first.path, "staged.txt", content="staged\n")
        git(first.path, "add", "staged.txt")
        write(first.path, "notes.txt", content="untracked\n")
        head = git(first.path, "rev-parse", "HEAD")
        wip = snapshot(first.path)
        again = await prepare(tmp_path, tid)
        assert isinstance(again, WorkspaceReady)
        assert again.created is False
        assert snapshot(first.path) == wip
        assert git(first.path, "rev-parse", "HEAD") == head

    async def test_worker_can_fetch_pinned_origin_from_real_remote(
        self, tmp_path: Path
    ) -> None:
        base = tmp_path / "remote"
        seed = base / "seed"
        bare = base / "remote.git"
        seed.mkdir(parents=True)
        git(seed, "init", "-q", "-b", "main")
        write(seed, "README.md", content="seed\n")
        git(seed, "add", "README.md")
        git(seed, "commit", "-q", "-m", "seed")
        git(base, "clone", "-q", "--bare", str(seed), str(bare))
        group = tmp_path / "group"
        group.mkdir()
        r = await prepare_ok(group, new_id(), f"file://{bare}")
        git(r.path, "fetch", "-q", "origin")
        assert git(r.path, "rev-parse", "origin/main") == git(seed, "rev-parse", "HEAD")
        assert git(r.path, "symbolic-ref", "HEAD") == f"refs/heads/{r.branch}"

    async def test_refuses_credential_url_and_never_writes_it(
        self, tmp_path: Path
    ) -> None:
        secret = "tok3n-not-a-real-secret"
        r = await prepare(
            tmp_path,
            new_id(),
            f"https://worker:{secret}@git.example.test/org/repo.git",
        )
        assert isinstance(r, WorkspaceRefused)
        assert r.reason == "env_workspace_remote_mismatch"
        assert secret not in repr(r)
        assert os.listdir(tmp_path) == []

    async def test_does_not_echo_credentials_existing_origin_carries(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        secret = "tok3n-not-a-real-secret"
        git(
            r.path,
            "remote",
            "set-url",
            "origin",
            f"https://worker:{secret}@git.example.test/org/repo.git",
        )
        before = snapshot(tmp_path)
        again = await prepare(tmp_path, tid)
        assert again == WorkspaceRefused(
            "env_workspace_remote_mismatch", "origin carries credentials"
        )
        assert snapshot(tmp_path) == before

    async def test_keeps_concurrent_prepares_of_different_tasks_apart(
        self, tmp_path: Path
    ) -> None:
        ids = [new_id() for _ in range(8)]
        results = await asyncio.gather(*(prepare(tmp_path, i) for i in ids))
        assert all(isinstance(r, WorkspaceReady) and r.created for r in results)
        assert sorted(os.listdir(tmp_path / TASK_WORKSPACES_DIR)) == sorted(ids)
        for i in ids:
            ws = task_workspace_path(str(tmp_path), i)
            assert git(ws, "symbolic-ref", "HEAD") == f"refs/heads/{task_branch(i)}"
            assert git(ws, "config", "--get-all", "remote.origin.url") == REPO
            assert os.listdir(ws) == [".git"]

    async def test_creates_one_workspace_when_same_task_prepared_concurrently(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        results = await asyncio.gather(*(prepare(tmp_path, tid) for _ in range(6)))
        readies = [r for r in results if isinstance(r, WorkspaceReady)]
        assert len(readies) == len(results)
        assert len([r for r in readies if r.created]) == 1
        assert len({r.path for r in readies}) == 1
        # no temp dirs
        assert os.listdir(tmp_path / TASK_WORKSPACES_DIR) == [tid]


class TestGitHubOriginInAnotherCase:
    LOWER = "https://github.com/2mundos/argus.git"
    CANONICAL = "https://github.com/2Mundos/argus.git"

    async def workspace_with(
        self, group: Path, created: str, origin: str | None = None
    ) -> tuple[str, str]:
        """A workspace created for `created`, its origin then set to `origin`."""
        tid = new_id()
        r = await prepare_ok(group, tid, created)
        if origin is not None:
            git(r.path, "remote", "set-url", "origin", origin)
        return tid, r.path

    @pytest.mark.parametrize(
        ("origin", "expected"),
        [
            pytest.param(LOWER, CANONICAL, id="lowercase origin, canonical task URL"),
            pytest.param(CANONICAL, LOWER, id="canonical origin, lowercase task URL"),
            pytest.param(
                "https://github.com/2Mundos/argus", LOWER, id="origin without .git"
            ),
            pytest.param(
                LOWER, "https://github.com/2Mundos/Argus", id="task URL without .git"
            ),
        ],
    )
    async def test_accepts_and_never_rewrites_origin(
        self, tmp_path: Path, origin: str, expected: str
    ) -> None:
        tid, ws = await self.workspace_with(tmp_path, self.LOWER, origin)
        before = snapshot(tmp_path)
        r = await prepare(tmp_path, tid, expected)
        assert isinstance(r, WorkspaceReady)
        assert r.created is False
        assert git(ws, "config", "--get-all", "remote.origin.url") == origin
        assert snapshot(tmp_path) == before

    async def test_leaves_work_in_progress_identical(self, tmp_path: Path) -> None:
        tid, ws = await self.workspace_with(tmp_path, self.LOWER)
        write(ws, "tracked.txt", content="committed\n")
        git(ws, "add", "tracked.txt")
        git(ws, "commit", "-q", "-m", "wip")
        write(ws, "tracked.txt", content="dirty\n")
        write(ws, "staged.txt", content="staged\n")
        git(ws, "add", "staged.txt")
        write(ws, "untracked.txt", content="untracked\n")

        def state() -> dict[str, Any]:
            match = re.search(r"url = (.*)", Path(ws, ".git", "config").read_text())
            return {
                "head": git(ws, "rev-parse", "HEAD"),
                "branch": git(ws, "symbolic-ref", "HEAD"),
                "origin": match.group(1) if match else None,
                "status": git(ws, "status", "--porcelain"),
                "files": {
                    f: Path(ws, f).read_text()
                    for f in ["tracked.txt", "staged.txt", "untracked.txt"]
                },
                "tree": snapshot(ws),
            }

        before = state()
        assert before["origin"] == self.LOWER
        assert sorted(before["status"].split("\n")) == [
            " M tracked.txt",
            "?? untracked.txt",
            "A  staged.txt",
        ]
        r = await prepare(tmp_path, tid, self.CANONICAL)
        assert isinstance(r, WorkspaceReady)
        assert r.created is False
        assert state() == before

    @pytest.mark.parametrize(
        "origin",
        [
            pytest.param("http://github.com/2Mundos/argus.git", id="another scheme"),
            pytest.param(
                "https://github.com:8443/2Mundos/argus.git", id="another port"
            ),
            pytest.param(
                "https://github.com:443/2Mundos/argus.git",
                id="an explicit default port",
            ),
            pytest.param("https://gitlab.com/2Mundos/argus.git", id="another host"),
            pytest.param(
                "https://GitHub.com/2Mundos/argus.git", id="the host in another case"
            ),
            pytest.param(
                "https://github.com/2Mundos-fork/argus.git", id="another owner"
            ),
            pytest.param(
                "https://github.com/2Mundos/argus-fork.git", id="another repository"
            ),
            pytest.param("https://github.com/2Mundos/argus.git?ref=x", id="a query"),
            pytest.param("https://github.com/2Mundos/argus.git?", id="an empty query"),
            pytest.param("https://github.com/2Mundos/argus.git#x", id="a fragment"),
            pytest.param("https://github.com/2Mundos/argus/", id="a trailing slash"),
            pytest.param(
                "https://github.com/2Mundos/argus/extra.git",
                id="an extra path segment",
            ),
            pytest.param(
                "https://github.com/x/../2Mundos/argus.git", id="a dot segment"
            ),
            pytest.param(
                "https://github.com/2Mundos/argus.git.git", id="a doubled .git"
            ),
            pytest.param("git@github.com:2Mundos/argus.git", id="scp-like syntax"),
            pytest.param("argus", id="no URL at all"),
        ],
    )
    async def test_refuses_naming_both_urls(self, tmp_path: Path, origin: str) -> None:
        tid, _ = await self.workspace_with(tmp_path, self.LOWER, origin)
        before = snapshot(tmp_path)
        r = await prepare(tmp_path, tid, self.CANONICAL)
        assert r == WorkspaceRefused(
            "env_workspace_remote_mismatch",
            f"origin is {origin}, expected {self.CANONICAL} "
            "(GitHub owner and repository may differ only in letter case)",
        )
        assert snapshot(tmp_path) == before

    async def test_refuses_userinfo_without_echoing_it(self, tmp_path: Path) -> None:
        secret = "tok3n-not-a-real-secret"
        tid, _ = await self.workspace_with(
            tmp_path, self.LOWER, f"https://x:{secret}@github.com/2Mundos/argus.git"
        )
        r = await prepare(tmp_path, tid, self.CANONICAL)
        assert r == WorkspaceRefused(
            "env_workspace_remote_mismatch", "origin carries credentials"
        )

    async def test_refuses_two_origin_urls_even_when_both_name_the_repository(
        self, tmp_path: Path
    ) -> None:
        tid, ws = await self.workspace_with(tmp_path, self.LOWER)
        git(ws, "config", "--add", "remote.origin.url", self.CANONICAL)
        r = await prepare(tmp_path, tid, self.CANONICAL)
        assert isinstance(r, WorkspaceRefused)
        assert r.reason == "env_workspace_remote_mismatch"

    @pytest.mark.parametrize(
        "origin",
        ["https://git.example.test/Org/repo.git", "https://git.example.test/org/repo"],
    )
    async def test_keeps_other_forges_byte_for_byte(
        self, tmp_path: Path, origin: str
    ) -> None:
        tid, _ = await self.workspace_with(tmp_path, REPO, origin)
        r = await prepare(tmp_path, tid, REPO)
        assert r == WorkspaceRefused(
            "env_workspace_remote_mismatch", f"origin is {origin}, expected {REPO}"
        )


class TestFailsClosedAndTouchesNothing:
    async def fails_with(
        self,
        group: Path | None,
        tid: str,
        reason: str,
        watch: list[Path],
        *,
        repository_url: str | None = REPO,
        max_workspaces: int | None = None,
    ) -> WorkspaceRefused:
        before = [snapshot(w) for w in watch]
        r = await prepare_task_workspace(
            group_dir=None if group is None else str(group),
            task_id=tid,
            repository_url=repository_url,
            max_workspaces=max_workspaces,
        )
        assert isinstance(r, WorkspaceRefused), r
        assert r.reason == reason
        assert [snapshot(w) for w in watch] == before
        return r

    async def test_remote_mismatch_origin_repointed(self, tmp_path: Path) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        git(r.path, "remote", "set-url", "origin", "https://git.example.test/org/o.git")
        await self.fails_with(
            tmp_path, tid, "env_workspace_remote_mismatch", [tmp_path]
        )

    async def test_remote_mismatch_origin_removed(self, tmp_path: Path) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        git(r.path, "remote", "remove", "origin")
        await self.fails_with(
            tmp_path, tid, "env_workspace_remote_mismatch", [tmp_path]
        )

    async def test_branch_mismatch_another_branch_checked_out(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        git(r.path, "checkout", "-q", "-b", "other")
        await self.fails_with(
            tmp_path, tid, "env_workspace_branch_mismatch", [tmp_path]
        )

    async def test_unpreserved_commits_another_branch_out(self, tmp_path: Path) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        write(r.path, "a.txt", content="a\n")
        git(r.path, "add", "a.txt")
        git(r.path, "commit", "-q", "-m", "a")
        sha = git(r.path, "rev-parse", "HEAD")
        git(r.path, "checkout", "-q", "-b", "other")
        before = snapshot(r.path)
        again = await prepare(tmp_path, tid)
        assert isinstance(again, WorkspaceRefused)
        assert again.reason == "env_workspace_unpreserved_commits"
        assert f"refs/heads/{r.branch}" in again.error
        assert sha in again.error
        assert snapshot(r.path) == before

    async def test_unpreserved_commits_detached_head(self, tmp_path: Path) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        write(r.path, "a.txt", content="a\n")
        git(r.path, "add", "a.txt")
        git(r.path, "commit", "-q", "-m", "a")
        sha = git(r.path, "rev-parse", "HEAD")
        git(r.path, "checkout", "-q", "--detach")
        again = await prepare(tmp_path, tid)
        assert isinstance(again, WorkspaceRefused)
        assert again.reason == "env_workspace_unpreserved_commits"
        assert sha in again.error

    async def test_branch_mismatch_stays_when_branch_published_or_gone(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        write(r.path, "a.txt", content="a\n")
        git(r.path, "add", "a.txt")
        git(r.path, "commit", "-q", "-m", "a")
        # A remote-tracking ref that reaches the commit means it is published.
        git(r.path, "update-ref", f"refs/remotes/origin/{r.branch}", "HEAD")
        git(r.path, "checkout", "-q", "-b", "other")
        await self.fails_with(
            tmp_path, tid, "env_workspace_branch_mismatch", [tmp_path]
        )

    async def test_invalid_plain_directory_not_a_repository(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        ws = Path(task_workspace_path(str(tmp_path), tid))
        ws.mkdir(parents=True)
        write(ws, "keep.txt", content="mine\n")
        await self.fails_with(tmp_path, tid, "env_workspace_invalid", [tmp_path])

    async def test_invalid_workspace_is_a_symlink(self, tmp_path: Path) -> None:
        group = tmp_path / "group"
        outside = tmp_path / "outside"
        group.mkdir()
        outside.mkdir()
        git(outside, "init", "-q")
        git(outside, "remote", "add", "origin", REPO)
        tid = new_id()
        (group / TASK_WORKSPACES_DIR).mkdir()
        os.symlink(outside, task_workspace_path(str(group), tid))
        await self.fails_with(group, tid, "env_workspace_invalid", [group, outside])

    async def test_invalid_workspaces_root_is_a_symlink_elsewhere(
        self, tmp_path: Path
    ) -> None:
        group = tmp_path / "group"
        outside = tmp_path / "outside"
        group.mkdir()
        outside.mkdir()
        write(outside, "keep.txt", content="mine\n")
        os.symlink(outside, group / TASK_WORKSPACES_DIR)
        await self.fails_with(
            group, new_id(), "env_workspace_invalid", [group, outside]
        )

    @pytest.mark.skipif(
        os.geteuid() == 0,
        reason="root ignores directory permission bits, so read-only cannot be set up",
    )
    async def test_permission_group_directory_read_only(self, tmp_path: Path) -> None:
        group = tmp_path / "group"
        group.mkdir()
        write(group, "keep.txt", content="mine\n")
        group.chmod(0o500)
        try:
            await self.fails_with(group, new_id(), "env_workspace_permission", [group])
        finally:
            group.chmod(0o700)

    async def test_unconfigured_no_group_or_no_repository_url(
        self, tmp_path: Path
    ) -> None:
        await self.fails_with(None, new_id(), "env_workspace_unconfigured", [])
        await self.fails_with(
            tmp_path,
            new_id(),
            "env_workspace_unconfigured",
            [tmp_path],
            repository_url=None,
        )
        assert os.listdir(tmp_path) == []

    async def test_limit_new_workspace_over_cap_existing_still_passes(
        self, tmp_path: Path
    ) -> None:
        a, b = new_id(), new_id()
        for tid in (a, b):
            r = await prepare_task_workspace(
                group_dir=str(tmp_path),
                task_id=tid,
                repository_url=REPO,
                max_workspaces=2,
            )
            assert isinstance(r, WorkspaceReady)
            assert r.created is True
        await self.fails_with(
            tmp_path, new_id(), "env_workspace_limit", [tmp_path], max_workspaces=2
        )
        again = await prepare_task_workspace(
            group_dir=str(tmp_path),
            task_id=a,
            repository_url=REPO,
            max_workspaces=2,
        )
        assert isinstance(again, WorkspaceReady)
        assert again.created is False


class TestBranchProbeAndWipClaim:
    async def test_same_directory_branch_stays_checked_out(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        r = await prepare_ok(tmp_path, tid)
        sha = commit(r.path, "a.txt")
        again = await prepare(tmp_path, tid)
        assert isinstance(again, WorkspaceReady)
        assert again.created is False
        assert git(r.path, "symbolic-ref", "HEAD") == f"refs/heads/{r.branch}"
        assert git(r.path, "rev-parse", r.branch) == sha
        assert git(r.path, "merge-base", "--is-ancestor", sha, "HEAD") == ""
        probe = await probe_task_branch(r.path, r.branch)
        assert probe == BranchProbe(exists=True, unpublished=[sha])
        assert branch_wip_claim(r.branch, probe)["ref"] == sha

    async def test_gone_branch_says_so_plainly(self, tmp_path: Path) -> None:
        r = await prepare_ok(tmp_path, new_id())
        probe = await probe_task_branch(r.path, r.branch)
        assert probe == BranchProbe(exists=False, unpublished=[])
        claim = branch_wip_claim(r.branch, probe)
        assert f"branch {r.branch} does not exist" in claim["summary"]
        assert "ref" not in claim

    async def test_published_commits_are_not_unpublished(self, tmp_path: Path) -> None:
        r = await prepare_ok(tmp_path, new_id())
        first = commit(r.path, "a.txt")
        git(r.path, "update-ref", "refs/remotes/origin/main", first)
        second = commit(r.path, "b.txt")
        probe = await probe_task_branch(r.path, r.branch)
        assert probe.unpublished == [second]
        git(r.path, "update-ref", f"refs/remotes/origin/{r.branch}", second)
        none = await probe_task_branch(r.path, r.branch)
        assert none == BranchProbe(exists=True, unpublished=[])
        assert "no unpublished commits" in branch_wip_claim(r.branch, none)["summary"]


def prior(**over: Any) -> PriorWorkspace:
    base: dict[str, Any] = {
        "attempt": 1,
        "owner_agent_id": "agent-a",
        "owner_node_id": "node-a",
        "owner_status": "ended",
        "checkpoint_state": "nothing_to_save",
    }
    base.update(over)
    return PriorWorkspace(**base)


class TestReviewHeadPublished:
    TASK = "3878b95f-7b15-4d4a-b95e-fdd8accd26dd"
    SHA = "a" * 40
    ended = prior(checkpoint_state=None)

    def remote(
        self, branch: str, pull: str
    ) -> Callable[[list[str], str, str], Awaitable[str]]:
        async def run(args: list[str], cwd: str, ceiling: str) -> str:
            return (
                f"{branch}\trefs/heads/{task_branch(self.TASK)}\n"
                f"{pull}\trefs/pull/492/head"
            )

        return run

    async def proof(self, git_runner: Any) -> bool:
        return await review_head_published(
            group_dir=os.path.dirname(os.path.abspath(__file__)),
            task_id=self.TASK,
            repository_url=REPO,
            reviewed=ReviewedHead(pr=492, head_sha=self.SHA),
            git=git_runner,
        )

    def fence(self, published_head: bool) -> FenceRefusal | None:
        return fence_prior_workspaces(
            attempt=2,
            self_agent_id="agent-b",
            prior=[self.ended],
            published_head=published_head,
        )

    async def test_no_longer_blocks_when_branch_and_pr_head_at_reviewed_head(
        self,
    ) -> None:
        assert await self.proof(self.remote(self.SHA, self.SHA)) is True
        assert self.fence(True) is None

    async def test_still_blocks_when_unproven(self) -> None:
        refusal = self.fence(False)
        assert refusal is not None
        assert refusal.reason == "env_workspace_prior_unverified"
        assert await self.proof(self.remote("b" * 40, self.SHA)) is False

        async def only_pull(args: list[str], cwd: str, ceiling: str) -> str:
            return f"{self.SHA}\trefs/pull/492/head"

        async def unreachable(args: list[str], cwd: str, ceiling: str) -> str:
            raise RuntimeError("unreachable")

        assert await self.proof(only_pull) is False
        assert await self.proof(unreachable) is False

    def test_never_excuses_a_saved_checkpoint(self) -> None:
        r = fence_prior_workspaces(
            attempt=2,
            self_agent_id="agent-b",
            prior=[prior(checkpoint_state="saved")],
            published_head=True,
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"


class TestFenceEmptyWorkspaceNeedsProof:
    @staticmethod
    def fence(
        lst: list[PriorWorkspace] | None,
        self_id: str | None = "agent-b",
        attempt: int = 2,
    ) -> FenceRefusal | None:
        return fence_prior_workspaces(attempt=attempt, self_agent_id=self_id, prior=lst)

    def test_lets_first_attempt_and_same_instance_retry_through(self) -> None:
        assert self.fence([], "agent-b", 1) is None
        assert self.fence(None, "agent-b", 1) is None
        assert (
            self.fence([prior(owner_agent_id="agent-b", checkpoint_state=None)]) is None
        )

    def test_accepts_only_other_workers_nothing_to_save_as_absence(self) -> None:
        assert self.fence([prior()]) is None

    def test_refuses_saved_checkpoint_not_restorable_naming_provenance(self) -> None:
        r = self.fence([prior(checkpoint_state="saved", owner_status="live")])
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"
        assert "agent agent-a" in r.error
        assert "node node-a" in r.error
        assert "checkpoint step saved" in r.error

    @pytest.mark.parametrize(
        "state",
        [
            pytest.param("failed", id="failed"),
            pytest.param("running", id="stale (running, never finished)"),
            pytest.param(None, id="never reported"),
        ],
    )
    def test_does_not_report_unknown_as_absent(self, state: Any) -> None:
        r = self.fence([prior(checkpoint_state=state)])
        assert r is not None
        assert r.reason == "env_workspace_prior_unverified"

    def test_marks_refusal_pending_only_when_every_step_may_still_be_reported(
        self,
    ) -> None:
        def pending(lst: list[PriorWorkspace]) -> bool | None:
            r = self.fence(lst)
            assert r is not None
            return r.pending

        assert pending([prior(checkpoint_state="running")]) is True
        assert pending([prior(checkpoint_state=None)]) is True
        assert pending([prior(checkpoint_state="failed")]) is False
        assert (
            pending(
                [
                    prior(checkpoint_state=None),
                    prior(attempt=2, checkpoint_state="failed"),
                ]
            )
            is False
        )
        assert pending([prior(checkpoint_state="saved")]) is False

    def test_refuses_missing_owner_and_older_server_silence(self) -> None:
        r = self.fence(
            [prior(owner_node_id=None, owner_status="unknown", checkpoint_state=None)]
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unverified"
        assert "node not reported" in r.error
        silent = self.fence(None)
        assert silent is not None
        assert silent.reason == "env_workspace_prior_unverified"

    def test_not_satisfied_by_a_newer_proof(self) -> None:
        r = self.fence(
            [
                prior(checkpoint_state="failed"),
                prior(attempt=2, owner_agent_id="agent-c"),
            ],
            "agent-b",
            3,
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unverified"
        assert "attempt 1" in r.error
        assert "attempt 2" not in r.error

    def test_fences_work_after_this_instances_newest_attempt_a_b_a(self) -> None:
        ab_a = [
            prior(owner_agent_id="agent-b", checkpoint_state="nothing_to_save"),
            prior(attempt=2, owner_agent_id="agent-a", checkpoint_state="saved"),
        ]
        # attempt 3 on agent-b: attempt 2 on agent-a is newer than anything b ran
        r = fence_prior_workspaces(
            attempt=3, self_agent_id="agent-b", prior=ab_a, has_local_work=True
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"
        assert "attempt 2" in r.error

    def test_does_not_refence_attempts_older_than_newest_reconciled_one(self) -> None:
        lst = [
            prior(attempt=1, owner_agent_id="agent-a", checkpoint_state=None),
            prior(
                attempt=2, owner_agent_id="agent-b", checkpoint_state="nothing_to_save"
            ),
        ]
        assert (
            fence_prior_workspaces(
                attempt=3, self_agent_id="agent-b", prior=lst, has_local_work=True
            )
            is None
        )

    @pytest.mark.parametrize(
        "state",
        [
            pytest.param(None, id="crashed before its checkpoint"),
            pytest.param(None, id="was blocked by the fence (no checkpoint reported)"),
            pytest.param("running", id="released mid-checkpoint"),
            pytest.param("failed", id="checkpoint failed"),
        ],
    )
    def test_prior_self_claim_is_not_proof_of_reconciliation(self, state: Any) -> None:
        # A1 saved foreign WIP; B2 claimed then died or was blocked before preparing
        # its workspace; B3 must still see A1 as unreconciled.
        lst = [
            prior(attempt=1, owner_agent_id="agent-a", checkpoint_state="saved"),
            prior(attempt=2, owner_agent_id="agent-b", checkpoint_state=state),
        ]
        for has_local_work in (False, True):
            r = fence_prior_workspaces(
                attempt=3,
                self_agent_id="agent-b",
                prior=lst,
                has_local_work=has_local_work,
            )
            assert r is not None
            assert r.reason == "env_workspace_prior_unavailable"
            assert "attempt 1" in r.error

    def test_completed_attempts_failed_checkpoint_does_not_fence(self) -> None:
        failed: dict[str, Any] = {
            "attempt": 1,
            "owner_agent_id": "agent-a",
            "checkpoint_state": "failed",
        }
        assert self.fence([prior(**failed, completed=True)], "agent-b", 2) is None
        for lst in (
            [prior(**failed, completed=False)],
            [prior(**failed)],
        ):
            r = self.fence(lst, "agent-b", 2)
            assert r is not None
            assert r.reason == "env_workspace_prior_unverified"

    def test_older_server_silence_only_passes_with_local_work(self) -> None:
        assert (
            fence_prior_workspaces(
                attempt=2, self_agent_id="agent-b", prior=None, has_local_work=True
            )
            is None
        )
        r = fence_prior_workspaces(attempt=2, self_agent_id="agent-b", prior=None)
        assert r is not None
        assert r.reason == "env_workspace_prior_unverified"

    def test_treats_unknown_own_identity_as_another_instance(self) -> None:
        r = self.fence([prior(owner_agent_id="agent-b", checkpoint_state=None)], None)
        assert r is not None
        assert r.reason == "env_workspace_prior_unverified"

    def test_fences_attempt_1_of_retry_generation_orders_cutoff_by_claim_sequence(
        self,
    ) -> None:
        # Regression: operator retry resets attempt to 1, but earlier foreign WIP is
        # still fenced.
        failed_prior = self.fence(
            [prior(attempt=1, owner_agent_id="agent-a", checkpoint_state="failed")],
            "agent-b",
            1,
        )
        assert failed_prior is not None
        assert failed_prior.reason == "env_workspace_prior_unverified"
        assert "agent agent-a" in failed_prior.error
        assert "attempt 1" in failed_prior.error

        saved = self.fence(
            [prior(attempt=1, owner_agent_id="agent-a", checkpoint_state="saved")],
            "agent-b",
            1,
        )
        assert saved is not None
        assert saved.reason == "env_workspace_prior_unavailable"
        assert (
            self.fence(
                [
                    prior(
                        attempt=1,
                        owner_agent_id="agent-a",
                        checkpoint_state="nothing_to_save",
                    )
                ],
                "agent-b",
                1,
            )
            is None
        )
        assert self.fence([], "agent-b", 1) is None

        # Gen 1 had attempt 2 on self; Gen 2 reset to attempt 1 on foreign agent-a.
        # Foreign Gen 2 attempt 1 is newer in claim order and must still fence self's
        # Gen 2 attempt 2.
        foreign_after_retry = [
            prior(
                attempt=1, owner_agent_id="agent-b", checkpoint_state="nothing_to_save"
            ),
            prior(
                attempt=2, owner_agent_id="agent-b", checkpoint_state="nothing_to_save"
            ),
            prior(attempt=1, owner_agent_id="agent-a", checkpoint_state="failed"),
        ]
        r = fence_prior_workspaces(
            attempt=2,
            self_agent_id="agent-b",
            prior=foreign_after_retry,
            has_local_work=True,
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unverified"

        # Reconciled self attempt 1 in Gen 2 advances cutoff past higher-numbered
        # Gen 1 foreign attempts.
        reconciled_after_retry = [
            prior(attempt=1, owner_agent_id="agent-a", checkpoint_state="failed"),
            prior(attempt=2, owner_agent_id="agent-a", checkpoint_state="failed"),
            prior(
                attempt=1, owner_agent_id="agent-b", checkpoint_state="nothing_to_save"
            ),
        ]
        assert (
            fence_prior_workspaces(
                attempt=2,
                self_agent_id="agent-b",
                prior=reconciled_after_retry,
                has_local_work=True,
            )
            is None
        )

        # Unreconciled self attempt 1 in Gen 2 does not clear Gen 1 foreign work.
        unreconciled_after_retry = [
            prior(attempt=1, owner_agent_id="agent-a", checkpoint_state="saved"),
            prior(attempt=1, owner_agent_id="agent-b", checkpoint_state="failed"),
        ]
        r = fence_prior_workspaces(
            attempt=2,
            self_agent_id="agent-b",
            prior=unreconciled_after_retry,
            has_local_work=True,
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"


NODE = "node-restore-proof"
EXPECTED = ExpectedCheckpoint(id="20260101120000-abcdef012345", sha256="a" * 64)


def saved_row(attempt: int, **over: Any) -> PriorWorkspace:
    base: dict[str, Any] = {
        "attempt": attempt,
        "owner_agent_id": "agent-a",
        "owner_node_id": NODE,
        "owner_status": "ended",
        "checkpoint_state": "saved",
    }
    base.update(over)
    return PriorWorkspace(**base)


def restore_proof(_task_id: str, **over: Any) -> Any:
    from argus_worker.workspace.checkpoint import RestoreProof

    base: dict[str, Any] = {
        "task_id": _task_id,
        "repository_url": REPO,
        "node_id": NODE,
        "checkpoint_id": EXPECTED.id,
        "manifest_sha256": EXPECTED.sha256,
        "manifest_attempt": 1,
        "equivalent_attempts": [],
        "superseded_attempts": [],
        "verified": "restored",
    }
    base.update(over)
    return RestoreProof(**base)


def fence_ctx(task_id: str, proof: Any = None, **over: Any) -> dict[str, Any]:
    ctx: dict[str, Any] = {
        "attempt": 2,
        "self_agent_id": "agent-b",
        "prior": [saved_row(1)],
        "restore_proof": proof,
        "task_id": task_id,
        "repository_url": REPO,
        "self_node_id": NODE,
        "expected_checkpoint": EXPECTED,
    }
    ctx.update(over)
    return ctx


class TestFenceRestoreProof:
    def test_still_refuses_foreign_saved_row_with_local_work_but_no_proof(
        self,
    ) -> None:
        r = fence_prior_workspaces(
            **fence_ctx("00000000-0000-4000-8000-000000000001"), has_local_work=True
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"

    @pytest.mark.parametrize(
        "tweak",
        [
            pytest.param({"manifest_attempt": 9}, id="wrong attempt"),
            pytest.param({"task_id": new_id()}, id="wrong task"),
            pytest.param({"node_id": "other-node"}, id="wrong node"),
            pytest.param(
                {"repository_url": "https://git.example.test/x/y.git"},
                id="wrong repository",
            ),
            pytest.param({"manifest_sha256": "f" * 64}, id="wrong digest"),
            pytest.param(
                {"checkpoint_id": "19990101120000-000000000000"},
                id="wrong checkpoint id",
            ),
        ],
    )
    def test_fail_closed(self, tweak: dict[str, Any]) -> None:
        tid = new_id()
        bad = restore_proof(tid, **tweak)
        assert not prior_saved_reconciled_by_restore_proof(
            saved_row(1),
            bad,
            task_id=tid,
            repository_url=REPO,
            self_node_id=NODE,
            expected_checkpoint=EXPECTED,
        )
        r = fence_prior_workspaces(**fence_ctx(tid, bad))
        assert r is not None
        assert r.reason in (
            "env_workspace_prior_unavailable",
            "env_workspace_prior_unverified",
        )

    def test_reconciles_none_when_two_foreign_saved_rows_share_attempt(self) -> None:
        tid = new_id()
        proof = restore_proof(tid)
        other = saved_row(1, owner_agent_id="agent-z", owner_node_id=NODE)
        # Control: one match reconciles it.
        assert fence_prior_workspaces(**fence_ctx(tid, proof)) is None
        r = fence_prior_workspaces(**fence_ctx(tid, proof, prior=[saved_row(1), other]))
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"
        # A row reported on a different node than the proof's is never reconciled.
        elsewhere_node = saved_row(1, owner_node_id="node-other")
        assert not prior_saved_reconciled_by_restore_proof(elsewhere_node, proof)
        r = fence_prior_workspaces(
            **fence_ctx(tid, proof, prior=[saved_row(1), elsewhere_node])
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"
        # Two rows share attempt 1 and differ in owner node and agent: the other-node
        # row is never reconciled, and the pair still fails the fence.
        other_node_row = saved_row(
            1, owner_agent_id="agent-y", owner_node_id="node-other-z"
        )
        assert not prior_saved_reconciled_by_restore_proof(other_node_row, proof)
        for rows in (
            [saved_row(1), other_node_row],
            [other_node_row, saved_row(1)],
        ):
            r = fence_prior_workspaces(**fence_ctx(tid, proof, prior=rows))
            assert r is not None
            assert r.reason == "env_workspace_prior_unavailable"

    def test_reconciles_only_attempts_the_proof_names(self) -> None:
        tid = new_id()
        proof = restore_proof(tid, equivalent_attempts=[2])
        ctx: dict[str, Any] = {
            "task_id": tid,
            "repository_url": REPO,
            "self_node_id": NODE,
            "expected_checkpoint": EXPECTED,
        }
        assert prior_saved_reconciled_by_restore_proof(saved_row(2), proof, **ctx)
        assert not prior_saved_reconciled_by_restore_proof(saved_row(3), proof, **ctx)
        assert not prior_saved_reconciled_by_restore_proof(
            saved_row(2), proof, **{**ctx, "self_node_id": "other"}
        )
        assert not prior_saved_reconciled_by_restore_proof(
            saved_row(2), proof, **{**ctx, "task_id": new_id()}
        )


class TestFenceRestoreProofWithCheckpoints:
    """Save and restore across group directories with the real checkpoint module."""

    async def test_reconciles_after_save_and_restore_across_two_group_dirs(
        self, tmp_path: Path
    ) -> None:
        from argus_worker.workspace.checkpoint import (
            checkpoint_ref,
            checkpoint_task_workspace,
            parse_checkpoint_ref,
            restore_task_workspace,
        )

        tid = new_id()
        store = tmp_path / "store"
        group_a = tmp_path / "a"
        group_b = tmp_path / "b"
        store.mkdir(mode=0o700)
        group_a.mkdir()
        group_b.mkdir()
        prep = await prepare_ok(group_a, tid)
        write(prep.path, "wip.txt", content="draft\n")
        c = await checkpoint_task_workspace(
            group_dir=str(group_a),
            store_root=str(store),
            task_id=tid,
            attempt=1,
            repository_url=REPO,
            node_id=NODE,
        )
        assert c.ok is True
        assert c.empty is False
        parsed = parse_checkpoint_ref(checkpoint_ref(c.id, c.manifest_sha256))
        assert parsed is not None
        expected = ExpectedCheckpoint(id=parsed.id, sha256=parsed.sha256)
        restored = await restore_task_workspace(
            group_dir=str(group_b),
            store_root=str(store),
            task_id=tid,
            repository_url=REPO,
            attempt=2,
            node_id=NODE,
            expected=parsed,
        )
        assert restored.ok is True
        assert restored.restored is True
        proof = restored.proof
        r = fence_prior_workspaces(
            **fence_ctx(tid, proof, prior=[saved_row(1), saved_row(2)])
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"
        assert (
            fence_prior_workspaces(
                **fence_ctx(tid, proof, expected_checkpoint=expected)
            )
            is None
        )
        again = await restore_task_workspace(
            group_dir=str(group_b),
            store_root=str(store),
            task_id=tid,
            repository_url=REPO,
            attempt=3,
            node_id=NODE,
            expected=parsed,
        )
        assert again.ok is True
        assert again.reason == "already_present"
        assert (
            fence_prior_workspaces(
                **fence_ctx(tid, again.proof, expected_checkpoint=expected)
            )
            is None
        )

    async def _flow(self, tmp_path: Path, *, edit_before_save: bool) -> Any:
        from argus_worker.workspace.checkpoint import (
            checkpoint_ref,
            checkpoint_task_workspace,
            parse_checkpoint_ref,
            restore_task_workspace,
        )

        tid = new_id()
        store = tmp_path / "store"
        a, b, c = (tmp_path / n for n in ("a", "b", "c"))
        store.mkdir(mode=0o700)
        for d in (a, b, c):
            d.mkdir()
        prep = await prepare_ok(a, tid)
        write(prep.path, "wip.txt", content="draft\n")

        async def save(group: Path, attempt: int) -> Any:
            return await checkpoint_task_workspace(
                group_dir=str(group),
                store_root=str(store),
                task_id=tid,
                attempt=attempt,
                repository_url=REPO,
                node_id=NODE,
            )

        first = await save(a, 1)
        assert first.ok is True
        assert first.empty is False
        pinned = parse_checkpoint_ref(checkpoint_ref(first.id, first.manifest_sha256))
        assert pinned is not None

        async def restore(group: Path, attempt: int) -> Any:
            return await restore_task_workspace(
                group_dir=str(group),
                store_root=str(store),
                task_id=tid,
                repository_url=REPO,
                attempt=attempt,
                node_id=NODE,
                expected=pinned,
            )

        second_restore = await restore(b, 2)
        assert second_restore.ok is True
        assert second_restore.restored is True
        if edit_before_save:
            write(task_workspace_path(str(b), tid), "wip.txt", content="changed\n")
        second = await save(b, 2)
        assert second.ok is True
        assert second.empty is False
        assert second.id != first.id
        # Attempt 3 starts on a third instance; the continuation still pins
        # attempt 1's checkpoint.
        third = await restore(c, 3)
        assert third.ok is True
        return fence_prior_workspaces(
            **fence_ctx(
                tid,
                third.proof,
                attempt=3,
                self_agent_id="agent-c",
                prior=[saved_row(1), saved_row(2)],
                expected_checkpoint=ExpectedCheckpoint(
                    id=pinned.id, sha256=pinned.sha256
                ),
            )
        )

    async def test_lets_next_attempt_pass_without_operator_attestation(
        self, tmp_path: Path
    ) -> None:
        assert await self._flow(tmp_path, edit_before_save=False) is None

    async def test_still_refuses_newer_checkpoint_whose_bytes_differ(
        self, tmp_path: Path
    ) -> None:
        r = await self._flow(tmp_path, edit_before_save=True)
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"


def failed_row(attempt: int, **over: Any) -> PriorWorkspace:
    return prior(**({"attempt": attempt, "checkpoint_state": "failed"} | over))


def preservation_proof(task_id: str, **over: Any) -> PreservationProof:
    base: dict[str, Any] = {
        "task_id": task_id,
        "attempt": 1,
        "preservation_id": "20261129120000-abcdef012345",
        "manifest_sha256": "a" * 64,
        "repository_url": REPO,
        "branch": task_branch(task_id),
    }
    base.update(over)
    return PreservationProof(**base)


class TestFencePreservationProof:
    def test_reconciles_only_matching_non_saved_row(self) -> None:
        tid = new_id()
        proof = preservation_proof(tid)
        ctx: dict[str, Any] = {"task_id": tid, "repository_url": REPO}

        def reconciled(row: PriorWorkspace, p: PreservationProof, **c: Any) -> bool:
            return prior_reconciled_by_preservation_proof(row, p, **(ctx | c))

        assert reconciled(failed_row(1), proof)
        assert not reconciled(failed_row(2), proof)
        assert not reconciled(failed_row(1), proof, task_id=new_id())
        assert not reconciled(
            failed_row(1), proof, repository_url="https://git.example.test/x/y.git"
        )
        assert not reconciled(failed_row(1, checkpoint_state="saved"), proof)
        assert not reconciled(
            failed_row(1), preservation_proof(tid, preservation_id="bad")
        )
        assert not reconciled(
            failed_row(1), preservation_proof(tid, manifest_sha256="nope")
        )
        assert not reconciled(
            failed_row(1), preservation_proof(tid, branch="argus/task-deadbeef")
        )

    def test_reconciles_that_row_in_fence_but_refuses_saved_and_ambiguous(
        self,
    ) -> None:
        tid = new_id()
        proof = preservation_proof(tid)
        common: dict[str, Any] = {
            "attempt": 2,
            "self_agent_id": "agent-b",
            "has_local_work": True,
            "preservation_proof": proof,
            "task_id": tid,
            "repository_url": REPO,
        }
        assert fence_prior_workspaces(prior=[failed_row(1)], **common) is None
        r = fence_prior_workspaces(
            prior=[failed_row(1, checkpoint_state="saved")], **common
        )
        assert r is not None
        assert r.reason == "env_workspace_prior_unavailable"
        twin = failed_row(1, owner_agent_id="agent-z")
        r = fence_prior_workspaces(prior=[failed_row(1), twin], **common)
        assert r is not None
        assert r.reason == "env_workspace_prior_unverified"


class TestCheckWorkspaceClean:
    @staticmethod
    async def clean(
        group: Path,
        tid: str,
        *,
        reviewed: ReviewedHead | None = None,
        git_runner: Any = default_git,
    ) -> WorkspaceCleanResult:
        return await check_workspace_clean(
            group_dir=str(group),
            task_id=tid,
            repository_url=REPO,
            reviewed=reviewed,
            git=git_runner,
        )

    async def test_proves_clean_fully_published_workspace_is_clean(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        prep = await prepare_ok(tmp_path, tid)
        want = WorkspaceCleanResult(ok=True, clean=True)

        # Fresh unborn workspace has nothing to save.
        assert await self.clean(tmp_path, tid) == want

        # Commit on task branch and record matching remote-tracking ref.
        write(prep.path, "README.md", content="hello\n")
        git(prep.path, "add", "README.md")
        git(prep.path, "commit", "-q", "-m", "initial")
        sha = git(prep.path, "rev-parse", "HEAD")
        git(prep.path, "update-ref", f"refs/remotes/origin/{prep.branch}", sha)
        assert await self.clean(tmp_path, tid) == want

        # Detached HEAD at the same published commit is also clean.
        git(prep.path, "checkout", "-q", "--detach", sha)
        assert await self.clean(tmp_path, tid) == want

    async def test_detects_unpublished_commits_on_branch_detached_or_other_refs(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        prep = await prepare_ok(tmp_path, tid)
        unpublished = WorkspaceCleanResult(
            ok=True, clean=False, reason="unpublished_commits"
        )

        # Unpublished commit on task branch.
        write(prep.path, "a.txt", content="one\n")
        git(prep.path, "add", "a.txt")
        git(prep.path, "commit", "-q", "-m", "local")
        assert await self.clean(tmp_path, tid) == unpublished

        # Publish it, then create an unpublished commit on detached HEAD.
        pub = git(prep.path, "rev-parse", "HEAD")
        git(prep.path, "update-ref", f"refs/remotes/origin/{prep.branch}", pub)
        git(prep.path, "checkout", "-q", "--detach", pub)
        write(prep.path, "b.txt", content="detached\n")
        git(prep.path, "add", "b.txt")
        git(prep.path, "commit", "-q", "-m", "detached local")
        assert await self.clean(tmp_path, tid) == unpublished

        # Return to published task branch, but leave an unpublished commit on another
        # local branch.
        git(prep.path, "checkout", "-q", "-b", "side-wip")
        git(prep.path, "checkout", "-q", prep.branch)
        assert await self.clean(tmp_path, tid) == unpublished

    async def test_detached_reviewed_pr_head_published_only_when_forge_holds_it(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        prep = await prepare_ok(tmp_path, tid)
        write(prep.path, "a.txt", content="reviewed\n")
        git(prep.path, "add", "a.txt")
        git(prep.path, "commit", "-q", "-m", "reviewed head")
        sha = git(prep.path, "rev-parse", "HEAD")
        # The review checkout: detached, on a non-remote ref; the PR branch is gone
        # from origin.
        git(prep.path, "update-ref", "refs/review/pr7head", sha)
        git(prep.path, "checkout", "-q", "--detach", sha)
        git(prep.path, "branch", "-q", "-D", prep.branch)

        def forge(advertised: str) -> Callable[[list[str], str, str], Awaitable[str]]:
            async def run(args: list[str], cwd: str, ceiling: str) -> str:
                if args[0] == "ls-remote":
                    return advertised
                return await default_git(args, cwd, ceiling)

            return run

        reviewed = ReviewedHead(pr=7, head_sha=sha)

        # No forge evidence: still unpublished.
        assert await self.clean(tmp_path, tid) == WorkspaceCleanResult(
            ok=True, clean=False, reason="unpublished_commits"
        )
        r = await self.clean(tmp_path, tid, reviewed=reviewed, git_runner=forge(""))
        assert r.clean is False
        other = "1" * 40
        r = await self.clean(
            tmp_path,
            tid,
            reviewed=reviewed,
            git_runner=forge(f"{other}\trefs/pull/7/head"),
        )
        assert r.clean is False
        # A reviewer commit on top of the reviewed head is not on the forge.
        write(prep.path, "b.txt", content="fix\n")
        git(prep.path, "add", "b.txt")
        git(prep.path, "commit", "-q", "-m", "reviewer fix")
        r = await self.clean(
            tmp_path,
            tid,
            reviewed=reviewed,
            git_runner=forge(f"{sha}\trefs/pull/7/head"),
        )
        assert r.clean is False
        assert r.reason == "unpublished_commits"
        git(prep.path, "reset", "-q", "--hard", sha)

        # The forge advertises the reviewed head: published.
        assert await self.clean(
            tmp_path,
            tid,
            reviewed=reviewed,
            git_runner=forge(f"{sha}\trefs/pull/7/head"),
        ) == WorkspaceCleanResult(ok=True, clean=True)

    async def test_detects_staged_unstaged_and_untracked_changes(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        prep = await prepare_ok(tmp_path, tid)
        write(prep.path, "file.txt", content="v1\n")
        git(prep.path, "add", "file.txt")
        git(prep.path, "commit", "-q", "-m", "base")
        pub = git(prep.path, "rev-parse", "HEAD")
        git(prep.path, "update-ref", f"refs/remotes/origin/{prep.branch}", pub)
        uncommitted = WorkspaceCleanResult(
            ok=True, clean=False, reason="uncommitted_changes"
        )

        # Untracked file.
        write(prep.path, "scratch.txt", content="untracked\n")
        assert await self.clean(tmp_path, tid) == uncommitted
        os.remove(os.path.join(prep.path, "scratch.txt"))

        # Unstaged modification.
        write(prep.path, "file.txt", content="v2\n")
        assert await self.clean(tmp_path, tid) == uncommitted

        # Staged modification.
        git(prep.path, "add", "file.txt")
        assert await self.clean(tmp_path, tid) == uncommitted

    async def test_fails_closed_on_missing_workspace_or_non_inert_git_config(
        self, tmp_path: Path
    ) -> None:
        tid = new_id()
        (tmp_path / TASK_WORKSPACES_DIR).mkdir(parents=True)
        r = await self.clean(tmp_path, tid)
        assert r.ok is False
        assert r.reason == "env_checkpoint_invalid"

        prep = await prepare_ok(tmp_path, tid)
        git(prep.path, "config", "filter.evil.clean", "touch pwned")
        r = await self.clean(tmp_path, tid)
        assert r.ok is False
        assert r.reason == "env_checkpoint_invalid"
