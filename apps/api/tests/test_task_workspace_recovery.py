"""Task workspace preservation (task-workspace-recovery.spec.md)."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest

from argus_api.fleet import workspace_archive as wa
from argus_api.fleet.task_workspace_recovery import (
    Provenance,
    list_preservations,
    preserve_task_workspace,
    read_manifest,
    restore_task_workspace,
    task_workspace_rel,
)
from argus_api.fleet.workspace_archive import Git

TASK_ID = "7d5a9084-06b1-487c-bf2c-f8c6be9615c1"
REPO = "https://github.com/example/o.git"
BRANCH = f"argus/task-{TASK_ID[:8]}"


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    group = tmp_path / "groups" / "argus-pool-abcdef01"
    ws = group / task_workspace_rel(TASK_ID)
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", BRANCH)
    git(ws, "config", "user.email", "t@example.com")
    git(ws, "config", "user.name", "Test")
    git(ws, "remote", "add", "origin", REPO)
    (ws / "work.txt").write_text("wip\n")
    git(ws, "add", "work.txt")
    git(ws, "commit", "-q", "-m", "wip")
    recovery = tmp_path / "recovery"
    recovery.mkdir(mode=0o700)
    return group, ws, recovery


def _provenance() -> Provenance:
    return Provenance(
        task_id=TASK_ID,
        attempt=1,
        claim_id=42,
        agent_id="agent-a",
        owner_node_id="n1",
        source_instance_id="inst-a",
        repository_url=REPO,
        branch=BRANCH,
        preserved_at="2026-11-28T12:00:00+00:00",
        preserved_by="test",
    )


def test_preserve_list_and_restore_round_trip(layout: tuple[Path, Path, Path]) -> None:
    group, ws, recovery = layout
    archive = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    manifest = read_manifest(archive)
    assert manifest["kind"] == "task_workspace_preservation"
    assert manifest["provenance"]["task_id"] == TASK_ID
    listed = list_preservations(recovery, TASK_ID)
    assert len(listed) == 1
    assert listed[0]["has_wip"] is True

    dest_parent = group / "task-workspaces"
    dest = dest_parent / f"{uuid.uuid4()}"
    restore_task_workspace(archive, dest, Git())
    assert (dest / "work.txt").read_text() == "wip\n"
    assert git(dest, "rev-parse", "--abbrev-ref", "HEAD") == BRANCH


def test_verify_refuses_tampered_bundle(layout: tuple[Path, Path, Path]) -> None:
    group, _ws, recovery = layout
    archive = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    bundle = next(archive.glob("repo-0.bundle"))
    bundle.write_bytes(bundle.read_bytes() + b"\n")
    with pytest.raises(wa.ArchiveError):
        read_manifest(archive)