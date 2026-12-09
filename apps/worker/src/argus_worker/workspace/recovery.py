"""Cross-instance task workspace preservation restore (task-workspace-recovery spec).

Port of `integrations/nanoclaw/argus-workspace-recovery.ts`. Runs after checkpoint
restore and before the prior-workspace fence when a shared recovery store is mounted.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from argus_core.continuation import EffectiveContinuation

from argus_worker.workspace.checkout import (
    TASK_WORKSPACES_DIR,
    PreservationProof,
    task_branch,
    task_workspace_path,
)
from argus_worker.workspace.git import GitRunner, default_git
from argus_worker.workspace.repository import same_repository_remote

if TYPE_CHECKING:
    from argus_core.tasks import ClaimedTask

    from argus_worker.api_client import ArgusClient

log = logging.getLogger(__name__)

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TAR_TIMEOUT_S = 30.0
_PRIOR_UNAVAILABLE = "env_workspace_prior_unavailable"

Manifest = dict[str, Any]


@dataclass(frozen=True)
class PreservationRestoreResult:
    ok: bool
    restored: bool = False
    preservation_id: str | None = None
    proof: PreservationProof | None = None
    reason: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class _Verified:
    id: str
    dir: Path
    manifest: Manifest
    digest: str


def _refuse(error: str) -> PreservationRestoreResult:
    return PreservationRestoreResult(ok=False, reason=_PRIOR_UNAVAILABLE, error=error)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _repo0(manifest: Manifest) -> Manifest:
    repos = manifest.get("repos")
    if isinstance(repos, list) and repos and isinstance(repos[0], dict):
        return repos[0]
    return {}


def _provenance(manifest: Manifest) -> Manifest:
    prov = manifest.get("provenance")
    return prov if isinstance(prov, dict) else {}


def _artifacts(repo: Manifest) -> list[Manifest]:
    arts = repo.get("artifacts")
    if not isinstance(arts, list):
        return []
    return [a for a in arts if isinstance(a, dict)]


def _verify_archive(archive_dir: Path) -> tuple[Manifest, str]:
    try:
        text = (archive_dir / "manifest.json").read_bytes().decode(errors="replace")
    except OSError as err:
        raise ValueError("manifest unreadable") from err
    try:
        manifest = json.loads(text)
    except ValueError as err:
        raise ValueError("manifest invalid") from err
    if not isinstance(manifest, dict) or manifest.get("kind") != (
        "task_workspace_preservation"
    ):
        raise ValueError("not a preservation")
    try:
        expected = (archive_dir / "manifest.sha256").read_text().strip()
    except OSError as err:
        raise ValueError("manifest digest missing") from err
    digest = hashlib.sha256(text.encode()).hexdigest()
    if digest != expected:
        raise ValueError("manifest digest mismatch")
    task_id = _provenance(manifest).get("task_id")
    if not isinstance(task_id, str) or not _UUID.fullmatch(task_id):
        raise ValueError("invalid provenance task id")
    for art in _artifacts(_repo0(manifest)):
        name = art.get("name")
        if not isinstance(name, str) or "/" in name or name in ("", ".", ".."):
            raise ValueError("unsafe artifact name")
        path = archive_dir / name
        if path.stat().st_size != art.get("bytes"):
            raise ValueError(f"size mismatch on {name}")
        if _sha256_file(path) != art.get("sha256"):
            raise ValueError(f"hash mismatch on {name}")
    return manifest, digest


def _list_verified(recovery_root: str, task_id: str) -> list[_Verified]:
    base = Path(recovery_root) / task_id
    try:
        entries = os.listdir(base)
    except OSError:
        return []
    out: list[_Verified] = []
    for entry in sorted((e for e in entries if not e.startswith(".")), reverse=True):
        directory = base / entry
        try:
            if directory.is_symlink() or not directory.is_dir():
                continue
            manifest, digest = _verify_archive(directory)
        except (OSError, ValueError):
            continue
        out.append(_Verified(entry, directory, manifest, digest))
    return out


def _artifact_map(repo: Manifest) -> dict[str, str]:
    # repo-0.bundle -> bundle; repo-0.staged.patch -> staged.patch; and so on.
    return {
        ".".join(str(a["name"]).split(".")[1:]): str(a["name"])
        for a in _artifacts(repo)
        if "name" in a
    }


async def _tar(args: list[str]) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            "tar",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as err:
        raise RuntimeError("tar unavailable") from err
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), _TAR_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise RuntimeError("untracked archive unreadable")
    return out.decode(errors="replace")


async def _validate_tar_members(tar_path: Path) -> list[str]:
    names = [n for n in (await _tar(["-tf", str(tar_path), "--"])).split("\n") if n]
    for name in names:
        parts = name.split("/")
        # A leading "-" would be read as a tar option when the name is passed as argv.
        if name.startswith(("/", "-")) or ".." in parts or "" in parts:
            raise ValueError("unsafe untracked path")
    return names


async def _extract_tar(tar_path: Path, dest: Path) -> None:
    names = await _validate_tar_members(tar_path)
    # Refuse non-regular members (only regular files and symlinks are extracted).
    listing = await _tar(["-tvf", str(tar_path), "--"])
    for line in (ln for ln in listing.split("\n") if ln):
        if line[0] not in ("-", "l"):
            raise ValueError("unsafe untracked member type")
    if not names:
        return
    # `--` ends option parsing: no member name is ever read as a tar option.
    await _tar(["-xf", str(tar_path), "-C", str(dest), "--no-wildcards", "--", *names])


async def _rebuild(
    git: GitRunner, tmp: Path, ceiling: str, archive_dir: Path, manifest: Manifest
) -> None:
    repo = _repo0(manifest)
    arts = _artifact_map(repo)
    branch = manifest.get("branch") or repo.get("branch") or None
    head = repo.get("head") or None
    cwd = str(tmp)

    await git(["init", "-q", "--template="], cwd, ceiling)
    if branch:
        await git(["symbolic-ref", "HEAD", f"refs/heads/{branch}"], cwd, ceiling)

    if bundle := arts.get("bundle"):
        await git(
            [
                "fetch",
                "--update-head-ok",
                str(archive_dir / bundle),
                "refs/*:refs/*",
            ],
            cwd,
            ceiling,
        )
    if head:
        await git(["reset", "-q", "--hard"], cwd, ceiling)
        if await git(["rev-parse", "HEAD"], cwd, ceiling) != head:
            raise ValueError("restored HEAD does not match the preservation")
        diff = [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--name-only",
            "-z",
        ]
        staged = await git([*diff, "--cached"], cwd, ceiling)
        unstaged = await git(diff, cwd, ceiling)
        if staged or unstaged:
            raise ValueError("restored tree is dirty against HEAD")

    if staged_patch := arts.get("staged.patch"):
        await git(
            ["apply", "--index", "--binary", str(archive_dir / staged_patch)],
            cwd,
            ceiling,
        )
    if unstaged_patch := arts.get("unstaged.patch"):
        await git(
            ["apply", "--binary", str(archive_dir / unstaged_patch)], cwd, ceiling
        )
    if untracked := arts.get("untracked.tar"):
        await _extract_tar(archive_dir / untracked, tmp)

    if head and await git(["rev-parse", "HEAD"], cwd, ceiling) != head:
        raise ValueError("restored HEAD does not match the preservation")


def _claim_refusal(
    manifest: Manifest, *, task_id: str, repository_url: str, attempt: int
) -> str | None:
    prov = _provenance(manifest)
    if prov.get("task_id") != task_id:
        return "preservation task id does not match this claim"
    recorded = manifest.get("repository_url")
    if not recorded or not same_repository_remote(str(recorded), repository_url):
        return "a preservation exists for another repository URL"
    branch = manifest.get("branch")
    if branch and branch != task_branch(task_id):
        return "a preservation exists for another branch"
    recorded_attempt = prov.get("attempt")
    if (
        isinstance(recorded_attempt, bool)
        or not isinstance(recorded_attempt, int | float)
        or recorded_attempt >= attempt
    ):
        return "preservation attempt is not older than this claim"
    return None


def _prepare_root(group_dir: str, ws: Path) -> tuple[Path | None, str | None]:
    """The real workspaces root, or an error string; also refuses an existing ws."""
    root = ws.parent
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as err:
        return None, f"workspaces root unavailable: {err}"[:150]
    try:
        real_root = root.resolve(strict=True)
        group_real = Path(group_dir).resolve(strict=True)
        if real_root != group_real / TASK_WORKSPACES_DIR:
            return None, "the workspace root resolves outside task-workspaces"
    except OSError as err:
        return None, f"workspace path check failed: {err}"[:150]
    if os.path.lexists(ws):
        return None, "the task workspace already exists; a preservation was not applied"
    return real_root, None


async def restore_workspace_preservation(
    group_dir: str,
    recovery_root: str,
    task_id: str,
    repository_url: str,
    attempt: int,
    *,
    git: GitRunner = default_git,
) -> PreservationRestoreResult:
    """Rebuild the task workspace from the newest verified preservation, if any.

    `ok=True, restored=False` when there is nothing to restore; `ok=False` with reason
    `env_workspace_prior_unavailable` when a preservation exists but must not be
    applied (fail closed).
    """
    if not recovery_root.strip():
        return PreservationRestoreResult(ok=True, restored=False)
    if not _UUID.fullmatch(task_id):
        return _refuse("task id must be a canonical lowercase UUID")

    candidates = await asyncio.to_thread(_list_verified, recovery_root.strip(), task_id)
    # Newest verified first; corrupt directories are already omitted. The first
    # verified entry must match this claim or the restore refuses.
    if not candidates:
        return PreservationRestoreResult(ok=True, restored=False)
    chosen = candidates[0]
    bad = _claim_refusal(
        chosen.manifest,
        task_id=task_id,
        repository_url=repository_url,
        attempt=attempt,
    )
    if bad:
        return _refuse(bad)

    ws = Path(task_workspace_path(group_dir, task_id))
    real_root, problem = await asyncio.to_thread(_prepare_root, group_dir, ws)
    if problem is not None or real_root is None:
        return _refuse(problem or "workspace path check failed")

    tmp = real_root / f".tmp-restore-{task_id}-{secrets.token_hex(4)}"
    try:
        await asyncio.to_thread(tmp.mkdir, mode=0o700)
        # Re-verify immediately before applying.
        manifest, digest = await asyncio.to_thread(_verify_archive, chosen.dir)
        prov = _provenance(manifest)
        if prov.get("task_id") != task_id:
            return _refuse("preservation task id does not match this claim")
        bad = _claim_refusal(
            manifest, task_id=task_id, repository_url=repository_url, attempt=attempt
        )
        if bad:
            return _refuse(bad)
        await _rebuild(git, tmp, str(real_root), chosen.dir, manifest)
        await asyncio.to_thread(os.rename, tmp, ws)
        proof = PreservationProof(
            task_id=task_id,
            attempt=int(prov["attempt"]),
            preservation_id=chosen.id,
            manifest_sha256=digest,
            repository_url=str(manifest["repository_url"]),
            branch=str(manifest.get("branch") or task_branch(task_id)),
        )
        return PreservationRestoreResult(
            ok=True, restored=True, preservation_id=chosen.id, proof=proof
        )
    except Exception as err:
        await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)
        return _refuse(f"preservation restore failed: {err}"[:200])


async def restore_if_needed(
    client: "ArgusClient",
    task: "ClaimedTask",
    *,
    group_dir: str | None,
    recovery_root: str | None,
    workspace_existed: bool = False,
    restored_from_checkpoint: bool = False,
    preservation_ref: Callable[[str, str], str] | None = None,
    git: GitRunner = default_git,
) -> PreservationRestoreResult | None:
    """The `workspacePreflight` preservation step (argus.ts).

    None when the step does not apply: no repository:write capability, no recovery
    root or group dir, attempt <= 1, the workspace already existed, or a checkpoint
    restore already produced one. Otherwise the restore result; a failed result must
    be surfaced by the caller as a workspace failure. A restore is recorded as a WIP
    observation, best effort: the restore stands even when Argus cannot be told.
    """
    repository_url = task.project_repository
    if (
        not repository_url
        or "repository:write" not in task.required_capabilities
        or not (recovery_root or "").strip()
        or not group_dir
        or task.attempt <= 1
        or workspace_existed
        or restored_from_checkpoint
    ):
        return None
    result = await restore_workspace_preservation(
        group_dir,
        recovery_root or "",
        task.id,
        repository_url,
        task.attempt,
        git=git,
    )
    if not (result.ok and result.restored):
        return result
    log.info(
        "Restored preserved task workspace",
        extra={"task": task.id, "preservation": result.preservation_id},
    )
    sha = result.proof.manifest_sha256 if result.proof else None
    if result.preservation_id and sha:
        if preservation_ref is None:
            from argus_worker.workspace.checkpoint import (
                preservation_ref as default_ref,
            )

            preservation_ref = default_ref
        try:
            answer = await client.observe_wip(
                task.id,
                task.attempt,
                f"Workspace restored from preservation {result.preservation_id}.",
                preservation_ref(result.preservation_id, sha),
            )
            if answer.get("continuation"):
                task.continuation = EffectiveContinuation.model_validate(
                    answer["continuation"]
                )
        except Exception as err:
            log.warning(
                "Could not record the preservation restore; the workspace stays "
                "restored: task=%s err=%s",
                task.id,
                err,
            )
    return result
