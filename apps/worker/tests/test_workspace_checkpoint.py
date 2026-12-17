"""Port of `integrations/nanoclaw/argus-checkpoint.test.ts`."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from argus_core.tasks import PriorWorkspace
from argus_worker.workspace import checkpoint as checkpoint_mod
from argus_worker.workspace.checkout import (
    TASK_WORKSPACES_DIR,
    WORKER_GIT_HOOKS_PATH,
    ExpectedCheckpoint,
    WorkspaceReady,
    fence_prior_workspaces,
    prepare_task_workspace,
    task_workspace_path,
)
from argus_worker.workspace.checkpoint import (
    GIT_STEP_TIMEOUT_S,
    CheckpointError,
    CheckpointResolution,
    CheckpointResult,
    PublicationProof,
    RestoreProof,
    RestoreResult,
    SupersedeResult,
    acquire_lease,
    checkpoint_ref,
    checkpoint_task_workspace,
    parse_checkpoint_ref,
    parse_preservation_ref,
    preservation_ref,
    resolution_evidence,
    resolve_stale_checkpoint,
    restore_task_workspace,
    supersede_checkpoints,
    supersede_older_checkpoint,
)
from argus_worker.workspace.git import GitError, default_git

REPO = "https://git.example.test/org/repo.git"
NODE = "node-a"


@pytest.fixture(autouse=True)
def isolated_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path_factory.mktemp("argus-ckpt-home-")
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


def _real_git() -> str:
    return "/usr/bin/git" if os.path.exists("/usr/bin/git") else "git"


def git(cwd: str | Path, *args: str, input: bytes | None = None) -> str:
    return (
        subprocess.run(
            [_real_git(), *args],
            cwd=cwd,
            env=git_env(),
            capture_output=True,
            check=True,
            input=input,
        )
        .stdout.decode()
        .strip()
    )


def now_ms() -> float:
    return time.time() * 1000


def write(path: str | Path, content: str | bytes, mode: int | None = None) -> None:
    p = Path(path)
    if isinstance(content, str):
        p.write_text(content)
    else:
        p.write_bytes(content)
    if mode is not None:
        p.chmod(mode)


def snapshot(directory: str | Path, skip_git: bool = True) -> dict[str, str]:
    """Every entry under `directory` outside .git: content hashes, link targets, modes."""
    root = Path(directory)
    out: dict[str, str] = {}

    def walk(p: Path) -> None:
        st = p.lstat()
        rel = os.path.relpath(p, root)
        if skip_git and rel == ".git":
            return
        if stat.S_ISLNK(st.st_mode):
            out[rel] = f"link:{os.readlink(p)}"
        elif stat.S_ISDIR(st.st_mode):
            out[rel] = "dir"
            for name in sorted(os.listdir(p)):
                walk(p / name)
        else:
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
            # Group/other write bits are a umask artifact: git materializes
            # tracked files through the restoring process's umask, and a
            # checkpoint records only the git mode for them.
            out[rel] = f"file:{st.st_mode & 0o755:o}:{sha}"

    walk(root)
    return out


@dataclass
class World:
    task_id: str
    store: str
    group_a: str  # instance A (interrupted)
    group_b: str  # instance B (resumes), isolated from A
    ws_a: str


async def make_world(root: Path, repository_url: str = REPO) -> World:
    """Instance A holds: published base, 2 unpublished commits, staged, unstaged,
    untracked work."""
    task_id = str(uuid.uuid4())
    store = root / "store"
    group_a = root / "instance-a" / "groups" / "argus"
    group_b = root / "instance-b" / "groups" / "argus"
    group_a.mkdir(parents=True)
    group_b.mkdir(parents=True)
    prepared = await prepare_task_workspace(
        group_dir=str(group_a), task_id=task_id, repository_url=repository_url
    )
    assert isinstance(prepared, WorkspaceReady), prepared
    ws = Path(prepared.path)
    write(ws / "base.txt", "base\n")
    write(ws / "tracked.txt", "one\n")
    write(ws / ".gitignore", "ignored.log\n")
    git(ws, "add", ".")
    git(ws, "commit", "-q", "-m", "base")
    git(ws, "update-ref", "refs/remotes/origin/main", "HEAD")  # published
    write(ws / "unpublished-1.txt", "u1\n")
    git(ws, "add", ".")
    git(ws, "commit", "-q", "-m", "unpublished 1")
    write(ws / "tracked.txt", "one\ntwo\n")
    git(ws, "commit", "-q", "-am", "unpublished 2")
    # staged: new file + modification; unstaged: another modification; binary too
    write(ws / "staged-new.txt", "staged\n")
    write(ws / "base.txt", "base\nstaged edit\n")
    write(ws / "blob.bin", bytes([0, 1, 2, 255, 254, 0]))
    git(ws, "add", "staged-new.txt", "base.txt", "blob.bin")
    write(ws / "tracked.txt", "one\ntwo\nunstaged edit\n")
    # untracked: nested file, executable, relative symlink, ignored file, a secret
    (ws / "src" / "deep").mkdir(parents=True)
    write(ws / "src" / "deep" / "new.ts", "export const x = 1;\n")
    write(ws / "run.sh", "#!/bin/sh\n", 0o755)
    os.symlink("src/deep/new.ts", ws / "link.ts")
    write(ws / "ignored.log", "noise\n")
    write(ws / ".env", "TOKEN=super-secret-value\n")
    return World(task_id, str(store), str(group_a), str(group_b), str(ws))


@pytest.fixture
async def w(tmp_path: Path) -> World:
    return await make_world(tmp_path)


def ckpt(w: World, **over: Any) -> Awaitable[CheckpointResult]:
    kw: dict[str, Any] = {
        "group_dir": w.group_a,
        "store_root": w.store,
        "task_id": w.task_id,
        "attempt": 1,
        "repository_url": REPO,
        "node_id": NODE,
    }
    return checkpoint_task_workspace(**{**kw, **over})


def restore(w: World, **over: Any) -> Awaitable[RestoreResult]:
    kw: dict[str, Any] = {
        "group_dir": w.group_b,
        "store_root": w.store,
        "task_id": w.task_id,
        "repository_url": REPO,
        "attempt": 2,
        "node_id": NODE,
    }
    return restore_task_workspace(**{**kw, **over})


def task_store(w: World) -> str:
    return os.path.join(w.store, w.task_id)


def checkpoint_ids(w: World) -> list[str]:
    d = task_store(w)
    if not os.path.exists(d):
        return []
    return sorted(n for n in os.listdir(d) if re.match(r"\d{14}-", n))


def checkpoint_dir(w: World) -> str:
    return os.path.join(task_store(w), checkpoint_ids(w)[-1])


def ws_b(w: World) -> str:
    return task_workspace_path(w.group_b, w.task_id)


def read_manifest(w: World) -> dict[str, Any]:
    return json.loads(Path(checkpoint_dir(w), "manifest.json").read_text())


def saved(r: CheckpointResult) -> CheckpointResult:
    assert r.ok and not r.empty, r
    return r


def failed(r: Any, reason: str) -> None:
    assert not r.ok, r
    assert r.reason == reason, r


class TestCheckpointAndRestoreAcrossTwoInstances:
    async def test_restores_all_work_with_identical_hashes(self, w: World):
        before = snapshot(w.ws_a)
        head_a = git(w.ws_a, "rev-parse", "HEAD")
        status_a = git(w.ws_a, "status", "--porcelain=v1")
        staged_diff_a = git(w.ws_a, "diff", "--cached", "--binary")
        unstaged_diff_a = git(w.ws_a, "diff", "--binary")
        log_a = git(w.ws_a, "log", "--format=%H %s")

        c = await ckpt(w)
        assert c.ok and not c.empty
        # the source is never modified by a checkpoint
        assert snapshot(w.ws_a) == before
        assert git(w.ws_a, "rev-parse", "HEAD") == head_a

        # "interrupted": instance A is gone for B's purposes; B shares only the store
        assert not os.path.exists(ws_b(w))
        r = await restore(w)
        assert r.ok and r.restored and r.head == head_a
        assert r.manifest_sha256 == c.manifest_sha256

        ws = ws_b(w)
        assert git(ws, "rev-parse", "HEAD") == head_a
        assert git(ws, "log", "--format=%H %s") == log_a
        assert (
            git(ws, "symbolic-ref", "HEAD") == f"refs/heads/argus/task-{w.task_id[:8]}"
        )
        assert git(ws, "config", "--get-all", "remote.origin.url") == REPO
        assert git(ws, "diff", "--cached", "--binary") == staged_diff_a
        assert git(ws, "diff", "--binary") == unstaged_diff_a

        # everything but the ignored file and the secret is byte-identical, modes too
        expected = {k: v for k, v in before.items() if k not in ("ignored.log", ".env")}
        assert snapshot(ws) == expected
        assert git(ws, "status", "--porcelain=v1") == "\n".join(
            line for line in status_a.split("\n") if not line.endswith(".env")
        )
        assert os.readlink(os.path.join(ws, "link.ts")) == "src/deep/new.ts"

        # the restored workspace is what the next attempt's preflight expects
        again = await prepare_task_workspace(
            group_dir=w.group_b, task_id=w.task_id, repository_url=REPO
        )
        assert isinstance(again, WorkspaceReady) and not again.created
        # A kept its own work too: a restore never reads or moves it
        assert snapshot(w.ws_a) == before

    async def test_leaves_nothing_for_a_clean_or_missing_workspace(self, w: World):
        assert await ckpt(w, group_dir=w.group_b) == CheckpointResult(
            ok=True, empty=True
        )  # no workspace
        git(w.ws_a, "add", "-A", "--", ".", ":!.env")
        git(w.ws_a, "commit", "-q", "-m", "all in")
        git(w.ws_a, "update-ref", "refs/remotes/origin/main", "HEAD")  # now published
        os.unlink(os.path.join(w.ws_a, ".env"))
        assert await ckpt(w) == CheckpointResult(ok=True, empty=True)
        assert not os.path.exists(task_store(w))
        assert await restore(w) == RestoreResult(ok=True, restored=False, reason="none")

    async def test_restores_an_unborn_branch_with_staged_and_untracked_work(
        self, tmp_path: Path
    ):
        task_id = str(uuid.uuid4())
        group_a, group_b = tmp_path / "a", tmp_path / "b"
        group_a.mkdir()
        group_b.mkdir()
        p = await prepare_task_workspace(
            group_dir=str(group_a), task_id=task_id, repository_url=REPO
        )
        assert isinstance(p, WorkspaceReady)
        write(Path(p.path, "a.txt"), "a\n")
        write(Path(p.path, "b.txt"), "b\n")
        git(p.path, "add", "a.txt")
        w = World(task_id, str(tmp_path / "store"), str(group_a), str(group_b), p.path)
        assert saved(await ckpt(w))
        r = await restore(w)
        assert r.ok and r.restored and r.head is None
        assert git(ws_b(w), "status", "--porcelain=v1") == "A  a.txt\n?? b.txt"

    async def test_names_a_nested_repository_without_copying_it(self, w: World):
        nested = Path(w.ws_a, "vendor", "lib")
        nested.mkdir(parents=True)
        git(nested, "init", "-q")
        write(nested / "lib.txt", "nested work\n")
        saved(await ckpt(w))
        m = read_manifest(w)
        assert m["skipped_nested"] == ["vendor/lib/"]
        assert "vendor/lib/" not in [u["path"] for u in m["untracked"]]
        r = await restore(w)
        assert r.ok and r.restored
        assert not os.path.exists(os.path.join(ws_b(w), "vendor"))
        assert Path(ws_b(w), "staged-new.txt").read_text() == "staged\n"


class TestRestoreVerifiesContentNotAbbreviatedObjectNames:
    async def whole_tree(self, root: Path, many_objects: bool = False) -> World:
        """A whole-tree staged workspace with no commit, as captured on the measured
        node."""
        task_id = str(uuid.uuid4())
        group_a, group_b = root / "a", root / "b"
        group_a.mkdir()
        group_b.mkdir()
        p = await prepare_task_workspace(
            group_dir=str(group_a), task_id=task_id, repository_url=REPO
        )
        assert isinstance(p, WorkspaceReady)
        if many_objects:
            # enough loose objects that git abbreviates ids to 8 hex here and 7 in a
            # fresh repository
            names = []
            for i in range(17000):
                f = root / f"o{i}"
                f.write_text(f"object {i}\n")
                names.append(str(f))
            git(
                p.path,
                "hash-object",
                "-w",
                "--stdin-paths",
                input="\n".join(names).encode(),
            )
        tree = Path(p.path, "tree")
        tree.mkdir()
        for i in range(300):
            write(tree / f"f{i}.txt", f"file {i}\n" * 20)
        write(tree / "blob.bin", bytes([0, 1, 2, 255, 0, 9]))
        write(tree / "run.sh", "#!/bin/sh\n", 0o755)
        git(p.path, "add", "tree")
        return World(task_id, str(root / "store"), str(group_a), str(group_b), p.path)

    @staticmethod
    def rewrite_manifest(w: World, edit: Callable[[Path, dict[str, Any]], None]):
        d = Path(checkpoint_dir(w))
        mfile = d / "manifest.json"
        m = json.loads(mfile.read_text())
        edit(d, m)
        mfile.write_text(json.dumps(m, indent=2))

    @classmethod
    def as_legacy(cls, w: World, abbrev: int) -> None:
        """Rewrites a saved checkpoint as format 1 with abbreviated ids and fixed-up
        hashes."""

        def shorten(x: re.Match[str]) -> str:
            return f"index {x[1][:abbrev]}..{x[2][:abbrev]}"

        def edit(d: Path, m: dict[str, Any]) -> None:
            m["format"] = 1
            for f in m["files"]:
                if not f["name"].endswith(".patch"):
                    continue
                file = d / f["name"]
                text = re.sub(
                    # git keeps full ids on binary hunks, which cannot be applied
                    # otherwise
                    r"^index ([0-9a-f]+)\.\.([0-9a-f]+)(?=[^\n]*\n(?!GIT binary patch))",
                    shorten,
                    file.read_bytes().decode("latin1"),
                    flags=re.M,
                )
                file.write_bytes(text.encode("latin1"))
                f["bytes"] = file.stat().st_size
                f["sha256"] = hashlib.sha256(file.read_bytes()).hexdigest()

        cls.rewrite_manifest(w, edit)

    async def test_restores_a_head_null_checkpoint_with_longer_object_ids(
        self, tmp_path: Path
    ):
        w = await self.whole_tree(tmp_path, True)
        saved(await ckpt(w))
        patch = Path(checkpoint_dir(w), "staged.patch").read_bytes().decode("latin1")
        # stable, full-length ids
        assert re.search(r"^index 0{40}\.\.[0-9a-f]{40}", patch, re.M)
        r = await restore(w)
        assert r.ok and r.restored and r.head is None
        assert r.proof
        assert len(git(ws_b(w), "diff", "--cached", "--name-only").split("\n")) == 302
        assert snapshot(ws_b(w)) == snapshot(w.ws_a)

    async def test_still_restores_a_format_1_checkpoint_with_shorter_ids(
        self, tmp_path: Path
    ):
        # as_legacy writes 8-hex ids; the fresh restore repository abbreviates to 7.
        w = await self.whole_tree(tmp_path)
        assert (await ckpt(w)).ok
        self.as_legacy(w, 8)
        assert read_manifest(w)["format"] == 1
        r = await restore(w)
        assert r.ok and r.restored and r.head is None
        assert snapshot(ws_b(w)) == snapshot(w.ws_a)

    async def test_fails_closed_when_a_recorded_object_id_lies(self, tmp_path: Path):
        w = await self.whole_tree(tmp_path)
        assert (await ckpt(w)).ok

        def lie(d: Path, m: dict[str, Any]) -> None:
            f = next(x for x in m["files"] if x["name"] == "staged.patch")
            file = d / "staged.patch"

            def flip(x: re.Match[str]) -> str:
                return x[1] + ("0" if x[0].endswith("f") else "f")

            text = re.sub(
                r"^(index 0{40}\.\.)[0-9a-f]",
                flip,
                file.read_bytes().decode("latin1"),
                count=1,
                flags=re.M,
            )
            file.write_bytes(text.encode("latin1"))
            f["bytes"] = file.stat().st_size
            f["sha256"] = hashlib.sha256(file.read_bytes()).hexdigest()

        self.rewrite_manifest(w, lie)
        failed(await restore(w), "env_checkpoint_invalid")
        assert not os.path.exists(ws_b(w))

    @pytest.mark.parametrize("legacy", [False, True])
    async def test_no_already_present_after_a_one_byte_change(
        self, tmp_path: Path, legacy: bool
    ):
        w = await self.whole_tree(tmp_path)
        assert (await ckpt(w)).ok
        if legacy:
            self.as_legacy(w, 8)
        r = await restore(w)
        assert r.ok and r.restored
        r = await restore(w)
        assert r.ok and not r.restored and r.reason == "already_present"
        f = Path(ws_b(w), "tree", "f7.txt")
        f.write_text(f.read_text().replace("file 7", "file 8"))
        git(ws_b(w), "add", "tree/f7.txt")  # same names, one byte different
        failed(await restore(w), "env_checkpoint_conflict")
        git(ws_b(w), "reset", "-q", "--hard")

    async def test_no_already_present_after_a_mode_change_or_missing_file(
        self, tmp_path: Path
    ):
        w = await self.whole_tree(tmp_path)
        assert (await ckpt(w)).ok
        r = await restore(w)
        assert r.ok and r.restored
        os.chmod(os.path.join(ws_b(w), "tree", "run.sh"), 0o644)
        git(ws_b(w), "add", "tree/run.sh")
        failed(await restore(w), "env_checkpoint_conflict")
        git(ws_b(w), "rm", "-q", "-f", "tree/f1.txt")
        failed(await restore(w), "env_checkpoint_conflict")


class TestGitHubRepositorySpelledInAnotherCase:
    CONFIGURED = "https://github.com/org/repo.git"
    CANONICAL = "https://github.com/Org/Repo.git"

    @staticmethod
    def origins(ws: str) -> str:
        return git(ws, "config", "--get-all", "remote.origin.url")

    @pytest.mark.parametrize(
        ("origin", "task_url"),
        [
            ("https://github.com/org/repo.git", "https://github.com/Org/Repo.git"),
            ("https://github.com/Org/Repo.git", "https://github.com/org/repo.git"),
            ("https://github.com/ORG/REPO", "https://github.com/Org/Repo.git"),
        ],
        ids=["canonical-task-url", "configured-task-url", "origin-without-dot-git"],
    )
    async def test_saves_and_never_rewrites_origin(
        self, tmp_path: Path, origin: str, task_url: str
    ):
        w = await make_world(tmp_path, self.CONFIGURED)
        git(w.ws_a, "remote", "set-url", "origin", origin)
        saved(await ckpt(w, repository_url=task_url))
        assert self.origins(w.ws_a) == origin

    async def test_restores_a_checkpoint_stored_under_the_configured_spelling(
        self, tmp_path: Path
    ):
        w = await make_world(tmp_path, self.CONFIGURED)
        saved(await ckpt(w, repository_url=self.CONFIGURED))
        manifest = Path(checkpoint_dir(w), "manifest.json")
        assert json.loads(manifest.read_text())["repository_url"] == self.CONFIGURED
        r = await restore(w, repository_url=self.CANONICAL)
        assert r.ok and r.restored
        assert self.origins(ws_b(w)) == self.CANONICAL
        # the restored workspace, read under the other spelling: a no-op, origin
        # untouched
        r = await restore(w, repository_url=self.CONFIGURED)
        assert r.ok and r.reason == "already_present"
        assert self.origins(ws_b(w)) == self.CANONICAL
        assert json.loads(manifest.read_text())["repository_url"] == self.CONFIGURED

    async def test_restores_into_a_pristine_workspace_with_the_other_spelling(
        self, tmp_path: Path
    ):
        w = await make_world(tmp_path, self.CONFIGURED)
        saved(await ckpt(w, repository_url=self.CONFIGURED))
        p = await prepare_task_workspace(
            group_dir=w.group_b, task_id=w.task_id, repository_url=self.CONFIGURED
        )
        assert isinstance(p, WorkspaceReady)
        r = await restore(w, repository_url=self.CANONICAL)
        assert r.ok and r.restored

    async def test_still_refuses_another_repository_gitea_case_and_two_origins(
        self, tmp_path: Path
    ):
        w = await make_world(tmp_path / "one", self.CONFIGURED)
        git(w.ws_a, "remote", "set-url", "origin", "https://github.com/Org/Other.git")
        failed(await ckpt(w, repository_url=self.CONFIGURED), "env_checkpoint_invalid")
        git(w.ws_a, "remote", "set-url", "origin", self.CANONICAL)
        git(w.ws_a, "config", "--add", "remote.origin.url", self.CONFIGURED)
        failed(await ckpt(w, repository_url=self.CONFIGURED), "env_checkpoint_invalid")
        git(
            w.ws_a,
            "config",
            "--unset",
            "remote.origin.url",
            "^https://github.com/org/repo.git$",
        )
        saved(await ckpt(w, repository_url=self.CANONICAL))
        for repository_url in (
            "https://github.com/org/other.git",
            "https://github.com/org/repo.git/",
            "http://github.com/org/repo.git",
        ):
            failed(
                await restore(w, repository_url=repository_url),
                "env_checkpoint_invalid",
            )
        assert not os.path.exists(ws_b(w))

        g = await make_world(tmp_path / "two")
        gitea = "https://git.example.test/Org/Repo.git"
        failed(await ckpt(g, repository_url=gitea), "env_checkpoint_invalid")
        assert self.origins(g.ws_a) == REPO
        saved(await ckpt(g))
        failed(await restore(g, repository_url=gitea), "env_checkpoint_invalid")
        assert not os.path.exists(ws_b(g))


class TestUntrustedCheckpointBlocksTheResume:
    @pytest.fixture
    async def ready(self, w: World) -> tuple[World, CheckpointResult]:
        return w, saved(await ckpt(w))

    async def test_rejects_a_file_whose_hash_changed(self, ready):
        w, _ = ready
        d = checkpoint_dir(w)
        Path(d, "unstaged.patch").write_text("tampered\n")
        failed(await restore(w), "env_checkpoint_invalid")
        assert not os.path.exists(ws_b(w))
        assert os.path.exists(os.path.join(d, "manifest.json"))  # kept for forensics

    async def test_rejects_a_truncated_bundle_and_a_missing_file(self, ready):
        w, _ = ready
        bundle = Path(checkpoint_dir(w), "work.bundle")
        bundle.write_bytes(bundle.read_bytes()[:40])
        failed(await restore(w), "env_checkpoint_invalid")
        bundle.unlink()
        failed(await restore(w), "env_checkpoint_unavailable")
        assert not os.path.exists(ws_b(w))

    async def test_ignores_an_incomplete_write_but_requires_an_expected_one(
        self, ready
    ):
        w, c = ready
        # a half-written checkpoint of a crashed writer is hidden and never chosen
        os.mkdir(os.path.join(task_store(w), ".tmp-20990101000000-aaaaaaaaaaaa"), 0o700)
        os.mkdir(os.path.join(task_store(w), "20990101000000-bbbbbbbbbbbb"), 0o700)
        assert c.id and c.manifest_sha256
        r = await restore(w, expected=ExpectedCheckpoint(c.id, c.manifest_sha256))
        assert r.ok and r.restored
        shutil.rmtree(ws_b(w))
        r = await restore(
            w,
            expected=ExpectedCheckpoint("20990101000000-bbbbbbbbbbbb", "0" * 64),
        )
        failed(r, "env_checkpoint_unavailable")
        assert not os.path.exists(ws_b(w))

    async def test_requires_the_expected_manifest_digest(self, ready):
        w, c = ready
        assert c.id
        failed(
            await restore(w, expected=ExpectedCheckpoint(c.id, "f" * 64)),
            "env_checkpoint_invalid",
        )
        assert not os.path.exists(ws_b(w))

    async def test_fails_closed_when_the_expected_checkpoint_is_not_in_the_store(
        self, w: World
    ):
        missing = ExpectedCheckpoint("20260101000000-aaaaaaaaaaaa", "a" * 64)
        failed(await restore(w, expected=missing), "env_checkpoint_unavailable")
        assert not os.path.exists(ws_b(w))

    async def test_refuses_another_node(self, ready):
        w, _ = ready
        r = await restore(w, node_id="node-b")
        failed(r, "env_checkpoint_unavailable")
        assert r.error and "no proven transport" in r.error
        assert not os.path.exists(ws_b(w))

    async def test_refuses_another_repository_and_another_task(self, ready):
        w, _ = ready
        failed(
            await restore(w, repository_url="https://git.example.test/org/other.git"),
            "env_checkpoint_invalid",
        )
        # the same bytes filed under a different task id are not that task's checkpoint
        other = str(uuid.uuid4())
        os.mkdir(os.path.join(w.store, other), 0o700)
        subprocess.run(
            [
                "cp",
                "-a",
                checkpoint_dir(w),
                os.path.join(w.store, other, os.path.basename(checkpoint_dir(w))),
            ],
            check=True,
        )
        failed(await restore(w, task_id=other), "env_checkpoint_invalid")
        failed(await restore(w, task_id="../escape"), "env_checkpoint_invalid")
        r = await restore(
            w, repository_url="https://user:pw@git.example.test/org/repo.git"
        )
        assert not r.ok

    async def test_refuses_a_store_open_to_others_or_replaced_by_a_symlink(self, ready):
        w, _ = ready
        os.chmod(w.store, 0o755)
        failed(await restore(w), "env_checkpoint_invalid")
        os.chmod(w.store, 0o700)
        os.chmod(task_store(w), 0o755)
        failed(await restore(w), "env_checkpoint_invalid")
        os.chmod(task_store(w), 0o700)
        moved = f"{task_store(w)}-real"
        os.rename(task_store(w), moved)
        os.symlink(moved, task_store(w))
        failed(await restore(w), "env_checkpoint_invalid")
        assert not os.path.exists(ws_b(w))

    async def test_rejects_a_manifest_pointing_outside_or_at_an_unsafe_path(
        self, ready
    ):
        w, _ = ready
        mfile = Path(checkpoint_dir(w), "manifest.json")
        m = json.loads(mfile.read_text())
        m["untracked"][0]["path"] = "../../escape.txt"
        mfile.write_text(json.dumps(m))
        failed(await restore(w), "env_checkpoint_invalid")
        m2 = json.loads(mfile.read_text())
        m2["untracked"][0]["path"] = "ok.txt"
        m2["files"][0]["name"] = "../../etc/passwd"
        mfile.write_text(json.dumps(m2))
        failed(await restore(w), "env_checkpoint_invalid")
        assert not os.path.exists(ws_b(w))
        assert not os.path.exists(os.path.join(w.store, "..", "escape.txt"))

    async def test_never_replaces_different_work_in_the_destination(self, ready):
        w, _ = ready
        p = await prepare_task_workspace(
            group_dir=w.group_b, task_id=w.task_id, repository_url=REPO
        )
        assert isinstance(p, WorkspaceReady)
        write(Path(p.path, "other-work.txt"), "mine\n")
        before = snapshot(p.path, False)
        failed(await restore(w), "env_checkpoint_conflict")
        assert snapshot(p.path, False) == before

    async def test_a_destination_on_another_branch_is_a_conflict(self, ready):
        w, _ = ready
        p = await prepare_task_workspace(
            group_dir=w.group_b, task_id=w.task_id, repository_url=REPO
        )
        assert isinstance(p, WorkspaceReady)
        git(p.path, "symbolic-ref", "HEAD", "refs/heads/main")
        failed(await restore(w), "env_checkpoint_conflict")
        assert git(p.path, "symbolic-ref", "HEAD") == "refs/heads/main"

    async def test_is_idempotent_and_swaps_in_over_a_pristine_bootstrap(self, ready):
        w, _ = ready
        p = await prepare_task_workspace(
            group_dir=w.group_b, task_id=w.task_id, repository_url=REPO
        )
        assert isinstance(p, WorkspaceReady)
        r = await restore(w)
        assert r.ok and r.restored
        snap = snapshot(p.path, False)
        noop = await restore(w)
        assert noop.ok and not noop.restored and noop.reason == "already_present"
        assert noop.proof and len(noop.proof.manifest_sha256) == 64
        assert snapshot(p.path, False) == snap
        assert [
            n for n in os.listdir(os.path.dirname(p.path)) if n.startswith(".")
        ] == []

    async def _leftover(self, w: World, at: str) -> str:
        """Restore once into B, then make B a clean checkout at `at` (published: no local commit)."""
        r = await restore(w)
        assert r.ok and r.restored
        ws = ws_b(w)
        target = git(ws, "rev-parse", "HEAD" if at == "head" else "HEAD~2")
        git(ws, "reset", "-q", "--hard", target)
        git(ws, "clean", "-qfdx")
        git(ws, "update-ref", "refs/remotes/origin/main", target)
        Path(ws, ".git", "leftover-marker").write_text("old\n")
        return ws

    @pytest.mark.parametrize("at", ["head", "base"])
    async def test_replaces_a_clean_leftover_workspace(self, ready, at: str):
        w, _ = ready
        head_a = git(w.ws_a, "rev-parse", "HEAD")
        before = snapshot(w.ws_a)
        ws = await self._leftover(w, at)
        r = await restore(w)
        assert r.ok and r.restored and r.head == head_a
        assert git(ws, "rev-parse", "HEAD") == head_a
        assert not os.path.exists(os.path.join(ws, ".git", "leftover-marker"))
        assert snapshot(ws) == {
            k: v for k, v in before.items() if k not in ("ignored.log", ".env")
        }
        assert [n for n in os.listdir(os.path.dirname(ws)) if n.startswith(".")] == []

    @pytest.mark.parametrize(
        "case",
        [
            "local-commit",
            "staged",
            "unstaged",
            "untracked",
            "stash",
            "another-branch",
            "not-ancestor",
        ],
    )
    async def test_keeps_a_leftover_with_real_work(self, ready, case: str):
        w, _ = ready
        ws = await self._leftover(w, "base")
        mine = Path(ws, "mine.txt")
        if case == "local-commit":
            write(mine, "m\n")
            git(ws, "add", "mine.txt")
            git(ws, "commit", "-q", "-m", "mine")
        elif case == "staged":
            write(mine, "m\n")
            git(ws, "add", "mine.txt")
        elif case == "unstaged":
            write(Path(ws, "base.txt"), "edited\n")
        elif case == "untracked":
            write(mine, "m\n")
        elif case == "stash":
            write(Path(ws, "base.txt"), "edited\n")
            git(ws, "stash", "-q")
        elif case == "another-branch":
            git(ws, "symbolic-ref", "HEAD", "refs/heads/main")
        else:
            write(mine, "m\n")
            git(ws, "add", "mine.txt")
            git(ws, "commit", "-q", "-m", "elsewhere")
            git(ws, "update-ref", "refs/remotes/origin/main", "HEAD")
        before = snapshot(ws, False)
        failed(await restore(w), "env_checkpoint_conflict")
        assert snapshot(ws, False) == before
        assert [n for n in os.listdir(os.path.dirname(ws)) if n.startswith(".")] == []

    async def test_puts_the_old_workspace_back_when_the_swap_fails(
        self, ready, monkeypatch: pytest.MonkeyPatch
    ):
        w, _ = ready
        ws = await self._leftover(w, "base")
        before = snapshot(ws, False)
        real_rename = os.rename

        def rename(src: Any, dst: Any) -> None:
            if str(src).startswith(os.path.join(os.path.dirname(ws), ".tmp-restore-")):
                raise OSError("swap failed")
            real_rename(src, dst)

        monkeypatch.setattr(checkpoint_mod.os, "rename", rename)
        assert not (await restore(w)).ok
        monkeypatch.undo()
        assert snapshot(ws, False) == before
        assert [n for n in os.listdir(os.path.dirname(ws)) if n.startswith(".")] == []

    @pytest.mark.parametrize(
        ("rel", "body"),
        [
            ("src/deep/new.ts", "export const x = 2;\n"),
            ("tracked.txt", "one\ntwo\nOTHER edit\n"),
            ("staged-new.txt", "stagEd\n"),
        ],
        ids=["untracked-file", "unstaged-edit", "staged-only-file"],
    )
    async def test_same_paths_with_different_contents_are_not_present(
        self, ready, rel: str, body: str
    ):
        w, _ = ready
        r = await restore(w)
        assert r.ok and r.restored
        write(Path(ws_b(w), rel), body)
        snap = snapshot(ws_b(w), False)
        failed(await restore(w), "env_checkpoint_conflict")
        assert snapshot(ws_b(w), False) == snap  # the diverging work is kept


class TestLeasesConcurrencyAndLimits:
    async def test_blocks_while_held_and_takes_over_an_expired_lease(self, w: World):
        os.makedirs(w.store, mode=0o700, exist_ok=True)
        os.makedirs(task_store(w), mode=0o700)
        lease = os.path.join(task_store(w), ".lease")

        def body(expires_at: float) -> str:
            return json.dumps({"owner": "x", "nonce": "n", "expires_at": expires_at})

        write(lease, body(now_ms() + 60_000), 0o600)
        failed(await ckpt(w), "env_checkpoint_busy")
        failed(await restore(w), "env_checkpoint_busy")
        write(lease, body(now_ms() - 1))
        r = await ckpt(w)
        assert r.ok and not r.empty
        assert not os.path.exists(lease)  # released
        write(lease, "not json")  # unreadable: fail closed, never taken over
        failed(await restore(w), "env_checkpoint_busy")

    async def test_serialises_concurrent_checkpoints_and_restores(self, w: World):
        results = await asyncio.gather(
            ckpt(w, attempt=1), ckpt(w, attempt=2), ckpt(w, attempt=3)
        )
        for r in results:
            assert r.ok or r.reason == "env_checkpoint_busy"
        assert any(r.ok for r in results)
        assert [n for n in os.listdir(task_store(w)) if n.startswith(".tmp-")] == []
        both = await asyncio.gather(restore(w), restore(w))
        assert any(r.ok and r.restored for r in both)
        for r in both:
            assert r.ok or r.reason == "env_checkpoint_busy"
        assert git(ws_b(w), "rev-parse", "HEAD") == git(w.ws_a, "rev-parse", "HEAD")

    async def test_exactly_one_of_three_racers_takes_over_an_expired_lease(
        self, w: World
    ):
        os.makedirs(w.store, mode=0o700, exist_ok=True)
        d = task_store(w)
        os.makedirs(d, mode=0o700)
        lease = os.path.join(d, ".lease")
        stale = json.dumps({"owner": "x", "nonce": "n", "expires_at": now_ms() - 1})
        write(lease, stale, 0o600)
        # All three read the expired lease, then are released one by one.
        opened = [asyncio.Event() for _ in range(3)]
        arrived = [asyncio.Event() for _ in range(3)]

        async def racer(i: int):
            async def gate() -> None:
                arrived[i].set()
                await opened[i].wait()

            try:
                return True, await acquire_lease(d, f"racer-{i}", now_ms, 60_000, gate)
            except CheckpointError as err:
                return False, err.reason

        racers = [asyncio.create_task(racer(i)) for i in range(3)]
        await asyncio.gather(*(a.wait() for a in arrived))
        outcomes = []
        for i in range(3):
            opened[i].set()
            outcomes.append(await racers[i])
            # a late taker never moves the live lease aside
            assert os.path.exists(lease)
            # a newcomer in between finds the slot taken
            failed(await restore(w), "env_checkpoint_busy")
        assert [o[0] for o in outcomes] == [True, False, False]
        assert [o[1] for o in outcomes[1:]] == [
            "env_checkpoint_busy",
            "env_checkpoint_busy",
        ]
        assert json.loads(Path(lease).read_text())["owner"] == "racer-0"
        release = outcomes[0][1]
        assert callable(release)
        await release()
        assert not os.path.exists(lease)
        assert [n for n in os.listdir(d) if n.startswith(".lease")] == []

    async def test_takes_over_an_expired_lease_whose_taker_died_mid_takeover(
        self, w: World
    ):
        d = task_store(w)
        os.makedirs(d, mode=0o700)
        stale = json.dumps({"owner": "x", "nonce": "n", "expires_at": now_ms() - 2})
        write(os.path.join(d, ".lease"), stale, 0o600)
        # The dead taker's token: created, never removed, now expired itself.
        token = f".lease-takeover-{hashlib.sha256(stale.encode()).hexdigest()[:16]}"
        dead = json.dumps({"owner": "dead", "nonce": "d", "expires_at": now_ms() - 1})
        live = json.dumps({"owner": "y", "nonce": "l", "expires_at": now_ms() + 60_000})
        # A token whose taker is still live keeps others out.
        write(os.path.join(d, token), live, 0o600)
        with pytest.raises(CheckpointError) as info:
            await acquire_lease(d, "z", now_ms, 60_000)
        assert info.value.reason == "env_checkpoint_busy"
        write(os.path.join(d, token), dead, 0o600)
        release = await acquire_lease(d, "z", now_ms, 60_000)
        assert json.loads(Path(d, ".lease").read_text())["owner"] == "z"
        await release()
        assert [n for n in os.listdir(d) if n.startswith(".lease")] == []

    async def test_a_git_step_past_its_time_limit_is_a_limit(self, w: World):
        async def timed_out(args: list[str], cwd: str, ceiling: str) -> str:
            if args[0] == "bundle":
                raise GitError("git timed out")
            return await default_git(args, cwd, ceiling)

        failed(await ckpt(w, git=timed_out), "env_checkpoint_limit")
        assert os.listdir(task_store(w)) == []

    async def test_gives_the_patch_steps_the_specs_30s_git_limit(
        self, w: World, monkeypatch: pytest.MonkeyPatch
    ):
        assert GIT_STEP_TIMEOUT_S == 30
        seen: list[float] = []
        real = checkpoint_mod._git_raw

        async def spy(args, cwd, ceiling, timeout_s=GIT_STEP_TIMEOUT_S):
            seen.append(timeout_s)
            return await real(args, cwd, ceiling, timeout_s)

        monkeypatch.setattr(checkpoint_mod, "_git_raw", spy)
        saved(await ckpt(w))
        assert seen == [GIT_STEP_TIMEOUT_S, GIT_STEP_TIMEOUT_S]

    async def test_a_patch_step_past_its_time_limit_is_a_limit(
        self, w: World, monkeypatch: pytest.MonkeyPatch
    ):
        calls: list[list[str]] = []

        async def kill(args, cwd, ceiling, timeout_s=GIT_STEP_TIMEOUT_S):
            calls.append(args)
            raise GitError("git timed out")

        monkeypatch.setattr(checkpoint_mod, "_git_raw", kill)
        failed(await ckpt(w), "env_checkpoint_limit")
        assert calls
        assert os.listdir(task_store(w)) == []

    async def test_a_restore_time_patch_comparison_past_its_limit_is_a_limit(
        self, w: World, monkeypatch: pytest.MonkeyPatch
    ):
        saved(await ckpt(w))

        async def kill(args, cwd, ceiling, timeout_s=GIT_STEP_TIMEOUT_S):
            raise GitError("git timed out")

        monkeypatch.setattr(checkpoint_mod, "_git_raw", kill)
        failed(await restore(w), "env_checkpoint_limit")
        assert not os.path.exists(ws_b(w))

    async def test_keeps_the_newest_three_checkpoints_and_only_that_tasks(
        self, w: World
    ):
        other = str(uuid.uuid4())
        os.makedirs(w.store, mode=0o700, exist_ok=True)
        os.makedirs(os.path.join(w.store, other), mode=0o700)
        write(os.path.join(w.store, other, "sentinel"), "x")
        t = 1_793_232_000_000.0  # 2026-10-29T00:00:00Z

        def clock() -> float:
            nonlocal t
            t += 1000
            return t

        for i in range(1, 6):
            write(os.path.join(w.ws_a, "untracked-grow.txt"), f"v{i}\n")
            saved(await ckpt(w, attempt=i, now=clock))
        assert len(checkpoint_ids(w)) == 3
        assert os.path.exists(os.path.join(w.store, other, "sentinel"))

    async def test_refuses_work_over_the_size_limit_leaving_nothing_partial(
        self, w: World
    ):
        failed(await ckpt(w, max_bytes=100), "env_checkpoint_limit")
        assert [n for n in os.listdir(task_store(w)) if n != ".lease"] == []

    async def test_refuses_another_branch_origin_or_an_absolute_symlink(self, w: World):
        git(
            w.ws_a,
            "remote",
            "set-url",
            "origin",
            "https://git.example.test/org/other.git",
        )
        failed(await ckpt(w), "env_checkpoint_invalid")
        git(w.ws_a, "remote", "set-url", "origin", REPO)
        git(w.ws_a, "symbolic-ref", "HEAD", "refs/heads/elsewhere")
        failed(await ckpt(w), "env_checkpoint_invalid")
        git(w.ws_a, "symbolic-ref", "HEAD", f"refs/heads/argus/task-{w.task_id[:8]}")
        os.symlink("/etc/passwd", os.path.join(w.ws_a, "abs-link"))
        failed(await ckpt(w), "env_checkpoint_invalid")
        assert checkpoint_ids(w) == []


class TestConfidentiality:
    async def test_keeps_secrets_out_lists_names_only_and_uses_private_modes(
        self, w: World
    ):
        write(os.path.join(w.ws_a, "tracked.txt"), "one\ntwo\nunstaged\n")
        saved(await ckpt(w))
        d = checkpoint_dir(w)
        for name in os.listdir(d):
            assert b"super-secret-value" not in Path(d, name).read_bytes()
            assert os.stat(os.path.join(d, name)).st_mode & 0o077 == 0
        assert os.stat(d).st_mode & 0o077 == 0
        assert os.stat(task_store(w)).st_mode & 0o077 == 0
        m = read_manifest(w)
        assert m["skipped_sensitive"] == [".env"]
        assert "super-secret-value" not in json.dumps(m)
        await restore(w)
        assert not os.path.exists(os.path.join(ws_b(w), ".env"))
        # the store holds no credential and sits outside every instance directory
        assert os.path.relpath(w.store, w.group_a).startswith("..")
        assert TASK_WORKSPACES_DIR not in w.store

    async def test_excludes_every_listed_name_at_any_depth(self, w: World):
        names = [
            ".env.local",
            "cert.pem",
            "server.key",
            "id_ed25519",
            ".netrc",
            ".git-credentials",
            "auth.json",
            "credentials.yml",
            ".credentials.json",
            ".ssh/config",
            ".aws/config",
            ".gnupg/pubring.kbx",
            ".config/gh/hosts.yml",
            ".docker/config.json",
            "secrets/token.txt",
            "sub/dir/.env",
            "sub/secrets/b.txt",
            "sub/id_rsa",
        ]

        def at(rel: str, text: str) -> None:
            p = Path(w.ws_a, rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

        # A third tracked and changed, a third staged new, a third untracked.
        tracked = [n for i, n in enumerate(names) if i % 3 == 0]
        for rel in tracked:
            at(rel, "placeholder\n")
        git(w.ws_a, "add", "-f", *tracked)
        git(w.ws_a, "commit", "-q", "-m", "placeholders")
        for i, rel in enumerate(names):
            at(rel, f"canary-{i}\n")
        git(w.ws_a, "add", "-f", *[n for i, n in enumerate(names) if i % 3 == 1])
        saved(await ckpt(w))
        d = checkpoint_dir(w)
        for name in os.listdir(d):
            if name != "work.bundle":
                assert b"canary-" not in Path(d, name).read_bytes(), name
        m = read_manifest(w)
        assert set(names) <= set(m["skipped_sensitive"])
        # Committed names travel in the bundle (spec 3.8) and are reported by name.
        assert m["sensitive_in_commits"] == sorted(tracked)


class TestWorkerGitConfigNeverRunsOnTheHost:
    @staticmethod
    def marker(w: World) -> str:
        return os.path.join(w.store, "..", "host-ran-it")

    async def test_refuses_a_filter_program_worktree_or_redirect(self, w: World):
        marker = self.marker(w)
        write(os.path.join(w.ws_a, ".gitattributes"), "* filter=x\n")
        hostile = [
            ("filter.x.clean", f"sh -c 'touch {marker}; cat'"),
            ("filter.x.process", f"sh -c 'touch {marker}'"),
            ("gpg.program", f"sh -c 'touch {marker}'"),
            ("core.hooksPath", "/tmp/untrusted-hooks"),
            ("log.showSignature", "true"),
            ("core.worktree", "/etc"),
            ("core.pager", f"sh -c 'touch {marker}'"),
            ("include.path", "/etc/gitconfig"),
            ("extensions.worktreeConfig", "true"),
            ("remote.origin.promisor", "true"),
        ]
        for key, value in hostile:
            git(w.ws_a, "config", key, value)
            r = await ckpt(w)
            failed(r, "env_checkpoint_invalid")
            assert r.error and re.sub(r"\.[^.]*$", "", key.lower()) in r.error, key
            git(w.ws_a, "config", "--unset-all", key)
        git(w.ws_a, "config", "core.hooksPath", WORKER_GIT_HOOKS_PATH)
        assert not os.path.exists(marker)
        for redirect in ("commondir", "objects/info/alternates"):
            target = Path(w.ws_a, ".git", redirect)
            write(target, "/elsewhere\n")
            failed(await ckpt(w), "env_checkpoint_invalid")
            target.unlink()
        assert not os.path.exists(task_store(w)) or os.listdir(task_store(w)) == []
        # ordinary settings a worker makes are accepted
        git(w.ws_a, "config", "user.email", "worker@example.invalid")
        git(w.ws_a, "config", "pull.rebase", "true")
        git(w.ws_a, "config", "branch.main.remote", "origin")
        saved(await ckpt(w))
        assert re.fullmatch(r"[0-9a-f]{40}", git(w.ws_a, "rev-parse", "HEAD"))

    async def test_refuses_to_inspect_a_destination_whose_config_runs_a_program(
        self, w: World
    ):
        saved(await ckpt(w))
        p = await prepare_task_workspace(
            group_dir=w.group_b, task_id=w.task_id, repository_url=REPO
        )
        assert isinstance(p, WorkspaceReady)
        # A tracked file with a change: inspecting it runs the clean filter.
        write(os.path.join(p.path, ".gitattributes"), "* filter=x\n")
        write(os.path.join(p.path, "a.txt"), "one\n")
        git(p.path, "add", ".")
        git(p.path, "commit", "-q", "-m", "local")
        write(os.path.join(p.path, "a.txt"), "two\n")
        git(
            p.path,
            "config",
            "filter.x.clean",
            f"sh -c 'touch {self.marker(w)}; cat'",
        )
        before = snapshot(p.path, False)
        r = await restore(w)
        assert not os.path.exists(self.marker(w))
        failed(r, "env_checkpoint_invalid")
        assert snapshot(p.path, False) == before


def remote_of(w: World) -> str:
    return os.path.normpath(os.path.join(w.store, "..", "remote.git"))


def branch_of(w: World) -> str:
    return f"argus/task-{w.task_id[:8]}"


def push(w: World) -> str:
    """Commit whatever the workspace holds and push it to a bare remote standing in for
    origin."""
    git(w.ws_a, "add", "-A")
    git(w.ws_a, "commit", "-q", "--allow-empty", "-m", "publish")
    remote = remote_of(w)
    if not os.path.exists(remote):
        git(os.path.dirname(remote), "init", "-q", "--bare", remote)
    git(w.ws_a, "push", "-q", "-f", remote, f"HEAD:refs/heads/{branch_of(w)}")
    # what a push records
    git(w.ws_a, "update-ref", f"refs/remotes/origin/{branch_of(w)}", "HEAD")
    # what the forge reports
    return git(remote, "rev-parse", f"refs/heads/{branch_of(w)}")


def publish(w: World) -> str:
    """Attempt 2 publishes all of the world's work (the secret is never committed)."""
    os.unlink(os.path.join(w.ws_a, ".env"))
    return push(w)


def proof(w: World, _sha: str, **over: Any) -> PublicationProof:
    return replace(
        PublicationProof(
            repository_url=REPO,
            task_id=w.task_id,
            branch=branch_of(w),
            node_id=NODE,
            sha=_sha,
        ),
        **over,
    )


def supersede(w: World, published: PublicationProof | None, **over: Any):
    kw: dict[str, Any] = {
        "group_dir": w.group_a,
        "store_root": w.store,
        "task_id": w.task_id,
        "attempt": 2,
        "repository_url": REPO,
        "published": published,
        "node_id": NODE,
    }
    return supersede_checkpoints(**{**kw, **over})


def ids(w: World) -> list[str]:
    return checkpoint_ids(w)


def retained_like(s: Any, expected: list[tuple[str, str]]) -> None:
    """`s.retained` names exactly these ids, each with a reason matching its regex."""
    assert s.ok, s
    assert [r.id for r in s.retained] == [i for i, _ in expected], s
    for r, (_, pattern) in zip(s.retained, expected, strict=True):
        assert re.search(pattern, r.reason), r


async def single(root: Path, change: Callable[[str], None]) -> World:
    """A world whose earlier work is all published, then `change` made and
    checkpointed."""
    w = await make_world(root)
    publish(w)
    change(w.ws_a)
    saved(await ckpt(w))
    return w


def join(ws: str, *parts: str) -> str:
    return os.path.join(ws, *parts)


def change_staged(ws: str) -> None:
    write(join(ws, "new.txt"), "staged\n")
    git(ws, "add", "new.txt")


def change_unstaged(ws: str) -> None:
    write(join(ws, "tracked.txt"), "unstaged\n")


def change_staged_then_edited(ws: str) -> None:
    write(join(ws, "tracked.txt"), "staged\n")
    git(ws, "add", "tracked.txt")
    write(join(ws, "tracked.txt"), "worktree\n")


def change_binary(ws: str) -> None:
    write(join(ws, "blob.bin"), bytes([0, 9, 9, 255]))
    git(ws, "add", "blob.bin")


def change_link(ws: str) -> None:
    os.unlink(join(ws, "link.ts"))
    os.symlink("run.sh", join(ws, "link.ts"))


def instead_link(ws: str) -> None:
    os.unlink(join(ws, "link.ts"))
    os.symlink("base.txt", join(ws, "link.ts"))


UNCOVERED_CASES = [
    pytest.param(
        change_staged,
        lambda ws: write(join(ws, "new.txt"), "published instead\n"),
        id="staged",
    ),
    pytest.param(
        change_unstaged,
        lambda ws: write(join(ws, "tracked.txt"), "published instead\n"),
        id="unstaged",
    ),
    pytest.param(
        change_staged_then_edited,
        lambda ws: write(join(ws, "tracked.txt"), "worktree\n"),
        id="staged-then-edited-again",
    ),
    pytest.param(
        lambda ws: write(join(ws, "notes.txt"), "never published\n"),
        lambda ws: os.unlink(join(ws, "notes.txt")),
        id="untracked",
    ),
    pytest.param(
        change_binary,
        lambda ws: write(join(ws, "blob.bin"), bytes([0, 9, 8, 255])),
        id="binary",
    ),
    pytest.param(
        lambda ws: os.chmod(join(ws, "run.sh"), 0o644),
        lambda ws: os.chmod(join(ws, "run.sh"), 0o755),
        id="executable-bit",
    ),
    pytest.param(change_link, instead_link, id="symlink-target"),
]


class TestSupersessionByPublishedWork:
    async def test_a_published_checkpoint_no_longer_blocks_a_later_attempt(
        self, w: World
    ):
        id_ = saved(await ckpt(w, attempt=1)).id
        sha = publish(w)
        assert await ckpt(w, attempt=2) == CheckpointResult(ok=True, empty=True)
        assert ids(w) == [id_]  # a clean save supersedes nothing by itself
        before = snapshot(w.ws_a, False)
        s = await supersede(w, proof(w, sha))
        assert s == SupersedeResult(ok=True, superseded=[id_], retained=[])
        assert snapshot(w.ws_a, False) == before  # the workspace is never touched
        assert os.listdir(task_store(w)) == []  # no tombstone, no lease left behind
        none = RestoreResult(ok=True, restored=False, reason="none")
        assert await restore(w, group_dir=w.group_a, attempt=3) == none
        assert await restore(w, attempt=3) == none
        # Replay finds nothing left to do.
        assert await supersede(w, proof(w, sha)) == SupersedeResult(ok=True)

    async def test_supersedes_nothing_without_a_proof(self, w: World):
        saved(await ckpt(w))
        publish(w)
        assert await ckpt(w, attempt=2) == CheckpointResult(ok=True, empty=True)
        failed(await supersede(w, None), "env_checkpoint_unavailable")
        assert len(ids(w)) == 1
        failed(
            await restore(w, group_dir=w.group_a, attempt=3),
            "env_checkpoint_conflict",
        )

    async def test_refuses_a_proof_for_another_task_repo_branch_node_or_sha(
        self, w: World
    ):
        saved(await ckpt(w))
        sha = publish(w)
        other = str(uuid.uuid4())
        other_repo = "https://git.example.test/org/other.git"
        for bad in (
            {"task_id": other},
            {"repository_url": other_repo},
            {"branch": f"argus/task-{other[:8]}"},
            {"node_id": "node-b"},
            {"sha": sha[:12]},
            {"sha": sha.upper()},
        ):
            failed(await supersede(w, proof(w, sha, **bad)), "env_checkpoint_invalid")
        # Matching options for another repository: the workspace identity check
        # refuses them.
        failed(
            await supersede(
                w, proof(w, sha, repository_url=other_repo), repository_url=other_repo
            ),
            "env_checkpoint_invalid",
        )
        assert len(ids(w)) == 1

    async def test_removes_nothing_unless_the_workspace_is_clean_at_the_proof(
        self, w: World
    ):
        saved(await ckpt(w))
        sha = publish(w)
        base = git(w.ws_a, "rev-parse", "refs/remotes/origin/main")
        failed(await supersede(w, proof(w, base)), "env_checkpoint_conflict")
        write(join(w.ws_a, "later.txt"), "later\n")  # untracked
        failed(await supersede(w, proof(w, sha)), "env_checkpoint_conflict")
        os.unlink(join(w.ws_a, "later.txt"))
        write(join(w.ws_a, "tracked.txt"), "dirty\n")  # unstaged
        failed(await supersede(w, proof(w, sha)), "env_checkpoint_conflict")
        git(w.ws_a, "add", "tracked.txt")  # staged
        failed(await supersede(w, proof(w, sha)), "env_checkpoint_conflict")
        git(w.ws_a, "commit", "-q", "-m", "local")  # committed, not pushed
        failed(await supersede(w, proof(w, sha)), "env_checkpoint_conflict")
        assert len(ids(w)) == 1

    async def test_retains_a_checkpoint_whose_commits_the_proof_lacks(self, w: World):
        id_ = saved(await ckpt(w)).id
        git(w.ws_a, "reset", "-q", "--hard", "refs/remotes/origin/main")
        git(w.ws_a, "clean", "-q", "-fdx")
        write(join(w.ws_a, "other.txt"), "a different line of work\n")
        s = await supersede(w, proof(w, push(w)))
        assert s.superseded == []
        retained_like(s, [(id_, r"is not in the published commit")])

    @pytest.mark.parametrize(("change", "instead"), UNCOVERED_CASES)
    async def test_retains_work_the_published_commit_does_not_hold(
        self,
        tmp_path: Path,
        change: Callable[[str], None],
        instead: Callable[[str], None],
    ):
        w = await single(tmp_path, change)
        [id_] = ids(w)
        instead(w.ws_a)
        s = await supersede(w, proof(w, push(w)))
        assert s.superseded == []
        retained_like(s, [(id_, r"differs from the published commit")])
        assert ids(w) == [id_]

    async def test_supersedes_staged_unstaged_untracked_deletions_and_modes(
        self, tmp_path: Path
    ):
        def change(ws: str) -> None:
            git(ws, "rm", "-q", "tracked.txt")  # staged deletion
            os.unlink(join(ws, "base.txt"))  # unstaged deletion
            write(join(ws, "blob.bin"), bytes([7, 0, 7, 255]))
            git(ws, "add", "blob.bin")  # staged binary
            write(join(ws, "staged-new.txt"), "edited later\n")  # unstaged
            write(join(ws, "fresh.bin"), bytes([0, 0, 1]))  # untracked binary
            os.symlink("fresh.bin", join(ws, "fresh.link"))  # untracked symlink
            os.chmod(join(ws, "run.sh"), 0o644)  # mode only

        w = await single(tmp_path, change)
        [id_] = ids(w)
        s = await supersede(w, proof(w, push(w)))
        assert s == SupersedeResult(ok=True, superseded=[id_], retained=[])
        assert ids(w) == []

    async def test_retains_a_checkpoint_holding_a_stash(self, tmp_path: Path):
        def change(ws: str) -> None:
            write(join(ws, "tracked.txt"), "stashed\n")
            git(ws, "stash", "-q")

        w = await single(tmp_path, change)
        [id_] = ids(w)
        git(w.ws_a, "stash", "drop", "-q")
        s = await supersede(w, proof(w, push(w)))
        assert s.superseded == []
        retained_like(s, [(id_, r"refs/stash")])

    async def test_judges_each_checkpoint_on_its_own(self, w: World):
        t0 = now_ms()
        covered = saved(await ckpt(w, now=lambda: t0)).id
        foreign = saved(await ckpt(w, node_id="node-b", now=lambda: t0 + 1000)).id
        sha = publish(w)
        # A concurrent writer's newer checkpoint holds work published nowhere.
        write(join(w.ws_a, "newer.txt"), "newer\n")
        newer = saved(await ckpt(w, attempt=3, now=lambda: t0 + 2000)).id
        os.unlink(join(w.ws_a, "newer.txt"))
        s = await supersede(w, proof(w, sha))
        assert s.superseded == [covered]
        retained_like(
            s,
            [(foreign, r"^env_checkpoint_unavailable: "), (newer, r"newer\.txt")],
        )
        # A tampered manifest is unverifiable, so it stays too.
        m = Path(task_store(w), newer, "manifest.json")
        m.write_text(m.read_text().replace(REPO, "https://git.example.test/x.git"))
        s = await supersede(w, proof(w, sha))
        assert s.superseded == []
        retained_like(
            s,
            [
                (foreign, r"^env_checkpoint_unavailable: "),
                (newer, r"^env_checkpoint_invalid: "),
            ],
        )

    async def test_blocks_while_another_holder_has_the_lease(self, w: World):
        id_ = saved(await ckpt(w)).id
        sha = publish(w)
        lease = join(task_store(w), ".lease")

        def body(expires_at: float) -> str:
            return json.dumps({"owner": "x", "nonce": "n", "expires_at": expires_at})

        write(lease, body(now_ms() + 60_000), 0o600)
        failed(await supersede(w, proof(w, sha)), "env_checkpoint_busy")
        assert ids(w) == [id_]
        write(lease, body(now_ms() - 1))
        s = await supersede(w, proof(w, sha))
        assert s == SupersedeResult(ok=True, superseded=[id_], retained=[])
        assert os.listdir(task_store(w)) == []

    async def test_finishes_a_removal_interrupted_after_its_rename(self, w: World):
        id_ = saved(await ckpt(w)).id
        sha = publish(w)
        os.rename(join(task_store(w), id_), join(task_store(w), f".superseded-{id_}"))
        r = await restore(w, group_dir=w.group_a, attempt=3)
        assert r.reason == "none"
        assert await supersede(w, proof(w, sha)) == SupersedeResult(ok=True)
        assert os.listdir(task_store(w)) == []


class TestCheckpointReferences:
    def test_round_trips_and_rejects_anything_else(self):
        id_ = "20261029125500-0123456789ab"
        sha = "c" * 64
        assert parse_checkpoint_ref(checkpoint_ref(id_, sha)) == ExpectedCheckpoint(
            id=id_, sha256=sha
        )
        for bad in (
            "",
            None,
            "/workspace/x",
            f"checkpoint:../x:{sha}",
            f"checkpoint:{id_}:zz",
        ):
            assert parse_checkpoint_ref(bad) is None, bad
        # The preservation family is distinct: neither parser accepts the other's.
        assert parse_preservation_ref(preservation_ref(id_, sha)) == ExpectedCheckpoint(
            id=id_, sha256=sha
        )
        assert parse_checkpoint_ref(preservation_ref(id_, sha)) is None
        assert parse_preservation_ref(checkpoint_ref(id_, sha)) is None


def pin(c: CheckpointResult) -> ExpectedCheckpoint:
    assert c.ok and not c.empty, c
    assert c.id is not None and c.manifest_sha256 is not None
    return ExpectedCheckpoint(id=c.id, sha256=c.manifest_sha256)


def resolve(
    w: World,
    checkpoint: ExpectedCheckpoint,
    published: PublicationProof | None,
    **over: Any,
):
    kw: dict[str, Any] = {
        "group_dir": w.group_a,
        "store_root": w.store,
        "task_id": w.task_id,
        "attempt": 3,
        "repository_url": REPO,
        "checkpoint": checkpoint,
        "published": published,
        "actor": "admin",
        "reason": "work merged",
        "node_id": NODE,
    }
    return resolve_stale_checkpoint(**{**kw, **over})


class TestOperatorResolutionOfAStaleSavedCheckpoint:
    @staticmethod
    def resolution_file(w: World, id_: str) -> str:
        return os.path.join(task_store(w), id_, "resolution.json")

    def test_computes_the_digest_the_api_recomputes(self):
        # Pinned in test_task_finalization.py.
        evidence = resolution_evidence(
            CheckpointResolution(
                format=1,
                task_id="t",
                repository_url="https://h/o/r",
                node_id="n",
                checkpoint_id="20261129010203-0123456789ab",
                manifest_sha256="a" * 64,
                published_sha="b" * 40,
                branch="x",
                actor="ignored",
                reason="ignored",
                resolved_at="2026-11-29T00:00:00.000Z",
            )
        )
        assert (
            evidence.digest
            == "bb1228e42c913d6bbd34411ceea500b825d0556604a8d5cf414ab980338e779a"
        )

    async def test_records_a_resolution_once_the_published_commit_covers_the_bytes(
        self, w: World
    ):
        ref = pin(await ckpt(w))
        sha = publish(w)
        before = snapshot(w.ws_a, False)
        r = await resolve(w, ref, proof(w, sha))
        assert r.ok and not r.already, r
        res = r.resolution
        assert res.checkpoint_id == ref.id
        assert res.manifest_sha256 == ref.sha256
        assert res.published_sha == sha
        assert (res.actor, res.reason, res.node_id) == ("admin", "work merged", NODE)
        on_disk = json.loads(Path(self.resolution_file(w, ref.id)).read_text())
        assert on_disk["published_sha"] == sha
        # The operator posts this record and digest to the attest route.
        assert r.evidence == resolution_evidence(res)
        assert r.evidence.record == {
            "checkpoint_id": ref.id,
            "manifest_sha256": ref.sha256,
            "node_id": NODE,
            "published_sha": sha,
            "repository_url": res.repository_url,
            "task_id": w.task_id,
        }
        canonical = json.dumps(r.evidence.record, sort_keys=True, separators=(",", ":"))
        assert r.evidence.digest == hashlib.sha256(canonical.encode()).hexdigest()
        assert os.path.exists(join(task_store(w), ref.id, "manifest.json"))  # kept
        assert snapshot(w.ws_a, False) == before
        # Idempotent, and a resolved checkpoint is never restored again.
        again = await resolve(w, ref, proof(w, sha))
        assert again.ok and again.already
        assert await restore(w, attempt=4) == RestoreResult(
            ok=True, restored=False, reason="none"
        )

    async def test_fails_closed_for_every_missing_or_unverifiable_piece(self, w: World):
        ref = pin(await ckpt(w))
        sha = publish(w)

        async def refused(label: str, reason: str, run: Awaitable[Any]) -> None:
            r = await run
            assert not r.ok and r.reason == reason, (label, r)
            assert not os.path.exists(self.resolution_file(w, ref.id)), label

        # A reason alone is never evidence.
        await refused("no proof", "env_checkpoint_unavailable", resolve(w, ref, None))
        await refused(
            "blank reason",
            "env_checkpoint_invalid",
            resolve(w, ref, proof(w, sha), reason="  "),
        )
        # Unpublished work: the proof's commit predates the checkpoint's work.
        base = git(w.ws_a, "rev-parse", "refs/remotes/origin/main")
        await refused(
            "unpublished", "env_checkpoint_conflict", resolve(w, ref, proof(w, base))
        )
        # A commit the workspace has never seen cannot be compared.
        await refused(
            "unknown commit",
            "env_checkpoint_unavailable",
            resolve(w, ref, proof(w, "a" * 40)),
        )
        await refused(
            "proof for another task",
            "env_checkpoint_invalid",
            resolve(w, ref, proof(w, sha, task_id=str(uuid.uuid4()))),
        )
        await refused(
            "foreign node (proof)",
            "env_checkpoint_invalid",
            resolve(w, ref, proof(w, sha, node_id="node-b")),
        )
        await refused(
            "foreign node (store)",
            "env_checkpoint_unavailable",
            resolve(w, ref, proof(w, sha, node_id="node-b"), node_id="node-b"),
        )
        other = "https://git.example.test/org/other.git"
        await refused(
            "foreign repository",
            "env_checkpoint_invalid",
            resolve(
                w,
                ref,
                proof(w, sha, repository_url=other),
                repository_url=other,
            ),
        )
        await refused(
            "wrong manifest pin",
            "env_checkpoint_invalid",
            resolve(w, ExpectedCheckpoint(id=ref.id, sha256="0" * 64), proof(w, sha)),
        )
        # Unverifiable bytes: a stored file no longer matches its hash.
        bundle = Path(task_store(w), ref.id, "work.bundle")
        good = bundle.read_bytes()
        bundle.write_bytes(good + b"x")
        await refused(
            "tampered bytes", "env_checkpoint_invalid", resolve(w, ref, proof(w, sha))
        )
        bundle.write_bytes(good)
        # Corrupt, then missing manifest.
        manifest = Path(task_store(w), ref.id, "manifest.json")
        text = manifest.read_bytes()
        manifest.write_text("{ not json")
        await refused(
            "corrupt manifest",
            "env_checkpoint_invalid",
            resolve(
                w,
                ExpectedCheckpoint(
                    id=ref.id, sha256=hashlib.sha256(b"{ not json").hexdigest()
                ),
                proof(w, sha),
            ),
        )
        manifest.unlink()
        await refused(
            "missing manifest",
            "env_checkpoint_unavailable",
            resolve(w, ref, proof(w, sha)),
        )
        manifest.write_bytes(text)
        # Control: the intact checkpoint still resolves.
        assert (await resolve(w, ref, proof(w, sha))).ok

    async def test_a_checkpoint_with_no_store_on_this_node_cannot_be_resolved(
        self, w: World, tmp_path: Path
    ):
        ref = pin(await ckpt(w))
        sha = publish(w)
        empty = tmp_path / "argus-ckpt-empty"
        empty.mkdir(mode=0o700)
        r = await resolve(w, ref, proof(w, sha), store_root=str(empty))
        failed(r, "env_checkpoint_unavailable")


def add_foreign_branches(w: World) -> None:
    """Other tasks' branches in the clone: a remote-tracking and a local one."""
    tree = git(w.ws_a, "rev-parse", "refs/remotes/origin/main^{tree}")
    for ref, msg in (
        ("refs/remotes/origin/argus/task-02badd64", "another task"),
        ("refs/heads/other-local", "another local branch"),
    ):
        c = git(w.ws_a, "commit-tree", tree, "-m", msg)
        git(w.ws_a, "update-ref", ref, c)


async def bundles_all(args: list[str], cwd: str, ceiling: str) -> str:
    """The capture of earlier versions: every ref of the clone."""
    if args[:2] == ["bundle", "create"]:
        args = [*args[:3], "--all"]
    return await default_git(args, cwd, ceiling)


def heads(w: World) -> list[str]:
    out = git(w.ws_a, "bundle", "list-heads", join(checkpoint_dir(w), "work.bundle"))
    return sorted(line.split(" ")[1] for line in out.split("\n"))


class TestACheckpointCarriesAndProvesOnlyItsOwnRefs:
    async def test_bundles_the_task_branch_and_a_stash_never_other_branches(
        self, w: World
    ):
        add_foreign_branches(w)
        saved(await ckpt(w))
        assert heads(w) == [f"refs/heads/{branch_of(w)}"]
        git(w.ws_a, "stash", "push", "-q", "-m", "wip")
        saved(await ckpt(w, now=lambda: now_ms() + 60_000))  # ids sort by second
        assert heads(w) == [f"refs/heads/{branch_of(w)}", "refs/stash"]
        r = await restore(w)
        assert r.ok and r.restored, r

    async def test_resolves_a_legacy_checkpoint_with_foreign_refs(self, w: World):
        add_foreign_branches(w)
        c = await ckpt(w, git=bundles_all)
        assert len(heads(w)) > 2
        sha = publish(w)
        r = await resolve(w, pin(c), proof(w, sha))
        assert r.ok and not r.already, r

    async def test_still_fails_closed_when_its_own_branch_or_paths_are_not_published(
        self, w: World
    ):
        add_foreign_branches(w)
        c = await ckpt(w, git=bundles_all)
        base = git(w.ws_a, "rev-parse", "refs/remotes/origin/main")
        r = await resolve(w, pin(c), proof(w, base))
        failed(r, "env_checkpoint_conflict")
        assert f"refs/heads/{branch_of(w)} is not in the published commit" in r.error
        # Commits published, but a staged path differs from what was published.
        publish(w)
        write(join(w.ws_a, "staged-new.txt"), "changed after the checkpoint\n")
        git(w.ws_a, "commit", "-q", "-am", "diverge")
        r = await resolve(w, pin(c), proof(w, git(w.ws_a, "rev-parse", "HEAD")))
        failed(r, "env_checkpoint_conflict")
        assert "staged-new.txt differs from the published commit" in r.error

    async def test_older_attempts_take_the_newer_proof(self, w: World):
        saved(await ckpt(w, attempt=1))
        r = await restore(w, attempt=2)
        assert r.ok and r.restored, r
        # Ids are stamped to the second: a later clock keeps attempt 2 the newest.
        saved(await ckpt(w, attempt=2, now=lambda: now_ms() + 60_000))
        again = await restore(w, attempt=1)
        # The proof names the newest attempt that wrote the workspace; an older
        # attempt's row is never matched to it by order alone.
        assert again.ok and not again.restored, again
        assert again.reason == "already_present"
        assert again.proof.manifest_attempt == 2


def later(s: int) -> Callable[[], float]:
    return lambda: now_ms() + s * 1000  # ids are stamped to the second


def supersede_older(
    w: World,
    older: ExpectedCheckpoint,
    newer: ExpectedCheckpoint,
    published: PublicationProof | None,
    **over: Any,
):
    kw: dict[str, Any] = {
        "group_dir": w.group_a,
        "store_root": w.store,
        "task_id": w.task_id,
        "attempt": 6,
        "repository_url": REPO,
        "older": older,
        "newer": newer,
        "published": published,
        "actor": "admin",
        "reason": "newer checkpoint at the published head",
        "node_id": NODE,
    }
    return supersede_older_checkpoint(**{**kw, **over})


def record_file(w: World, id_: str) -> str:
    return os.path.join(task_store(w), id_, "supersession.json")


def prior_row(attempt: int) -> PriorWorkspace:
    """Both saved rows ran on another instance of this node; attempt 6 claims here."""
    return PriorWorkspace(
        attempt=attempt,
        owner_agent_id="agent-a",
        owner_node_id=NODE,
        owner_status="ended",
        checkpoint_state="saved",
    )


async def fence(w: World, rows: list[int]) -> tuple[RestoreProof, Any]:
    r = await restore(w, attempt=6)
    assert r.ok and r.proof is not None, r
    refusal = fence_prior_workspaces(
        attempt=6,
        self_agent_id="agent-b",
        prior=[prior_row(a) for a in rows],
        restore_proof=r.proof,
        task_id=w.task_id,
        repository_url=REPO,
        self_node_id=NODE,
    )
    return r.proof, refusal


async def case_a(root: Path):
    """Task 5fed5438: attempt 1 saved an unborn branch with the whole worker baseline
    staged plus the implementation; the work was then published on a moved main (so the
    staged snapshot differs from the published tree), and attempt 5 saved 5 files beyond
    it."""
    task_id = str(uuid.uuid4())
    group_a = root / "instance-a" / "groups" / "argus"
    group_b = root / "instance-b" / "groups" / "argus"
    group_a.mkdir(parents=True)
    group_b.mkdir(parents=True)
    prepared = await prepare_task_workspace(
        group_dir=str(group_a), task_id=task_id, repository_url=REPO
    )
    assert isinstance(prepared, WorkspaceReady), prepared
    w = World(task_id, str(root / "store"), str(group_a), str(group_b), prepared.path)
    os.makedirs(join(w.ws_a, "apps"), exist_ok=True)
    for i in range(40):
        write(join(w.ws_a, "apps", f"m{i}.py"), f"m = {i}\n")
    write(join(w.ws_a, "mcp_server.py"), "baseline\nimplementation\n")
    git(w.ws_a, "add", "-A")
    older = pin(await ckpt(w, attempt=1))
    # Published on a moved main: the same file now holds main's change too.
    write(join(w.ws_a, "mcp_server.py"), "baseline\nmain moved\nimplementation\n")
    sha = push(w)
    for i in range(5):
        write(join(w.ws_a, "apps", f"m{i}.py"), f"m = -{i}\n")
    newer = pin(await ckpt(w, attempt=5, now=later(60)))
    return w, older, newer, sha


async def case_b(root: Path):
    """Task e16d485e: the older checkpoint holds commits that never merged; what was
    published is different work on the base, and the newer checkpoint sits on that."""
    w = await make_world(root)
    older = pin(await ckpt(w, attempt=1))
    git(w.ws_a, "reset", "-q", "--hard", "refs/remotes/origin/main")
    git(w.ws_a, "clean", "-fdq")
    write(join(w.ws_a, "tracked.txt"), "what merged instead\n")
    sha = push(w)
    write(join(w.ws_a, "base.txt"), "later work\n")
    newer = pin(await ckpt(w, attempt=2, now=later(60)))
    return w, older, newer, sha


class TestAnOlderCheckpointSupersededByANewerOneAtThePublishedHead:
    async def test_case_a_unblocks_the_fence_once_superseded_keeping_the_bytes(
        self, tmp_path: Path
    ):
        w, older, newer, sha = await case_a(tmp_path)
        # As measured: the older row never gets its own proof, and resolution refuses
        # its content.
        blocked_proof, blocked_refusal = await fence(w, [1, 5])
        assert blocked_proof.manifest_attempt == 5
        assert blocked_proof.superseded_attempts == []
        assert blocked_refusal.reason == "env_workspace_prior_unavailable"
        failed(
            await resolve(w, older, proof(w, sha), attempt=6),
            "env_checkpoint_conflict",
        )

        before = snapshot(w.ws_a, False)
        r = await supersede_older(w, older, newer, proof(w, sha))
        assert r.ok and not r.already, r
        s = r.supersession
        assert s.checkpoint_id == older.id
        assert s.manifest_sha256 == older.sha256
        assert s.attempt == 1
        assert s.superseded_by.checkpoint_id == newer.id
        assert s.superseded_by.manifest_sha256 == newer.sha256
        assert s.superseded_by.attempt == 5
        assert s.superseded_by.head == sha
        assert s.published_sha == sha
        assert "mcp_server.py differs from the published commit" in s.content
        assert s.actor == "admin"
        on_disk = json.loads(Path(record_file(w, older.id)).read_text())
        assert on_disk["superseded_by"]["head"] == sha
        odir = task_store(w)
        assert not os.path.exists(join(odir, older.id, "work.bundle"))  # unborn
        assert os.path.exists(join(odir, older.id, "manifest.json"))  # kept
        assert snapshot(w.ws_a, False) == before
        again = await supersede_older(w, older, newer, proof(w, sha))
        assert again.ok and again.already

        open_proof, open_refusal = await fence(w, [1, 5])
        assert open_proof.manifest_attempt == 5
        assert open_proof.superseded_attempts == [1]
        assert open_refusal is None
        # Superseded is not resolved: the bytes stay restorable by exact reference.
        assert not os.path.exists(join(odir, older.id, "resolution.json"))
        # Retention keeps the superseded checkpoint while newer ones come and go.
        for s_ in (120, 180, 240):
            saved(await ckpt(w, attempt=5, now=later(s_)))
        assert os.path.exists(join(odir, older.id, "manifest.json"))

    async def test_case_b_stays_blocked_while_the_older_holds_commits_that_never_merged(
        self, tmp_path: Path
    ):
        w, older, newer, sha = await case_b(tmp_path)
        r = await supersede_older(w, older, newer, proof(w, sha))
        failed(r, "env_checkpoint_conflict")
        assert f"refs/heads/{branch_of(w)} is not in the published commit" in r.error
        assert not os.path.exists(record_file(w, older.id))
        p, refusal = await fence(w, [1, 2])
        assert p.manifest_attempt == 2
        assert p.superseded_attempts == []
        assert refusal.reason == "env_workspace_prior_unavailable"

    async def test_never_supersedes_by_order_alone(self, tmp_path: Path):
        w, older, newer, sha = await case_a(tmp_path)

        async def refused(label: str, reason: str, run: Awaitable[Any]) -> None:
            r = await run
            assert not r.ok and r.reason == reason, (label, r)
            assert not os.path.exists(record_file(w, older.id)), label

        await refused(
            "no proof",
            "env_checkpoint_unavailable",
            supersede_older(w, older, newer, None),
        )
        await refused(
            "blank reason",
            "env_checkpoint_invalid",
            supersede_older(w, older, newer, proof(w, sha), reason=" "),
        )
        await refused(
            "another task's proof",
            "env_checkpoint_invalid",
            supersede_older(w, older, newer, proof(w, sha, task_id=str(uuid.uuid4()))),
        )
        # The newer checkpoint is not at the published head: a later commit, or an
        # unknown one.
        moved = git(
            w.ws_a, "commit-tree", f"{sha}^{{tree}}", "-p", sha, "-m", "published later"
        )
        await refused(
            "newer head is not the proof",
            "env_checkpoint_conflict",
            supersede_older(w, older, newer, proof(w, moved)),
        )
        await refused(
            "unknown commit",
            "env_checkpoint_conflict",
            supersede_older(w, older, newer, proof(w, "a" * 40)),
        )
        # Order reversed, a checkpoint superseding itself, or a later-written
        # checkpoint from an earlier attempt.
        await refused(
            "reversed",
            "env_checkpoint_conflict",
            supersede_older(w, newer, older, proof(w, sha)),
        )
        earlier_attempt = pin(await ckpt(w, attempt=3, now=later(120)))
        await refused(
            "earlier attempt",
            "env_checkpoint_invalid",
            supersede_older(w, newer, earlier_attempt, proof(w, sha)),
        )
        shutil.rmtree(join(task_store(w), earlier_attempt.id), ignore_errors=True)
        await refused(
            "itself",
            "env_checkpoint_invalid",
            supersede_older(w, newer, newer, proof(w, sha)),
        )
        # A wrong pin on either side.
        await refused(
            "older pin",
            "env_checkpoint_invalid",
            supersede_older(w, replace(older, sha256="f" * 64), newer, proof(w, sha)),
        )
        await refused(
            "newer pin",
            "env_checkpoint_invalid",
            supersede_older(w, older, replace(newer, sha256="f" * 64), proof(w, sha)),
        )
        # Without a record, the fence never reconciles the older row.
        assert (await fence(w, [1, 5]))[1].reason == "env_workspace_prior_unavailable"

    async def test_still_blocks_when_the_older_is_the_only_copy_of_unpublished_work(
        self, tmp_path: Path
    ):
        w, older, newer, sha = await case_a(tmp_path)
        # Its bytes are gone before the transition: nothing proves the work survives.
        aside = os.path.join(w.store, "aside")
        os.rename(join(task_store(w), older.id), aside)
        failed(
            await supersede_older(w, older, newer, proof(w, sha)),
            "env_checkpoint_unavailable",
        )
        os.rename(aside, join(task_store(w), older.id))
        assert (await supersede_older(w, older, newer, proof(w, sha))).ok
        assert (await fence(w, [1, 5]))[1] is None
        # Damaged after the record: the record no longer counts and the row blocks.
        odir = join(task_store(w), older.id)
        manifest = json.loads(Path(odir, "manifest.json").read_text())
        write(join(odir, manifest["files"][0]["name"]), "tampered\n")
        damaged_proof, damaged_refusal = await fence(w, [1, 5])
        assert damaged_proof.superseded_attempts == []
        assert damaged_refusal.reason == "env_workspace_prior_unavailable"
        # Removed after the record: the same.
        shutil.rmtree(odir, ignore_errors=True)
        assert (await fence(w, [1, 5]))[1].reason == "env_workspace_prior_unavailable"

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(
                lambda r: r["superseded_by"].update(
                    checkpoint_id="20200101000000-000000000000"
                ),
                id="another-successor",
            ),
            pytest.param(
                lambda r: r["superseded_by"].update(manifest_sha256="e" * 64),
                id="another-digest",
            ),
            pytest.param(
                lambda r: r.update(manifest_sha256="e" * 64),
                id="another-older-digest",
            ),
            pytest.param(
                lambda r: r["superseded_by"].update(attempt=1), id="a-newer-attempt"
            ),
            pytest.param(lambda r: r.update(format=99), id="unknown-format"),
        ],
    )
    async def test_counts_a_record_only_when_it_binds_digest_and_order(
        self, tmp_path: Path, change: Callable[[dict[str, Any]], object]
    ):
        w, older, newer, sha = await case_a(tmp_path)
        assert (await supersede_older(w, older, newer, proof(w, sha))).ok
        file = Path(record_file(w, older.id))
        good = file.read_text()
        rec = json.loads(good)
        change(rec)
        file.write_text(json.dumps(rec))
        assert (await fence(w, [1, 5]))[0].superseded_attempts == []
        file.write_text(good)
        assert (await fence(w, [1, 5]))[0].superseded_attempts == [1]


# -- a restored draft committed unchanged on a newer base, before publication ----------

RUNBOOK = "".join(f"step {i}: do the thing\n" for i in range(1, 25))  # 24 lines


@dataclass
class Draft:
    w: World
    group_c: str  # instance C (attempt 3), isolated from A and B
    older: ExpectedCheckpoint
    newer: ExpectedCheckpoint
    head: str  # attempt 2's commit on the newer base


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def draft_committed(
    root: Path,
    *,
    attempt_1: Callable[[str], object] = lambda ws: None,
    before_commit: Callable[[str], object] = lambda ws: None,
    older_over: dict[str, Any] | None = None,
) -> Draft:
    """Task e81bdb52, three attempts on three agents of one node, nothing published:
    attempt 1 saves an unstaged runbook edit on base B0; attempt 2 restores it (an actual
    restore into its own group), rebases onto main's newer B1, commits the file
    unchanged and saves again after its pre-push failed."""
    w = World(
        str(uuid.uuid4()),
        str(root / "store"),
        str(root / "instance-a" / "groups" / "argus"),
        str(root / "instance-b" / "groups" / "argus"),
        "",
    )
    group_c = str(root / "instance-c" / "groups" / "argus")
    for g in (w.group_a, w.group_b, group_c):
        os.makedirs(g)
    prepared = await prepare_task_workspace(
        group_dir=w.group_a, task_id=w.task_id, repository_url=REPO
    )
    assert isinstance(prepared, WorkspaceReady), prepared
    w.ws_a = prepared.path
    write(join(w.ws_a, "runbook.md"), "old runbook\n")
    git(w.ws_a, "add", ".")
    git(w.ws_a, "commit", "-q", "-m", "base")
    git(w.ws_a, "update-ref", "refs/remotes/origin/main", "HEAD")
    write(join(w.ws_a, "runbook.md"), RUNBOOK)
    attempt_1(w.ws_a)
    older = pin(await ckpt(w, **{"attempt": 1, **(older_over or {})}))

    r = await restore(w, attempt=2)
    assert r.ok and r.restored, r
    wb = ws_b(w)
    draft = Path(wb, "runbook.md").read_bytes()
    base = git(w.ws_a, "rev-parse", "refs/remotes/origin/main")  # B0
    blob = git(wb, "hash-object", "-w", "--stdin", input=b"main moved\n")
    listing = git(wb, "ls-tree", base) + f"\n100644 blob {blob}\tmain.txt\n"
    tree = git(wb, "mktree", input=listing.encode())
    newer_base = git(wb, "commit-tree", tree, "-p", base, "-m", "main moved")
    git(wb, "update-ref", "refs/remotes/origin/main", newer_base)
    git(wb, "stash", "-q")
    git(wb, "rebase", "-q", newer_base)
    git(wb, "stash", "pop", "-q")
    before_commit(wb)
    git(wb, "add", "--", "runbook.md")
    git(wb, "commit", "-q", "--allow-empty", "-m", "runbook")
    head = git(wb, "rev-parse", "HEAD")
    if Path(wb, "runbook.md").read_bytes() == draft:
        assert _sha(git_bytes(wb, "show", f"{head}:runbook.md")) == _sha(draft)
    newer = pin(await ckpt(w, group_dir=w.group_b, attempt=2, now=later(60)))
    return Draft(w, group_c, older, newer, head)


def git_bytes(cwd: str | Path, *args: str) -> bytes:
    return subprocess.run(
        [_real_git(), *args], cwd=cwd, env=git_env(), capture_output=True, check=True
    ).stdout


def three_rows() -> list[PriorWorkspace]:
    return [
        PriorWorkspace(
            attempt=a,
            owner_agent_id=f"agent-{a}",
            owner_node_id=NODE,
            owner_status="ended",
            checkpoint_state="saved",
        )
        for a in (1, 2)
    ]


async def third_attempt(d: Draft) -> tuple[RestoreResult, Any]:
    r = await restore(d.w, group_dir=d.group_c, attempt=3)
    assert r.ok and r.proof is not None, r
    refusal = fence_prior_workspaces(
        attempt=3,
        self_agent_id="agent-3",
        prior=three_rows(),
        restore_proof=r.proof,
        task_id=d.w.task_id,
        repository_url=REPO,
        self_node_id=NODE,
    )
    return r, refusal


def drop_staged_and_untracked(ws: str) -> None:
    for name in ("notes.md", "scratch.txt"):
        with_path = Path(ws, name)
        if with_path.exists():
            git(ws, "rm", "-q", "--cached", "--ignore-unmatch", "--", name)
            with_path.unlink()


def local_commit(ws: str) -> None:
    write(join(ws, "local.txt"), "only here\n")
    git(ws, "add", "local.txt")
    git(ws, "commit", "-q", "-m", "local only")


def a_stash(ws: str) -> None:
    write(join(ws, "stashed.txt"), "stashed\n")
    git(ws, "add", "stashed.txt")
    git(ws, "stash", "push", "-q", "--", "stashed.txt")


def staged_file(ws: str) -> None:
    write(join(ws, "notes.md"), "notes\n")
    git(ws, "add", "notes.md")


def untracked_file(ws: str) -> None:
    write(join(ws, "scratch.txt"), "scratch\n")


class TestARestoredDraftCommittedUnchangedBeforePublication:
    async def test_resumes_with_both_checkpoints_and_no_publication(
        self, tmp_path: Path
    ):
        d = await draft_committed(tmp_path)
        r, refusal = await third_attempt(d)
        # Blocking path before the fix: checkout.fence_prior_workspaces lists attempt
        # 1's foreign `saved` row as unavailable, because
        # prior_saved_reconciled_by_restore_proof only knew the restored attempt (2),
        # byte-equal ones and superseded ones.
        assert refusal is None, refusal
        assert r.restored and r.id == d.newer.id
        assert r.proof.manifest_attempt == 2
        assert r.proof.equivalent_attempts == []
        assert r.proof.superseded_attempts == []
        assert r.proof.contained_attempts == [1]
        # All the work, at attempt 2's head on the newer base.
        ws = task_workspace_path(d.group_c, d.w.task_id)
        assert git(ws, "rev-parse", "HEAD") == d.head
        assert Path(ws, "runbook.md").read_text() == RUNBOOK
        assert Path(ws, "main.txt").read_text() == "main moved\n"
        assert git(ws, "status", "--porcelain=v1") == ""
        # Nothing claims publication, and both checkpoints stay as audit evidence.
        assert git(ws, "for-each-ref", "refs/remotes/origin/argus") == ""
        for c in (d.older, d.newer):
            cdir = join(task_store(d.w), c.id)
            assert os.path.exists(join(cdir, "manifest.json"))
            assert not os.path.exists(join(cdir, "supersession.json"))
            assert not os.path.exists(join(cdir, "resolution.json"))
            m = Path(cdir, "manifest.json").read_bytes()
            assert _sha(m) == c.sha256
        # A replay into the same workspace gives the same proof.
        again, again_refusal = await third_attempt(d)
        assert again.reason == "already_present"
        assert again.proof.contained_attempts == [1]
        assert again_refusal is None

    async def test_refuses_a_local_only_commit_rebased_away(self, tmp_path: Path):
        # Attempt 1's task branch commit is rebased to a new id: the same tree is not
        # proof, its own ref is no ancestor of attempt 2's head.
        d = await draft_committed(tmp_path, attempt_1=local_commit)
        r, refusal = await third_attempt(d)
        assert Path(task_workspace_path(d.group_c, d.w.task_id), "local.txt").exists()
        assert r.proof.contained_attempts == []
        assert refusal.reason == "env_workspace_prior_unavailable"
        assert "attempt 1 ran on agent agent-1" in refusal.error

    @pytest.mark.parametrize(
        ("attempt_1", "before_commit"),
        [
            pytest.param(
                lambda ws: None,
                lambda ws: write(join(ws, "runbook.md"), RUNBOOK + "edited\n"),
                id="edited-before-commit",
            ),
            pytest.param(
                lambda ws: None,
                lambda ws: git(ws, "checkout", "-q", "--", "runbook.md"),
                id="draft-omitted",
            ),
            pytest.param(staged_file, drop_staged_and_untracked, id="staged-omitted"),
            pytest.param(
                untracked_file, drop_staged_and_untracked, id="untracked-omitted"
            ),
            pytest.param(a_stash, lambda ws: None, id="local-only-stash"),
        ],
    )
    async def test_refuses_divergent_or_omitted_work(
        self,
        tmp_path: Path,
        attempt_1: Callable[[str], object],
        before_commit: Callable[[str], object],
    ):
        d = await draft_committed(
            tmp_path, attempt_1=attempt_1, before_commit=before_commit
        )
        r, refusal = await third_attempt(d)
        assert r.proof.manifest_attempt == 2
        assert r.proof.contained_attempts == []
        assert refusal.reason == "env_workspace_prior_unavailable"
        assert os.path.exists(join(task_store(d.w), d.older.id, "manifest.json"))

    async def test_staged_and_untracked_work_committed_too_is_contained(
        self, tmp_path: Path
    ):
        def stage_all(ws: str) -> None:
            git(ws, "add", "-A")

        d = await draft_committed(
            tmp_path,
            attempt_1=lambda ws: (staged_file(ws), untracked_file(ws)),
            before_commit=stage_all,
        )
        r, refusal = await third_attempt(d)
        assert r.proof.contained_attempts == [1]
        assert refusal is None

    async def test_refuses_wrong_identity_order_or_corrupted_proof(
        self, tmp_path: Path
    ):
        # An older checkpoint that claims a later attempt is not older on every axis.
        later_attempt = await draft_committed(
            tmp_path / "order", older_over={"attempt": 4}
        )
        assert (await third_attempt(later_attempt))[0].proof.contained_attempts == []

        d = await draft_committed(tmp_path / "damaged")
        good, _ = await third_attempt(d)
        assert good.proof.contained_attempts == [1]
        # A prior row from another node is not this checkpoint's attempt.
        rows = three_rows()
        foreign = [rows[0].model_copy(update={"owner_node_id": "node-b"}), rows[1]]
        assert (
            fence_prior_workspaces(
                attempt=3,
                self_agent_id="agent-3",
                prior=foreign,
                restore_proof=good.proof,
                task_id=d.w.task_id,
                repository_url=REPO,
                self_node_id=NODE,
            ).reason
            == "env_workspace_prior_unavailable"
        )
        # The receipt only reconciles a row for this task, node and repository.
        for forged in (
            replace(good.proof, task_id=str(uuid.uuid4())),
            replace(good.proof, node_id="node-b"),
            replace(good.proof, checkpoint_id="not-an-id"),
        ):
            assert (
                fence_prior_workspaces(
                    attempt=3,
                    self_agent_id="agent-3",
                    prior=three_rows(),
                    restore_proof=forged,
                    task_id=d.w.task_id,
                    repository_url=REPO,
                    self_node_id=NODE,
                ).reason
                == "env_workspace_prior_unavailable"
            )
        # Damaged older bytes no longer prove anything: the row blocks again.
        odir = join(task_store(d.w), d.older.id)
        manifest = json.loads(Path(odir, "manifest.json").read_text())
        write(join(odir, manifest["files"][0]["name"]), "tampered\n")
        r, refusal = await third_attempt(d)
        assert r.proof.contained_attempts == []
        assert refusal.reason == "env_workspace_prior_unavailable"
