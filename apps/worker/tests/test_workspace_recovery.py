"""Preservation restore (task-workspace-recovery spec).

Hand-builds archives with a real git bundle + patches + untracked tar.
"""

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from argus_worker.workspace.checkout import task_branch, task_workspace_path
from argus_worker.workspace.recovery import (
    PreservationRestoreResult,
    restore_workspace_preservation,
)

REPO = "https://github.com/example/o.git"
TASK = "7d5a9084-06b1-487c-bf2c-f8c6be9615c1"
OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A throwaway HOME whose gitconfig carries a fixture identity for scratch repos."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Fixture\n\temail = fixture@example.invalid\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git_bytes(cwd: Path, *args: str) -> bytes:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_git_env(),
        capture_output=True,
        check=False,
    )
    if done.returncode:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.decode()}")
    return done.stdout


def git(cwd: Path, *args: str) -> str:
    return git_bytes(cwd, *args).decode().strip()


def write_manifest(directory: Path, manifest: dict[str, Any]) -> str:
    body = json.dumps(manifest, indent=2, sort_keys=True)
    (directory / "manifest.json").write_text(body)
    digest = hashlib.sha256(body.encode()).hexdigest()
    (directory / "manifest.sha256").write_text(f"{digest}\n")
    return digest


def artifact(directory: Path, name: str) -> dict[str, Any]:
    buf = (directory / name).read_bytes()
    return {"name": name, "bytes": len(buf), "sha256": hashlib.sha256(buf).hexdigest()}


def build_preservation(
    root: Path,
    recovery: Path,
    task_id: str,
    attempt: int,
    *,
    repository_url: str = REPO,
    branch: str | None = None,
    pid: str | None = None,
    provenance_task_id: str | None = None,
) -> tuple[str, Path, str]:
    pid = pid or f"20261129120000-{uuid.uuid4().hex[:12]}"
    branch = branch or task_branch(task_id)
    src = root / f"src-{uuid.uuid4().hex[:8]}"
    ws = src / "task-workspaces" / task_id
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", branch)
    git(ws, "remote", "add", "origin", repository_url)
    (ws / "tracked.txt").write_text("committed\n")
    git(ws, "add", "tracked.txt")
    git(ws, "commit", "-q", "-m", "local")
    (ws / "staged.txt").write_text("staged\n")
    git(ws, "add", "staged.txt")
    (ws / "tracked.txt").write_text("committed\nunstaged\n")
    (ws / "untracked.txt").write_text("loose\n")
    head = git(ws, "rev-parse", "HEAD")

    directory = recovery / task_id / pid
    directory.mkdir(parents=True, mode=0o700)
    git(ws, "bundle", "create", str(directory / "repo-0.bundle"), "--all")
    flags = ["--binary", "--no-ext-diff", "--no-textconv", "--no-color"]
    (directory / "repo-0.staged.patch").write_bytes(
        git_bytes(ws, "diff", "--cached", *flags)
    )
    (directory / "repo-0.unstaged.patch").write_bytes(git_bytes(ws, "diff", *flags))
    subprocess.run(
        ["tar", "-cf", str(directory / "repo-0.untracked.tar"), "untracked.txt"],
        cwd=ws,
        check=True,
    )
    provenance = {
        "task_id": provenance_task_id or task_id,
        "attempt": attempt,
        "claim_id": 1,
        "agent_id": "agent-a",
        "source_instance_id": "inst-a",
        "repository_url": repository_url,
        "branch": branch,
        "preserved_at": "2026-11-29T12:00:00+00:00",
        "preserved_by": "test",
    }
    write_manifest(
        directory,
        {
            "branch": branch,
            "created_at": provenance["preserved_at"],
            "format": 1,
            "has_wip": True,
            "instance_id": task_id,
            "kind": "task_workspace_preservation",
            "provenance": provenance,
            "repos": [
                {
                    "artifacts": [
                        artifact(directory, "repo-0.bundle"),
                        artifact(directory, "repo-0.staged.patch"),
                        artifact(directory, "repo-0.unstaged.patch"),
                        artifact(directory, "repo-0.untracked.tar"),
                    ],
                    "branch": branch,
                    "has_wip": True,
                    "head": head,
                    "kind": "worktree",
                    "local_commits": 1,
                    "rel": ".",
                    "remote_refs": {},
                    "sensitive_in_commits": [],
                    "skipped_sensitive": [],
                    "staged_count": 1,
                    "unstaged_count": 1,
                    "untracked_bytes": 6,
                    "untracked_count": 1,
                }
            ],
            "repository_url": repository_url,
            "run_id": pid,
        },
    )
    return pid, directory, head


async def restore(group: Path, recovery: Path) -> PreservationRestoreResult:
    return await restore_workspace_preservation(
        str(group), str(recovery), TASK, REPO, 2
    )


def dirs(tmp_path: Path) -> tuple[Path, Path]:
    recovery = tmp_path / "rec"
    group = tmp_path / "group"
    recovery.mkdir()
    group.mkdir()
    return recovery, group


def corrupt(path: Path, extra: bytes) -> None:
    path.write_bytes(path.read_bytes() + extra)


async def test_round_trips_bundle_staged_unstaged_untracked(tmp_path: Path) -> None:
    recovery, group = dirs(tmp_path)
    pid, _, head = build_preservation(tmp_path, recovery, TASK, 1)
    r = await restore(group, recovery)
    assert r.ok
    assert r.restored
    assert r.preservation_id == pid
    ws = Path(task_workspace_path(str(group), TASK))
    assert (ws / "tracked.txt").read_text() == "committed\nunstaged\n"
    assert (ws / "staged.txt").read_text() == "staged\n"
    assert (ws / "untracked.txt").read_text() == "loose\n"
    assert git(ws, "rev-parse", "HEAD") == head
    assert r.proof is not None
    assert len(r.proof.manifest_sha256) == 64
    assert r.proof.attempt == 1


async def test_refuses_corrupt_artifact_hash_and_leaves_destination_absent(
    tmp_path: Path,
) -> None:
    recovery, group = dirs(tmp_path)
    _, directory, _ = build_preservation(tmp_path, recovery, TASK, 1)
    corrupt(directory / "repo-0.bundle", b"x")
    r = await restore(group, recovery)
    assert not (r.ok and r.restored)
    assert not Path(task_workspace_path(str(group), TASK)).exists()


@pytest.mark.parametrize(
    "case",
    [
        {
            "attempt": 1,
            "provenance_task_id": OTHER,
            "pid": "20261129120000-aaaaaaaaaaaa",
        },
        {
            "attempt": 1,
            "branch": "argus/task-deadbeef",
            "pid": "20261129120000-bbbbbbbbbbbb",
        },
        {"attempt": 5, "pid": "20261129120000-cccccccccccc"},
    ],
    ids=["task id", "branch", "too-new attempt"],
)
async def test_refuses_task_id_branch_and_too_new_attempt_mismatches(
    tmp_path: Path, case: dict[str, Any]
) -> None:
    recovery, group = dirs(tmp_path)
    shutil.rmtree(recovery / TASK, ignore_errors=True)
    attempt = case["attempt"]
    extra = {k: v for k, v in case.items() if k != "attempt"}
    build_preservation(tmp_path, recovery, TASK, attempt, **extra)
    r = await restore(group, recovery)
    assert not r.ok
    assert r.reason == "env_workspace_prior_unavailable"


async def test_refuses_when_destination_exists_and_leaves_it_untouched(
    tmp_path: Path,
) -> None:
    recovery, group = dirs(tmp_path)
    build_preservation(tmp_path, recovery, TASK, 1)
    ws = Path(task_workspace_path(str(group), TASK))
    ws.mkdir(parents=True)
    (ws / "keep.txt").write_text("original\n")
    r = await restore(group, recovery)
    assert not r.ok
    assert r.reason == "env_workspace_prior_unavailable"
    assert (ws / "keep.txt").read_text() == "original\n"


async def test_skips_corrupt_newest_and_restores_older_verified(
    tmp_path: Path,
) -> None:
    recovery, group = dirs(tmp_path)
    older_id, _, older_head = build_preservation(
        tmp_path, recovery, TASK, 1, pid="20261129110000-aaaaaaaaaaaa"
    )
    _, newer_dir, _ = build_preservation(
        tmp_path, recovery, TASK, 1, pid="20261129120000-bbbbbbbbbbbb"
    )
    corrupt(newer_dir / "repo-0.bundle", b"corrupt")
    r = await restore(group, recovery)
    assert r.ok
    assert r.restored
    assert r.preservation_id == older_id
    ws = task_workspace_path(str(group), TASK)
    assert git(Path(ws), "rev-parse", "HEAD") == older_head


async def test_refuses_untracked_member_named_like_a_tar_option(
    tmp_path: Path,
) -> None:
    recovery, group = dirs(tmp_path)
    _, directory, _ = build_preservation(tmp_path, recovery, TASK, 1)
    tar_path = directory / "repo-0.untracked.tar"
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    name = "--checkpoint-action=exec=sh pwned.sh"
    (hostile / name).write_text("x\n")
    subprocess.run(
        ["tar", "-cf", str(tar_path), "-C", str(hostile), "--", name],
        check=True,
    )
    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["repos"][0]["artifacts"] = [
        artifact(directory, a["name"]) if a["name"] == tar_path.name else a
        for a in manifest["repos"][0]["artifacts"]
    ]
    write_manifest(directory, manifest)
    r = await restore(group, recovery)
    assert not r.ok
    assert r.reason == "env_workspace_prior_unavailable"
    assert not Path(task_workspace_path(str(group), TASK)).exists()
    assert not list((group / "task-workspaces").glob(".tmp-restore-*"))
