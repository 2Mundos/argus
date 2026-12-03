"""Node-local preservation of one task workspace (task-workspace-recovery.spec.md).

Preserves read-only into a hash-verified archive. Restore into a fresh workspace
is performed by the NanoClaw channel in TypeScript; this module keeps a CLI
restore for operators on the API host. Synchronous filesystem and git work only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_api.fleet import workspace_archive as wa
from argus_api.fleet.workspace_archive import ArchiveError, Git, Scan, scan
from argus_api.fleet.workspace_restore import restore as restore_archive

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PRESERVATION_ID = re.compile(r"^[0-9]{14}-[0-9a-f]{12}$")
PRESERVATION_FORMAT = 1
DEFAULT_MAX_PRESERVATIONS = 3
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
TASK_WORKSPACES = "task-workspaces"
MANIFEST_DIGEST = "manifest.sha256"


@dataclass(frozen=True)
class Provenance:
    task_id: str
    attempt: int
    claim_id: int | None
    agent_id: str
    owner_node_id: str | None
    source_instance_id: str
    repository_url: str
    branch: str
    preserved_at: str
    preserved_by: str

    def to_json(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True)
class RestoreExpect:
    task_id: str
    repository_url: str
    branch: str
    claim_id: int | None = None


def task_workspace_rel(task_id: str) -> str:
    if not UUID.match(task_id):
        raise ArchiveError("invalid_task_id")
    return f"{TASK_WORKSPACES}/{task_id}"


def new_preservation_id(now: datetime | None = None) -> str:
    at = now or datetime.now(UTC)
    return f"{at.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:12]}"


def manifest_sha256(archive_dir: Path) -> str:
    nbytes = (archive_dir / "manifest.json").read_bytes()
    return hashlib.sha256(nbytes).hexdigest()


def _write_manifest_digest(archive_dir: Path, manifest_bytes: bytes) -> None:
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    path = archive_dir / MANIFEST_DIGEST
    path.write_text(f"{digest}\n", encoding="ascii")
    os.chmod(path, 0o600)


def _verify_manifest_digest(archive_dir: Path) -> None:
    manifest_path = archive_dir / "manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    digest_path = archive_dir / MANIFEST_DIGEST
    if not digest_path.is_file():
        raise ArchiveError("manifest_digest_missing")
    expected = digest_path.read_text(encoding="ascii").strip()
    if hashlib.sha256(manifest_bytes).hexdigest() != expected:
        raise ArchiveError("manifest_digest_mismatch")


def _assert_restore_expect(manifest: dict[str, Any], expect: RestoreExpect) -> None:
    prov = manifest.get("provenance") or {}
    if prov.get("task_id") != expect.task_id:
        raise ArchiveError("provenance_task_mismatch")
    if manifest.get("repository_url") != expect.repository_url:
        raise ArchiveError("provenance_repository_mismatch")
    branch = manifest.get("branch")
    if branch and branch != expect.branch:
        raise ArchiveError("provenance_branch_mismatch")
    if expect.claim_id is not None:
        claim = prov.get("claim_id")
        if claim is None or claim != expect.claim_id:
            raise ArchiveError("provenance_claim_mismatch")


def verify_preservation(archive_dir: Path) -> dict[str, Any]:
    """Re-hash every artifact and the manifest digest; return the manifest."""
    try:
        manifest = wa.verify(archive_dir)
    except ArchiveError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ArchiveError("archive_error", str(exc)) from exc
    if manifest.get("kind") != "task_workspace_preservation":
        raise ArchiveError("not_preservation")
    _verify_manifest_digest(archive_dir)
    prov = manifest.get("provenance") or {}
    task_id = prov.get("task_id")
    if not isinstance(task_id, str) or not UUID.match(task_id):
        raise ArchiveError("invalid_task_id")
    return manifest


def preserve_task_workspace(
    group_dir: Path,
    task_id: str,
    recovery_root: Path,
    provenance: Provenance,
    git: Git,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> Path:
    """Archive the task workspace under `group_dir`; return the archive directory.

    Scans only `<group_dir>/task-workspaces/<task_id>` (never sibling tasks).
    Read-only on the source tree.
    """
    if provenance.task_id != task_id:
        raise ArchiveError("provenance_mismatch")
    task_workspace_rel(task_id)
    group = Path(os.path.abspath(group_dir))
    workspace = group / TASK_WORKSPACES / task_id
    if not workspace.is_dir():
        raise ArchiveError("workspace_missing")
    scanned = scan(workspace, git)
    repos = [r for r in scanned.repos if r.rel == "."]
    if not repos:
        raise ArchiveError("workspace_missing")
    if len(repos) > 1:
        raise ArchiveError("workspace_ambiguous")
    filtered = Scan(repos, scanned.cache_dirs)
    preservation_id = new_preservation_id()
    created_at = provenance.preserved_at
    recovery_root.mkdir(parents=True, exist_ok=True)
    archive_dir = wa.archive(
        workspace,
        filtered,
        recovery_root,
        task_id,
        preservation_id,
        created_at,
        git,
        max_bytes=max_bytes,
    )
    manifest = wa.verify(archive_dir)
    branch = repos[0].branch or provenance.branch
    has_wip = bool(repos[0].has_wip)
    manifest["format"] = PRESERVATION_FORMAT
    manifest["kind"] = "task_workspace_preservation"
    manifest["provenance"] = provenance.to_json()
    manifest["repository_url"] = provenance.repository_url
    manifest["branch"] = branch
    manifest["has_wip"] = has_wip
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode()
    manifest_path = archive_dir / "manifest.json"
    manifest_path.write_bytes(manifest_bytes)
    _write_manifest_digest(archive_dir, manifest_bytes)
    verify_preservation(archive_dir)
    return archive_dir


def list_preservations(recovery_root: Path, task_id: str) -> list[dict[str, Any]]:
    """Newest-first summary of verified preservations; incomplete dirs omitted."""
    task_workspace_rel(task_id)
    base = recovery_root / task_id
    if not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(base.iterdir(), reverse=True):
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            manifest = verify_preservation(child)
            prov = manifest.get("provenance") or {}
            if prov.get("task_id") != task_id:
                continue
            out.append(
                {
                    "preservation_id": child.name,
                    "verified": True,
                    "manifest_sha256": manifest_sha256(child),
                    "attempt": prov.get("attempt"),
                    "claim_id": prov.get("claim_id"),
                    "agent_id": prov.get("agent_id"),
                    "source_instance_id": prov.get("source_instance_id"),
                    "preserved_at": prov.get("preserved_at"),
                    "has_wip": bool(manifest.get("has_wip", False)),
                    "branch": manifest.get("branch"),
                }
            )
        except ArchiveError:
            continue
    return out


def _task_store(recovery_root: Path, task_id: str) -> Path | None:
    """`<recovery_root>/<task id>` when it is a real directory under an absolute
    root; None otherwise (relative root, bad id, symlink or missing: nothing to do)."""
    if not os.path.isabs(recovery_root) or not UUID.match(task_id):
        return None
    base = Path(os.path.abspath(recovery_root)) / task_id
    if base.is_symlink() or not base.is_dir():
        return None
    return base


def _remove(base: Path, name: str) -> bool:
    child = base / name
    if child.is_symlink() or not child.is_dir():
        return False
    shutil.rmtree(child, ignore_errors=True)
    return not child.exists()


def prune_preservations(
    recovery_root: Path, task_id: str, keep: int = DEFAULT_MAX_PRESERVATIONS
) -> list[str]:
    """Keep the `keep` newest verified preservations of a task; delete older verified
    ones and return their ids. Unverified directories are neither counted nor removed."""
    base = _task_store(recovery_root, task_id)
    if base is None:
        return []
    verified = [
        r["preservation_id"] for r in list_preservations(recovery_root, task_id)
    ]
    return [
        name
        for name in verified[max(keep, 1) :]
        if PRESERVATION_ID.match(name) and _remove(base, name)
    ]


def delete_task_preservations(recovery_root: Path, task_id: str) -> list[str]:
    """Delete the whole `<recovery_root>/<task id>` tree (verified or not) and return
    the ids of the preservation directories that were in it."""
    base = _task_store(recovery_root, task_id)
    if base is None:
        return []
    ids = sorted(
        c.name
        for c in base.iterdir()
        if c.is_dir() and not c.is_symlink() and PRESERVATION_ID.match(c.name)
    )
    shutil.rmtree(base, ignore_errors=True)
    return ids


def read_manifest(archive_dir: Path) -> dict[str, Any]:
    return verify_preservation(archive_dir)


def restore_task_workspace(
    archive_dir: Path,
    workspace_path: Path,
    git: Git | None = None,
    *,
    expect: RestoreExpect | None = None,
) -> str:
    """Restore one preservation into `workspace_path` (must not exist). Returns manifest sha256.

    Operator CLI on the API host; the NanoClaw channel restores in TypeScript.
    """
    manifest = read_manifest(archive_dir)
    if expect is not None:
        _assert_restore_expect(manifest, expect)
    workspace_path = Path(os.path.abspath(workspace_path))
    parent = workspace_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if workspace_path.exists():
        raise ArchiveError("destination_exists")
    staging = parent / f".tmp-restore-{workspace_path.name}-{uuid.uuid4().hex[:8]}"
    try:
        git = git or Git()
        restored = restore_archive(archive_dir, staging, git)
        if not restored:
            # No-WIP preservation: empty repo state — init from manifest alone.
            repo = (manifest.get("repos") or [None])[0]
            if not isinstance(repo, dict):
                raise ArchiveError("nothing_to_restore")
            staging.mkdir(parents=True, exist_ok=True)
            branch = manifest.get("branch") or repo.get("branch")
            git.run(["init", "-q", "--template=", str(staging)])
            if branch:
                git.run(
                    ["symbolic-ref", "HEAD", f"refs/heads/{branch}"],
                    cwd=staging,
                )
            os.rename(staging, workspace_path)
            return manifest_sha256(archive_dir)
        (candidate,) = restored
        if not candidate.is_dir():
            raise ArchiveError("restore_layout")
        workspace_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.rename(candidate, workspace_path)
        if staging.is_dir() and staging.resolve() != workspace_path.resolve():
            if not any(staging.iterdir()):
                staging.rmdir()
            else:
                wa._discard(staging)
    except Exception:
        wa._discard(staging)
        raise
    return manifest_sha256(archive_dir)


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if len(argv) < 2:
        print(
            "usage: task_workspace_recovery preserve|restore|verify|list …",
            file=sys.stderr,
        )
        return 2
    cmd, rest = argv[0], argv[1:]
    git = Git()
    try:
        if cmd == "preserve" and len(rest) == 4:
            prov = Provenance(**json.loads(Path(rest[3]).read_text()))
            path = preserve_task_workspace(
                Path(rest[0]), rest[1], Path(rest[2]), prov, git
            )
            prune_preservations(Path(rest[2]), rest[1])
            print(path)
            return 0
        if cmd == "restore" and len(rest) == 2:
            restore_task_workspace(Path(rest[0]), Path(rest[1]), git)
            return 0
        if cmd == "verify" and len(rest) == 1:
            read_manifest(Path(rest[0]))
            return 0
        if cmd == "list" and len(rest) == 2:
            for row in list_preservations(Path(rest[0]), rest[1]):
                print(json.dumps(row, sort_keys=True))
            return 0
    except (ArchiveError, OSError, ValueError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("usage error", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
