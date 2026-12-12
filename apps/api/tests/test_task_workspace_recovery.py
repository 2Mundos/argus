"""Task workspace preservation (task-workspace-recovery.spec.md)."""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from argus_api.fleet import service as fleet
from argus_api.fleet import workspace_archive as wa
from argus_api.fleet.task_workspace_recovery import (
    MANIFEST_DIGEST,
    Provenance,
    RestoreExpect,
    list_preservations,
    preserve_task_workspace,
    read_manifest,
    restore_task_workspace,
    task_workspace_rel,
    verify_preservation,
)
from argus_api.fleet.workspace_archive import Git
from argus_api.main import app
from argus_api.tasks.pr_binding import task_branch
from argus_core.fleet import NanoclawOptions, PoolUpsert
from fastapi.testclient import TestClient

TASK_ID = "7d5a9084-06b1-487c-bf2c-f8c6be9615c1"
OTHER_TASK = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
REPO = "https://github.com/example/o.git"
BRANCH = task_branch(TASK_ID)
ADMIN_TOKEN = "test-admin-token-" + "r" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
INSTANCE = "11111111-2222-4333-8444-555555555555"


def _set_identity(repo: Path) -> None:
    """Write a commit identity into the repo config from Python (fixtures must not
    pass identity `-c` keys to git)."""
    dot = repo / ".git"
    if dot.is_file():
        gitdir = Path(dot.read_text().strip().removeprefix("gitdir:").strip())
        config = (repo / gitdir) / "config"
    elif dot.is_dir():
        config = dot / "config"
    else:
        config = repo / "config"
    with config.open("a") as f:
        f.write("[user]\n\tname = t\n\temail = t@example.com\n")


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    out = subprocess.run(
        ["git", "-c", "init.defaultBranch=main", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env=env,
    )
    if args and args[0] in ("init", "clone"):
        positional: list[str] = []
        skip = False
        for a in args[1:]:
            if skip:
                skip = False
            elif a in ("-b", "--branch", "--depth"):
                skip = True
            elif not a.startswith("-"):
                positional.append(a)
        if args[0] == "init":
            target = cwd / positional[-1] if positional else cwd
        else:
            target = cwd / positional[-1]
        _set_identity(target)
    return out.stdout.decode().strip()


def _provenance(**over: object) -> Provenance:
    base: dict = {
        "task_id": TASK_ID,
        "attempt": 1,
        "claim_id": 42,
        "agent_id": "agent-a",
        "owner_node_id": "n1",
        "source_instance_id": "inst-a",
        "repository_url": REPO,
        "branch": BRANCH,
        "preserved_at": "2026-11-28T12:00:00+00:00",
        "preserved_by": "test",
    }
    base.update(over)
    return Provenance(**base)


def _wip_workspace(group: Path) -> Path:
    """Local commit + staged + unstaged + untracked + binary under the task workspace."""
    ws = group / task_workspace_rel(TASK_ID)
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", BRANCH)
    git(ws, "remote", "add", "origin", REPO)
    (ws / "tracked.txt").write_text("committed\n")
    git(ws, "add", "tracked.txt")
    git(ws, "commit", "-q", "-m", "local")
    (ws / "staged.txt").write_text("staged\n")
    git(ws, "add", "staged.txt")
    (ws / "tracked.txt").write_text("committed\nunstaged\n")
    (ws / "untracked.txt").write_text("loose\n")
    (ws / "payload.bin").write_bytes(bytes(range(256)))
    return ws


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    group = tmp_path / "groups" / "argus-pool-abcdef01"
    ws = _wip_workspace(group)
    recovery = tmp_path / "recovery"
    recovery.mkdir(mode=0o700)
    return group, ws, recovery


def test_round_trip_local_commit_staged_unstaged_untracked_binary(
    layout: tuple[Path, Path, Path],
) -> None:
    group, ws, recovery = layout
    head = git(ws, "rev-parse", "HEAD")
    source_status = git(ws, "status", "--porcelain")
    archive = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    manifest = read_manifest(archive)
    assert manifest["kind"] == "task_workspace_preservation"
    assert manifest["has_wip"] is True
    assert manifest["provenance"]["task_id"] == TASK_ID

    dest = group / "task-workspaces" / str(uuid.uuid4())
    restore_task_workspace(
        archive,
        dest,
        Git(),
        expect=RestoreExpect(task_id=TASK_ID, repository_url=REPO, branch=BRANCH),
    )
    assert (dest / "tracked.txt").read_text() == "committed\nunstaged\n"
    assert (dest / "staged.txt").read_text() == "staged\n"
    assert (dest / "untracked.txt").read_text() == "loose\n"
    assert (dest / "payload.bin").read_bytes() == bytes(range(256))
    assert git(dest, "rev-parse", "HEAD") == head
    assert git(dest, "status", "--porcelain") == source_status


def test_preserve_is_read_only_on_source(layout: tuple[Path, Path, Path]) -> None:
    group, ws, recovery = layout
    before_status = git(ws, "status", "--porcelain")
    before_head = git(ws, "rev-parse", "HEAD")
    preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    assert git(ws, "status", "--porcelain") == before_status
    assert git(ws, "rev-parse", "HEAD") == before_head


def test_corrupt_artifact_refuses_verify_list_and_restore(
    layout: tuple[Path, Path, Path],
) -> None:
    group, _ws, recovery = layout
    archive = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    bundle = next(archive.glob("repo-0.bundle"))
    bundle.write_bytes(bundle.read_bytes() + b"\n")
    with pytest.raises(wa.ArchiveError):
        verify_preservation(archive)
    assert list_preservations(recovery, TASK_ID) == []
    dest = group / "task-workspaces" / str(uuid.uuid4())
    with pytest.raises(wa.ArchiveError):
        restore_task_workspace(archive, dest, Git())


def test_missing_manifest_digest_refuses(layout: tuple[Path, Path, Path]) -> None:
    group, _ws, recovery = layout
    archive = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    (archive / MANIFEST_DIGEST).unlink()
    with pytest.raises(wa.ArchiveError, match="manifest_digest_missing"):
        verify_preservation(archive)


def test_task_mismatch_refuses_restore(layout: tuple[Path, Path, Path]) -> None:
    group, _ws, recovery = layout
    archive = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    dest = group / "task-workspaces" / str(uuid.uuid4())
    with pytest.raises(wa.ArchiveError, match="provenance_task_mismatch"):
        restore_task_workspace(
            archive,
            dest,
            Git(),
            expect=RestoreExpect(
                task_id=OTHER_TASK, repository_url=REPO, branch=task_branch(OTHER_TASK)
            ),
        )


def test_destination_exists_refuses_and_leaves_untouched(
    layout: tuple[Path, Path, Path],
) -> None:
    group, _ws, recovery = layout
    archive = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    dest = group / "task-workspaces" / str(uuid.uuid4())
    dest.mkdir(parents=True)
    marker = dest / "keep.txt"
    marker.write_text("original\n")
    with pytest.raises(wa.ArchiveError, match="destination_exists"):
        restore_task_workspace(archive, dest, Git())
    assert marker.read_text() == "original\n"
    assert list(dest.iterdir()) == [marker]


def test_list_newest_first_omits_unverified(layout: tuple[Path, Path, Path]) -> None:
    group, ws, recovery = layout
    first = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    (ws / "extra.txt").write_text("more\n")
    second = preserve_task_workspace(
        group, TASK_ID, recovery, _provenance(attempt=2), Git()
    )
    # Force lexicographic newest-first order independent of same-second ids.
    older = recovery / TASK_ID / "20261128000000-aaaaaaaaaaaa"
    newer = recovery / TASK_ID / "20261129120000-bbbbbbbbbbbb"
    first.rename(older)
    second.rename(newer)
    listed = list_preservations(recovery, TASK_ID)
    assert [r["preservation_id"] for r in listed] == [newer.name, older.name]

    bundle = next(newer.glob("repo-0.bundle"))
    bundle.write_bytes(bundle.read_bytes() + b"x")
    listed = list_preservations(recovery, TASK_ID)
    assert [r["preservation_id"] for r in listed] == [older.name]


def test_preserve_refuses_non_canonical_id_and_missing_workspace(
    tmp_path: Path,
) -> None:
    group = tmp_path / "g"
    group.mkdir()
    recovery = tmp_path / "r"
    recovery.mkdir()
    with pytest.raises(wa.ArchiveError, match="invalid_task_id"):
        preserve_task_workspace(
            group,
            "NOT-A-UUID",
            recovery,
            _provenance(task_id="NOT-A-UUID"),
            Git(),
        )
    with pytest.raises(wa.ArchiveError, match="workspace_missing"):
        preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())


@pytest.mark.parametrize(
    ("instance_id", "pool_name"),
    [
        ("../../etc", "nc"),
        ("/etc/passwd", "nc"),
        ("8698f6d7-7fd6-4669-bf5a-b6d1c84c2e84/../x", "nc"),
        ("8698f6d7-7fd6-4669-bf5a-b6d1c84c2e84", "../pool"),
        ("8698f6d7-7fd6-4669-bf5a-b6d1c84c2e84", "a/b"),
    ],
)
def test_resolve_paths_refuses_traversal_from_the_request_body(
    tmp_path: Path, instance_id: str, pool_name: str
) -> None:
    """`source_instance_id` is user input: it must name one directory under instances_root."""
    from argus_api.tasks import workspace_recovery as wr

    root = tmp_path / "instances"
    with pytest.raises(wr.ValidationFailedError):
        wr.resolve_paths(str(root), pool_name, instance_id, TASK_ID)


def test_resolve_paths_accepts_a_pool_name_at_the_length_limit(tmp_path: Path) -> None:
    """A legal 40-character pool name must still resolve (the group folder is longer)."""
    from argus_api.tasks import workspace_recovery as wr

    pool_name = "p" * 40
    instance_id = "8698f6d7-7fd6-4669-bf5a-b6d1c84c2e84"
    group = wr.nanoclaw_group_folder(pool_name, instance_id)
    base = tmp_path / "instances" / instance_id / "groups" / group
    (base / "task-workspaces" / TASK_ID).mkdir(parents=True)
    resolved, workspace = wr.resolve_paths(
        str(tmp_path / "instances"), pool_name, instance_id, TASK_ID
    )
    assert resolved == base
    assert workspace == base / "task-workspaces" / TASK_ID


def test_no_wip_preserve_succeeds(tmp_path: Path) -> None:
    group = tmp_path / "groups" / "argus-pool-abcdef01"
    ws = group / task_workspace_rel(TASK_ID)
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", BRANCH)
    git(ws, "remote", "add", "origin", REPO)
    (ws / "a.txt").write_text("only\n")
    git(ws, "add", "a.txt")
    git(ws, "commit", "-q", "-m", "pushed shape")
    # Make the commit reachable from a remote-tracking ref so it is not WIP.
    git(ws, "update-ref", "refs/remotes/origin/" + BRANCH, "HEAD")
    recovery = tmp_path / "recovery"
    recovery.mkdir(mode=0o700)
    archive = preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    manifest = read_manifest(archive)
    assert manifest["has_wip"] is False
    listed = list_preservations(recovery, TASK_ID)
    assert len(listed) == 1 and listed[0]["has_wip"] is False


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app, headers=ADMIN) as c:
        yield c


def test_api_admin_preserve_then_manager_list(
    client: TestClient, tmp_path: Path
) -> None:
    """One focused route test: admin preserve, then manager list."""
    # Pool option paths are length-capped; keep the on-disk root short.
    short = Path("/tmp") / f"wr{uuid.uuid4().hex[:8]}"
    short.mkdir(mode=0o700)
    instances = short / "i"
    recovery = short / "r"
    recovery.mkdir(mode=0o700)
    pool_name = "nc"
    group = (
        instances
        / INSTANCE
        / "groups"
        / f"argus-{pool_name}-{INSTANCE.replace('-', '')[:8]}"
    )

    created = client.post("/api/tasks", json={"project": "demo", "title": "recover me"})
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]
    # Point the demo project at a repository so preserve has an identity.
    assert (
        client.put(
            "/api/projects/demo",
            json={"name": "Demo", "repository_url": REPO},
        ).status_code
        == 200
    )

    ws = group / "task-workspaces" / task_id
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", task_branch(task_id))
    git(ws, "remote", "add", "origin", REPO)
    (ws / "work.txt").write_text("wip\n")
    git(ws, "add", "work.txt")
    git(ws, "commit", "-q", "-m", "wip")

    db = client.app.state.db

    async def setup() -> None:
        async with db.write() as tx:
            await fleet.upsert_pool(
                tx,
                pool_name,
                PoolUpsert(
                    runtime="nanoclaw",
                    image="h:1",
                    max_replicas=1,
                    nanoclaw=NanoclawOptions(
                        install_dir="/opt/nc",
                        instances_root=str(instances),
                        agent_image="a:1",
                        workspace_recovery_dir=str(recovery),
                    ),
                ),
                "admin:test",
            )
            now = tx.now.isoformat()
            await tx.conn.execute(
                "INSERT INTO instances (id, pool, provider_ref, state, created_at)"
                " VALUES (?, ?, ?, 'running', ?)",
                (INSTANCE, pool_name, "ref-1", now),
            )
            agent_id = "agent-wsr"
            await tx.conn.execute(
                "INSERT INTO agents (id, name, role, instance_id, capabilities, state,"
                " last_heartbeat_at, created_at) VALUES (?, ?, 'worker', ?, '[]',"
                " 'active', ?, ?)",
                (agent_id, agent_id, INSTANCE, now, now),
            )
            await tx.conn.execute(
                "INSERT INTO task_attempts (task_id, attempt, agent_id, claimed_at,"
                " definition) VALUES (?, 1, ?, ?, '{}')",
                (task_id, agent_id, now),
            )

    client.portal.call(setup)

    res = client.post(
        f"/api/tasks/{task_id}/workspace-preservations",
        json={"attempt": 1, "source_instance_id": INSTANCE},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["task_id"] == task_id
    assert body["has_wip"] is True
    assert body["preservation_id"]

    listed = client.get(f"/api/tasks/{task_id}/workspace-preservations")
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert len(rows) == 1
    assert rows[0]["preservation_id"] == body["preservation_id"]
    assert rows[0]["has_wip"] is True

    import shutil

    shutil.rmtree(short, ignore_errors=True)


def test_native_pool_preserve_and_list_without_an_instance(
    client: TestClient,
) -> None:
    """A native worker (no instance row) recovers through the launcher's pool."""
    short = Path("/tmp") / f"wr{uuid.uuid4().hex[:8]}"
    short.mkdir(mode=0o700)
    ws_root = short / "w"
    recovery = short / "r"
    recovery.mkdir(mode=0o700)

    created = client.post("/api/tasks", json={"project": "demo", "title": "native"})
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]
    assert (
        client.put(
            "/api/projects/demo", json={"name": "Demo", "repository_url": REPO}
        ).status_code
        == 200
    )
    db = client.app.state.db

    async def attempt(worker: dict[str, object] | None) -> None:
        async with db.write() as tx:
            if worker is not None:
                # The pool body `argus worker setup --native` and `migrate` send.
                await fleet.upsert_pool(
                    tx,
                    "native",
                    PoolUpsert.model_validate(
                        {
                            "runtime": "worker",
                            "image": "h:1",
                            "capabilities": ["repository:write", "task-inputs"],
                            "desired_replicas": 0,
                            "max_replicas": 1,
                            "template": "native-worker",
                            "worker": worker,
                        }
                    ),
                    "admin:test",
                )
            now = tx.now.isoformat()
            await tx.conn.execute(
                "INSERT OR IGNORE INTO agents (id, name, role, instance_id,"
                " capabilities, state, last_heartbeat_at, created_at) VALUES"
                " ('agent-native', 'agent-native', 'worker', NULL, '[]', 'active',"
                " ?, ?)",
                (now, now),
            )
            await tx.conn.execute(
                "INSERT OR IGNORE INTO task_attempts (task_id, attempt, agent_id,"
                " claimed_at, definition) VALUES (?, 1, 'agent-native', ?, '{}')",
                (task_id, now),
            )

    # Without a recovery store the pool still refuses (the old behaviour).
    client.portal.call(attempt, {"workspaces_root": str(ws_root), "agent_image": "a:1"})
    refused = client.get(f"/api/tasks/{task_id}/workspace-preservations")
    assert refused.status_code == 422, refused.text
    assert "not configured" in refused.text

    client.portal.call(
        attempt,
        {
            "workspaces_root": str(ws_root),
            "agent_image": "a:1",
            "checkpoint_dir": str(short / "c"),
            "workspace_recovery_dir": str(recovery),
            "keep_alive": True,
        },
    )
    assert client.get(f"/api/tasks/{task_id}/workspace-preservations").json() == []

    # The launcher names the native instance `native`.
    ws = ws_root / "native" / "task-workspaces" / task_id
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", task_branch(task_id))
    git(ws, "remote", "add", "origin", REPO)
    (ws / "work.txt").write_text("wip\n")
    git(ws, "add", "work.txt")
    git(ws, "commit", "-q", "-m", "wip")

    res = client.post(
        f"/api/tasks/{task_id}/workspace-preservations", json={"attempt": 1}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["has_wip"] is True
    listed = client.get(f"/api/tasks/{task_id}/workspace-preservations")
    assert listed.status_code == 200, listed.text
    assert [r["preservation_id"] for r in listed.json()] == [body["preservation_id"]]

    import shutil

    shutil.rmtree(short, ignore_errors=True)


def test_preserve_never_writes_a_checkpoint(
    layout: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    """Spec 3.9: preserve and checkpoints stay independent."""
    from argus_api.fleet.task_workspace_recovery import main

    group, _ws, recovery = layout
    checkpoints = tmp_path / "checkpoints"
    (checkpoints / TASK_ID).mkdir(parents=True)
    (checkpoints / TASK_ID / "keep").write_text("x")
    before = sorted(p.relative_to(checkpoints) for p in checkpoints.rglob("*"))
    stat = (checkpoints / TASK_ID / "keep").stat().st_mtime_ns

    preserve_task_workspace(group, TASK_ID, recovery, _provenance(), Git())
    prov = tmp_path / "prov.json"
    prov.write_text(json.dumps(_provenance(attempt=2).to_json()))
    assert main(["preserve", str(group), TASK_ID, str(recovery), str(prov)]) == 0

    assert sorted(p.relative_to(checkpoints) for p in checkpoints.rglob("*")) == before
    assert (checkpoints / TASK_ID / "keep").stat().st_mtime_ns == stat
