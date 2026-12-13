"""The stable per-task workspace (task workspace spec): a git repository at a fixed
path under the agent group directory, keyed by task id, prepared and checked on the
host before any model starts. It never pushes, repairs, resets or deletes, and
whatever is in an existing workspace is the task's work in progress. The one fetch is
`populate_unborn_workspace`, which gives a workspace that holds nothing its first
checkout (native worker spec 3.1).

Port of `integrations/nanoclaw/argus-workspace.ts`.
"""

import asyncio
import errno
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from argus_core.tasks import PriorWorkspace

from .git import GitError, GitRunner, GitTimeout, default_git
from .repository import (
    has_credentials,
    normalize_repository_url,
    same_repository_remote,
)

if TYPE_CHECKING:
    from .checkpoint import RestoreProof

CHECKPOINT_ID = re.compile(r"^\d{14}-[0-9a-f]{12}$")
MANIFEST_SHA256 = re.compile(r"^[0-9a-f]{64}$")

# Below the agent group directory; the session container sees it under /workspace/agent.
TASK_WORKSPACES_DIR = "task-workspaces"
# Commit-msg hook directory baked into the agent image (worker-lifecycle 3.8).
WORKER_GIT_HOOKS_PATH = "/usr/local/lib/argus/git-hooks"
CONTAINER_GROUP_DIR = "/workspace/agent"
DEFAULT_MAX_WORKSPACES = 200
MAX_NAMED_SHAS = 10
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

WorkspaceFailureReason = Literal[
    "env_workspace_unconfigured",
    "env_workspace_permission",
    "env_workspace_invalid",
    "env_workspace_remote_mismatch",
    "env_workspace_branch_mismatch",
    "env_workspace_unpreserved_commits",
    "env_workspace_limit",
    "env_workspace_prior_unverified",
    "env_workspace_prior_unavailable",
    "env_repository_unavailable",
]


@dataclass(frozen=True)
class WorkspaceReady:
    path: str
    container_path: str
    branch: str
    created: bool
    ok: Literal[True] = True


@dataclass(frozen=True)
class WorkspaceRefused:
    reason: WorkspaceFailureReason
    error: str
    ok: Literal[False] = False


WorkspaceResult = WorkspaceReady | WorkspaceRefused


@dataclass(frozen=True)
class WorkspaceCleanResult:
    """`ok` False: the workspace could not be verified (`error` says why and `reason`
    is `env_checkpoint_invalid`). `ok` True: `clean`, else `reason` names the work."""

    ok: bool
    clean: bool = False
    reason: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class PreservationProof:
    """Evidence that a node-local preservation restored one prior attempt's
    filesystem work."""

    task_id: str
    attempt: int  # provenance.attempt of the restored preservation
    preservation_id: str
    manifest_sha256: str  # sha256 of the verified manifest bytes
    repository_url: str
    branch: str


@dataclass(frozen=True)
class BranchProbe:
    exists: bool  # `refs/heads/<branch>` exists
    unpublished: list[str]  # commits on the branch and on no remote-tracking ref


@dataclass(frozen=True)
class ReviewedHead:
    """A reviewed PR head the task input names: `pr` and `head_sha` as written."""

    pr: Any
    head_sha: Any


@dataclass(frozen=True)
class FenceRefusal:
    reason: WorkspaceFailureReason
    error: str
    # Every unproven attempt has no checkpoint step or a `running` one: its report may
    # simply not have landed yet, so the caller may read the rows again first.
    pending: bool = False


@dataclass(frozen=True)
class ExpectedCheckpoint:
    id: str
    sha256: str


# A local name: these are a few stat calls on a local directory, not a blocking wait.
_realpath = os.path.realpath


def _check_task_id(task_id: str) -> None:
    if not _UUID.match(task_id):
        raise ValueError("task id must be a canonical lowercase UUID")


def task_workspace_path(group_dir: str, task_id: str) -> str:
    _check_task_id(task_id)
    return os.path.join(group_dir, TASK_WORKSPACES_DIR, task_id)


def task_workspace_container_path(task_id: str) -> str:
    _check_task_id(task_id)
    return f"{CONTAINER_GROUP_DIR}/{TASK_WORKSPACES_DIR}/{task_id}"


def task_branch(task_id: str) -> str:
    _check_task_id(task_id)
    return f"argus/task-{task_id[:8]}"


async def _git_ok(git: GitRunner, args: list[str], cwd: str, ceiling: str) -> str:
    """Stdout of a git command, or "" when it fails (a `.catch(() => "")`)."""
    try:
        return await git(args, cwd, ceiling)
    except Exception:
        return ""


async def _unpublished_commits(
    ws: str,
    ceiling: str,
    ref: str,
    git: GitRunner,
    forge_heads: Sequence[str] = (),
) -> list[str]:
    """Commits of `ref` that no remote-tracking ref reaches, i.e. work that exists only
    in this workspace. A repository with no remote-tracking refs holds every commit
    unpublished."""
    out = await git(
        ["rev-list", ref, "--not", "--remotes", *forge_heads, "--"], ws, ceiling
    )
    return [line for line in out.split("\n") if line]


async def probe_task_branch(
    path: str, branch: str, git: GitRunner = default_git
) -> BranchProbe:
    """Probe the task branch of the workspace at `path`. Read-only; raises when git
    fails."""
    ws = _realpath(path)
    ceiling = os.path.dirname(ws)
    ref = f"refs/heads/{branch}"
    try:
        await git(["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], ws, ceiling)
        exists = True
    except Exception:
        exists = False
    return BranchProbe(
        exists,
        await _unpublished_commits(ws, ceiling, ref, git) if exists else [],
    )


def branch_wip_claim(branch: str, probe: BranchProbe) -> dict[str, str]:
    """The continuation's WIP claim as git states it: whether the task branch exists in
    the workspace and which commits only the workspace holds. Replaces a previous
    agent's prose. `{summary, ref?}`."""
    prefix = "Checked in the task workspace with git:"
    if not probe.exists:
        return {
            "summary": f"{prefix} branch {branch} does not exist; no local commits "
            "from an earlier attempt are present. Any earlier claim of unpublished "
            "work is not backed by this workspace."
        }
    if not probe.unpublished:
        return {
            "summary": f"{prefix} branch {branch} exists and has no unpublished "
            "commits: every commit is on a remote-tracking ref."
        }
    named = ", ".join(probe.unpublished[:MAX_NAMED_SHAS])
    extra = len(probe.unpublished) - MAX_NAMED_SHAS
    more = f" and {extra} more" if extra > 0 else ""
    return {
        "summary": f"{prefix} branch {branch} has {len(probe.unpublished)} commit(s) "
        f"on no remote-tracking ref (unpublished): {named}{more}.",
        "ref": probe.unpublished[0],
    }


async def _stranded_commits(
    ws: str,
    ceiling: str,
    branch: str,
    head: str,
    git: GitRunner,
    forge_heads: Sequence[str] = (),
) -> list[str]:
    """Unpublished commits a refused retry would strand: those of the task branch, plus
    those of a detached HEAD. Empty when the task branch is gone or fully published."""
    found: dict[str, None] = {}
    ref = f"refs/heads/{branch}"
    if await _git_ok(
        git, ["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], ws, ceiling
    ):
        for sha in await _unpublished_commits(ws, ceiling, ref, git, forge_heads):
            found[sha] = None
    if not head and await _git_ok(
        git, ["rev-parse", "--verify", "-q", "HEAD^{commit}"], ws, ceiling
    ):
        for sha in await _unpublished_commits(ws, ceiling, "HEAD", git, forge_heads):
            found[sha] = None
    return list(found)


_PR_NUMBER = re.compile(r"^(?:#|.*/pull/)?(\d+)/?$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


def _reviewed_sha_and_number(reviewed: ReviewedHead | None) -> tuple[str, str] | None:
    if reviewed is None or not isinstance(reviewed.head_sha, str):
        return None
    sha = reviewed.head_sha.strip().lower()
    match = _PR_NUMBER.match(
        str(reviewed.pr if reviewed.pr is not None else "").strip()
    )
    if not _SHA.match(sha) or match is None:
        return None
    return sha, match.group(1)


async def _verified_forge_head(
    ws: str, ceiling: str, reviewed: ReviewedHead | None, git: GitRunner
) -> str | None:
    """The reviewed head as forge evidence, or None. A commit counts as published only
    when the forge advertises `refs/pull/<n>/head` (it survives a squash merge and
    branch deletion) at the reviewed head, or at a descendant this workspace holds.
    Anything unverifiable, including an unreachable forge, is no evidence."""
    parsed = _reviewed_sha_and_number(reviewed)
    if parsed is None:
        return None
    sha, num = parsed
    try:
        out = await git(["ls-remote", "origin", f"refs/pull/{num}/head"], ws, ceiling)
        parts = out.split("\n")[0].split()
        forge = parts[0] if parts else ""
        name = parts[1] if len(parts) > 1 else ""
        if name != f"refs/pull/{num}/head" or not _SHA.match(forge):
            return None
        if forge == sha:
            return sha
        await git(["merge-base", "--is-ancestor", sha, forge], ws, ceiling)
        return sha
    except Exception:
        return None


async def review_head_published(
    *,
    group_dir: str | None,
    task_id: str,
    repository_url: str | None,
    reviewed: ReviewedHead | None,
    git: GitRunner = default_git,
) -> bool:
    """Whether a review's earlier attempts can have left nothing behind: the forge shows
    the task branch and `refs/pull/<n>/head` both at the reviewed head, so a review that
    ran elsewhere published everything it could hold. Read-only, runs before any
    workspace exists, and fails closed: a missing branch, a different head, a
    credentialed URL or an unreachable forge is no proof."""
    if (
        not group_dir
        or not repository_url
        or has_credentials(repository_url)
        or reviewed is None
    ):
        return False
    parsed = _reviewed_sha_and_number(reviewed)
    if parsed is None:
        return False
    sha, num = parsed
    try:
        branch = task_branch(task_id)
        pull = f"refs/pull/{num}/head"
        out = await git(
            ["ls-remote", repository_url, f"refs/heads/{branch}", pull],
            group_dir,
            group_dir,
        )
    except Exception:
        return False
    heads: dict[str, str] = {}
    for line in out.split("\n"):
        parts = line.split()
        if len(parts) >= 2:
            heads[parts[1]] = parts[0].lower()
    return heads.get(f"refs/heads/{branch}") == sha and heads.get(pull) == sha


def _z(s: str) -> list[str]:
    return [p for p in s.split("\0") if p]


# The workspace's own git config is written by the worker, yet git runs on the host here:
# `diff` runs `filter.*.clean`, `log` runs `gpg.program` under `log.showSignature`,
# `core.worktree` points git at host files. Only inert keys or the fixed worker hook path
# (always overridden by host git) are accepted.
_INERT_GIT_CONFIG = [
    re.compile(p)
    for p in (
        r"^core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase"
        r"|precomposeunicode|symlinks|autocrlf|eol|safecrlf|quotepath|checkstat"
        r"|trustctime|untrackedcache)$",
        r"^remote\..+\.(url|pushurl|fetch|push|tagopt|prune)$",
        r"^branch\..+\.(remote|merge|rebase|pushremote|description)$",
        r"^(user|author|committer|init|pull|push|fetch|commit|tag|rebase|color"
        r"|advice|status|gc|index|pack|feature)\.[^.]+$",
        r"^extensions\.objectformat$",
    )
]


async def find_non_inert_git_config(
    ws: str, ceiling: str, git: GitRunner = default_git
) -> str | None:
    """An error string when the workspace's `.git` could execute a program or read
    outside the repository; None when every config key is inert. Read-only; fails
    closed."""
    dot_git = os.path.join(ws, ".git")
    for redirect in (
        "commondir",
        "objects/info/alternates",
        "objects/info/http-alternates",
    ):
        if _lstat(os.path.join(dot_git, redirect)) is not None:
            return f"the workspace git directory has {redirect}"
    # --file reads only this file and follows no include; an unreadable config fails
    # closed.
    try:
        listed = await git(
            ["config", "--file", os.path.join(dot_git, "config"), "--list", "-z"],
            ws,
            ceiling,
        )
    except Exception:
        return "the workspace git config is unreadable"
    for entry in _z(listed):
        key, _, value = entry.partition("\n")
        if key == "core.hookspath" and value == WORKER_GIT_HOOKS_PATH:
            continue
        if not any(p.search(key) for p in _INERT_GIT_CONFIG):
            return f"the workspace git config sets {key[:100]}, which git could act on"
    return None


def _lstat(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _is_real_dir(st: os.stat_result | None) -> bool:
    import stat

    return st is not None and stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _origin_urls(raw: str) -> list[str]:
    return [line for line in raw.split("\n") if line]


async def check_workspace_clean(
    *,
    group_dir: str | None,
    task_id: str,
    repository_url: str | None,
    reviewed: ReviewedHead | None = None,
    git: GitRunner = default_git,
) -> WorkspaceCleanResult:
    """Prove whether a prepared task workspace holds no unpublished work: no commits on
    the task branch, detached HEAD, or any other local ref missing from remote-tracking
    refs, and no staged, unstaged or untracked changes. Read-only; fails closed
    (`ok` False) whenever the workspace cannot be verified so `nothing_to_save` is never
    reported without proof."""

    def invalid(error: str) -> WorkspaceCleanResult:
        return WorkspaceCleanResult(
            ok=False, reason="env_checkpoint_invalid", error=error
        )

    if not group_dir or not repository_url:
        return invalid("the group directory or repository is not configured")
    if has_credentials(repository_url):
        return invalid("the repository URL carries credentials")
    try:
        ws = task_workspace_path(group_dir, task_id)
        branch = task_branch(task_id)
    except ValueError as err:
        return invalid(str(err))
    try:
        root = os.path.dirname(ws)
        if not _is_real_dir(_lstat(root)):
            return invalid("the workspaces root is not a real directory")
        real_root = _realpath(root)
        if real_root != os.path.join(_realpath(group_dir), TASK_WORKSPACES_DIR):
            return invalid("the workspaces root resolves outside the group")
        st = _lstat(ws)
        if st is None:
            return invalid("the task workspace is missing")
        if not _is_real_dir(st):
            return invalid("the workspace is not a real directory")
        real = _realpath(ws)
        if os.path.dirname(real) != real_root:
            return invalid("the workspace resolves outside the workspaces root")
        if not _is_real_dir(_lstat(os.path.join(real, ".git"))):
            return invalid("the workspace is not a git repository")
        git_dir = await git(["rev-parse", "--absolute-git-dir"], real, real_root)
        if git_dir != os.path.join(real, ".git"):
            return invalid(f"the workspace git dir is {git_dir}")
        origin = _origin_urls(
            await _git_ok(
                git,
                [
                    "config",
                    "--file",
                    os.path.join(real, ".git", "config"),
                    "--get-all",
                    "remote.origin.url",
                ],
                real,
                real_root,
            )
        )
        if len(origin) != 1 or not same_repository_remote(origin[0], repository_url):
            return invalid("the workspace origin does not match the task repository")
        non_inert = await find_non_inert_git_config(real, real_root, git)
        if non_inert:
            return invalid(non_inert)
        head = await _git_ok(git, ["symbolic-ref", "-q", "HEAD"], real, real_root)
        forge = await _verified_forge_head(real, real_root, reviewed, git)
        forge_heads = [forge] if forge else []
        stranded = await _stranded_commits(
            real, real_root, branch, head, git, forge_heads
        )
        if stranded:
            return WorkspaceCleanResult(ok=True, reason="unpublished_commits")
        other = await _unpublished_commits(real, real_root, "--all", git, forge_heads)
        if other:
            return WorkspaceCleanResult(ok=True, reason="unpublished_commits")
        diff = [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--name-only",
            "-z",
        ]
        staged = _z(await git([*diff, "--cached"], real, real_root))
        unstaged = _z(await git(diff, real, real_root))
        untracked = _z(
            await git(
                ["ls-files", "--others", "--exclude-standard", "-z"], real, real_root
            )
        )
        if staged or unstaged or untracked:
            return WorkspaceCleanResult(ok=True, reason="uncommitted_changes")
        return WorkspaceCleanResult(ok=True, clean=True)
    except Exception as err:
        return invalid(str(err))


def prior_saved_reconciled_by_restore_proof(
    prior: PriorWorkspace,
    proof: "RestoreProof",
    *,
    task_id: str | None = None,
    repository_url: str | None = None,
    self_node_id: str | None = None,
    expected_checkpoint: ExpectedCheckpoint | None = None,
) -> bool:
    """Whether a verified restore receipt reconciles one foreign `saved` prior row."""
    if prior.checkpoint_state != "saved":
        return False
    # The restored checkpoint's own attempt, a later one whose verified manifest is
    # byte-identical to it (saved after a restore), an older one an audited
    # supersession record binds to it with its bytes still verifying, or an older one
    # whose whole verified work its head commit holds: never a row by its order alone.
    if (
        prior.attempt != proof.manifest_attempt
        and prior.attempt not in proof.equivalent_attempts
        and prior.attempt not in (proof.superseded_attempts or [])
        and prior.attempt not in (proof.contained_attempts or [])
    ):
        return False
    if not CHECKPOINT_ID.match(proof.checkpoint_id) or not MANIFEST_SHA256.match(
        proof.manifest_sha256
    ):
        return False
    if proof.verified not in ("restored", "already_present"):
        return False
    if prior.owner_node_id and prior.owner_node_id != proof.node_id:
        return False
    if task_id and proof.task_id != task_id:
        return False
    if self_node_id and proof.node_id != self_node_id:
        return False
    if repository_url and not same_repository_remote(
        proof.repository_url, repository_url
    ):
        return False
    return not (
        expected_checkpoint
        and (
            proof.checkpoint_id != expected_checkpoint.id
            or proof.manifest_sha256 != expected_checkpoint.sha256
        )
    )


def prior_reconciled_by_preservation_proof(
    prior: PriorWorkspace,
    proof: PreservationProof,
    *,
    task_id: str | None = None,
    repository_url: str | None = None,
) -> bool:
    """Whether a verified preservation restore reconciles one foreign prior row that
    held only filesystem work (never a `saved` checkpoint: those bytes may be newer)."""
    if prior.checkpoint_state == "saved":
        return False
    if prior.attempt != proof.attempt:
        return False
    if proof.task_id != task_id:
        return False
    if repository_url is None or not same_repository_remote(
        proof.repository_url, repository_url
    ):
        return False
    if not CHECKPOINT_ID.match(proof.preservation_id) or not MANIFEST_SHA256.match(
        proof.manifest_sha256
    ):
        return False
    try:
        return proof.branch == task_branch(proof.task_id)
    except ValueError:
        return False


def _completed_failed(p: PriorWorkspace) -> bool:
    """A completed attempt whose later checkpoint step failed: an audit note, nothing
    unpublished."""
    return p.completed and p.checkpoint_state == "failed"


def _describe_prior(p: PriorWorkspace) -> str:
    return (
        f"attempt {p.attempt} ran on agent {p.owner_agent_id}"
        f" (node {p.owner_node_id or 'not reported'}, {p.owner_status or 'unknown'}),"
        f" checkpoint step {p.checkpoint_state or 'not reported'}"
    )


def fence_prior_workspaces(
    *,
    attempt: int,
    self_agent_id: str | None,
    prior: Sequence[PriorWorkspace] | None,
    has_local_work: bool = False,
    restore_proof: "RestoreProof | None" = None,
    preservation_proof: PreservationProof | None = None,
    task_id: str | None = None,
    repository_url: str | None = None,
    self_node_id: str | None = None,
    expected_checkpoint: ExpectedCheckpoint | None = None,
    published_head: bool = False,
) -> FenceRefusal | None:
    """A claim is about to proceed from this instance's workspace (empty, an old checkout
    or a restored checkpoint). Prior claim rows on other instances after this instance's
    newest claim row that durably finished its checkpoint may hold unpublished work this
    one cannot see, so "no work" must be proven, never assumed: only a worker's own
    `nothing_to_save` report proves it. `prior` is ordered oldest-first by claim row
    across all retry generations (operator retries reset `attempt`), so evaluation and
    the reconciliation cutoff follow list order rather than `attempt` numbers.

    None means nothing is at risk. `prior` None is a server that did not say where earlier
    attempts worked (an older server omits the field): unknown, not absent, and on
    attempt > 1 without local work it is refused. An empty list is a server that said
    there is nothing. A refusal carries `pending` when every unproven attempt has no step
    or a `running` one: its report may simply not have landed yet. Read-only."""
    if prior is None:
        if attempt <= 1 or has_local_work:
            return None
        return FenceRefusal(
            "env_workspace_prior_unverified",
            f"attempt {attempt} would start from an empty workspace but the server did "
            "not say where earlier attempts worked, so unpublished work elsewhere "
            "cannot be ruled out. Nothing was created; run the retry on the instance "
            "that holds the earlier work",
        )

    def mine(p: PriorWorkspace) -> bool:
        return bool(self_agent_id) and p.owner_agent_id == self_agent_id

    # Work after this instance's newest *reconciled* claim row is what its checkout
    # cannot contain (A, B, A). Ordering follows the server's claim-row sequence, not
    # `attempt` numbers. A claim alone proves nothing: an attempt that died or was
    # released before its checkpoint ended (null, running, failed) never showed the
    # earlier foreign work was absorbed, so only a recorded `saved`/`nothing_to_save`
    # step advances the cutoff.
    def reconciled(p: PriorWorkspace) -> bool:
        return p.checkpoint_state in ("saved", "nothing_to_save") or _completed_failed(
            p
        )

    cutoff = -1
    for i, p in enumerate(prior):
        if mine(p) and reconciled(p):
            cutoff = i
    elsewhere = [p for p in prior[cutoff + 1 :] if not mine(p)]

    def by_restore(p: PriorWorkspace, proof: "RestoreProof") -> bool:
        return prior_saved_reconciled_by_restore_proof(
            p,
            proof,
            task_id=task_id,
            repository_url=repository_url,
            self_node_id=self_node_id,
            expected_checkpoint=expected_checkpoint,
        )

    def by_preservation(p: PriorWorkspace, proof: PreservationProof) -> bool:
        return prior_reconciled_by_preservation_proof(
            p, proof, task_id=task_id, repository_url=repository_url
        )

    # Rows carry no checkpoint id, so a proof is only trusted where it names one row per
    # attempt: if a retry generation reused an attempt number and two foreign saved rows
    # match, it is ambiguous which one's bytes were restored and the proof reconciles
    # none of them.
    ambiguous: set[int] = set()
    ambiguous_prep: set[int] = set()
    if restore_proof is not None:
        seen: set[int] = set()
        for p in elsewhere:
            if by_restore(p, restore_proof):
                (ambiguous if p.attempt in seen else seen).add(p.attempt)
    if preservation_proof is not None:
        seen_prep: set[int] = set()
        for p in elsewhere:
            if by_preservation(p, preservation_proof):
                (ambiguous_prep if p.attempt in seen_prep else seen_prep).add(p.attempt)

    def reconciled_by_restore(p: PriorWorkspace) -> bool:
        return (
            restore_proof is not None
            and p.attempt not in ambiguous
            and by_restore(p, restore_proof)
        )

    def reconciled_by_preservation(p: PriorWorkspace) -> bool:
        return (
            preservation_proof is not None
            and p.attempt not in ambiguous_prep
            and by_preservation(p, preservation_proof)
        )

    unavailable = [
        p
        for p in elsewhere
        if p.checkpoint_state == "saved" and not reconciled_by_restore(p)
    ]
    if unavailable:
        return FenceRefusal(
            "env_workspace_prior_unavailable",
            "a checkpoint of unpublished work exists but is not restorable here: "
            f"{'; '.join(_describe_prior(p) for p in unavailable)}. The checkpoint "
            "store of that node must be reachable (ARGUS_CHECKPOINT_DIR) or the work "
            "published from there (an operator can then resolve the checkpoint against "
            "the published commit, or supersede it by a newer checkpoint saved at that "
            "commit); no empty workspace was created",
        )
    unproven = [
        p
        for p in elsewhere
        if p.checkpoint_state != "nothing_to_save"
        and not _completed_failed(p)
        and not reconciled_by_restore(p)
        and not reconciled_by_preservation(p)
        and not published_head
    ]
    if unproven:
        return FenceRefusal(
            "env_workspace_prior_unverified",
            "earlier attempts on another instance may hold unpublished work: "
            f"{'; '.join(_describe_prior(p) for p in unproven)}. Absence is not "
            "proven; publish or checkpoint that work from there, or retry on that "
            "instance. No empty workspace was created",
            # Only steps that may still be on their way (not reported, or running) can
            # resolve by themselves: an attempt that just ended has not reported yet.
            pending=all(
                not p.checkpoint_state or p.checkpoint_state == "running"
                for p in unproven
            ),
        )
    return None


def max_workspaces_from_env() -> int:
    raw = os.environ.get("ARGUS_TASK_WORKSPACE_MAX", "")
    try:
        n = int(raw)
    except ValueError:
        return DEFAULT_MAX_WORKSPACES
    return n if n > 0 else DEFAULT_MAX_WORKSPACES


def _fail(reason: WorkspaceFailureReason, error: str) -> WorkspaceRefused:
    return WorkspaceRefused(reason, error)


def _is_permission(err: BaseException) -> bool:
    return isinstance(err, OSError) and err.errno in (
        errno.EACCES,
        errno.EPERM,
        errno.EROFS,
    )


def _case_hint(repository_url: str) -> str:
    try:
        if normalize_repository_url(repository_url).provider == "github":
            return " (GitHub owner and repository may differ only in letter case)"
    except ValueError:
        pass
    return ""


async def _validate(
    ws: str,
    real_root: str,
    repository_url: str,
    branch: str,
    git: GitRunner,
) -> WorkspaceRefused | None:
    """Read-only checks of an existing workspace. Never repairs: a dirty tree is the
    task's work in progress and is fine."""
    import stat

    st = os.lstat(ws)
    if stat.S_ISLNK(st.st_mode):
        return _fail("env_workspace_invalid", "the workspace is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        return _fail("env_workspace_invalid", "the workspace is not a directory")
    real = _realpath(ws)
    if os.path.dirname(real) != real_root:
        return _fail(
            "env_workspace_invalid",
            "the workspace resolves outside the workspaces root",
        )
    if not _is_real_dir(_lstat(os.path.join(real, ".git"))):
        return _fail("env_workspace_invalid", "the workspace is not a git repository")
    try:
        git_dir = await git(["rev-parse", "--absolute-git-dir"], real, real_root)
        if git_dir != os.path.join(real, ".git"):
            raise RuntimeError(f"git dir is {git_dir}")
    except Exception as err:
        return _fail(
            "env_workspace_invalid", f"the workspace is not a git repository: {err}"
        )
    # --file reads only this config: no includes, nothing the worker could redirect.
    urls = _origin_urls(
        await _git_ok(
            git,
            [
                "config",
                "--file",
                os.path.join(real, ".git", "config"),
                "--get-all",
                "remote.origin.url",
            ],
            real,
            real_root,
        )
    )
    if not urls:
        return _fail("env_workspace_remote_mismatch", "origin is not set")
    # GitHub owner and repository names are case-insensitive: an origin cloned under
    # another spelling of the same github.com repository is the task's work, kept as
    # written.
    if len(urls) > 1 or not same_repository_remote(urls[0], repository_url):
        return _fail(
            "env_workspace_remote_mismatch",
            "origin carries credentials"
            if any(has_credentials(u) for u in urls)
            else f"origin is {', '.join(urls)}, expected {repository_url}"
            f"{_case_hint(repository_url)}",
        )
    head = await _git_ok(git, ["symbolic-ref", "-q", "HEAD"], real, real_root)
    if head != f"refs/heads/{branch}":
        stranded = await _stranded_commits(real, real_root, branch, head, git)
        if stranded:
            named = ", ".join(stranded[:MAX_NAMED_SHAS])
            extra = len(stranded) - MAX_NAMED_SHAS
            more = f" and {extra} more" if extra > 0 else ""
            return _fail(
                "env_workspace_unpreserved_commits",
                f"HEAD is {head or 'detached'}, not refs/heads/{branch}, and "
                f"{len(stranded)} unpublished commit(s) (no remote-tracking ref has "
                f"them) would be left behind: {named}{more}. The workspace is "
                "untouched; publish or archive that work, then retry",
            )
        return _fail(
            "env_workspace_branch_mismatch",
            f"HEAD is {head or 'detached'}, expected refs/heads/{branch}",
        )
    return None


async def ensure_worker_git_hooks(ws: str, real_root: str, git: GitRunner) -> None:
    """Point the workspace at the image-managed commit-msg hook (host git keeps hooks
    disabled). Idempotent."""
    cfg = await _git_ok(
        git,
        [
            "config",
            "--file",
            os.path.join(ws, ".git", "config"),
            "--get",
            "core.hooksPath",
        ],
        ws,
        real_root,
    )
    if cfg.strip() == WORKER_GIT_HOOKS_PATH:
        return
    await git(["config", "core.hooksPath", WORKER_GIT_HOOKS_PATH], ws, real_root)


def _count_workspaces(root: str) -> int:
    """Task directories only: hidden temporary directories of a prepare in flight do not
    count."""
    return sum(1 for name in os.listdir(root) if _UUID.match(name))


async def prepare_task_workspace(
    *,
    group_dir: str | None,
    task_id: str,
    repository_url: str | None,
    max_workspaces: int | None = None,
    git: GitRunner = default_git,
) -> WorkspaceResult:
    """Create (first claim) or validate (later attempts) the workspace of `task_id`.
    Fails closed with a typed reason; never deletes anything but its own temp dir. The
    directory is created 0700."""
    if not group_dir:
        return _fail(
            "env_workspace_unconfigured", "the agent group directory is unknown"
        )
    if not repository_url:
        return _fail("env_workspace_unconfigured", "the task has no repository URL")
    if has_credentials(repository_url):
        return _fail(
            "env_workspace_remote_mismatch", "the repository URL carries credentials"
        )
    try:
        ws = task_workspace_path(group_dir, task_id)
        branch = task_branch(task_id)
    except ValueError as err:
        return _fail("env_workspace_invalid", str(err))
    root = os.path.dirname(ws)

    def done(created: bool) -> WorkspaceReady:
        return WorkspaceReady(
            path=ws,
            container_path=task_workspace_container_path(task_id),
            branch=branch,
            created=created,
        )

    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
        if not _is_real_dir(os.lstat(root)):
            return _fail(
                "env_workspace_invalid", "the workspaces root is not a real directory"
            )
        real_root = _realpath(root)
        if real_root != os.path.join(_realpath(group_dir), TASK_WORKSPACES_DIR):
            return _fail(
                "env_workspace_invalid",
                "the workspaces root resolves outside the group",
            )
        if not os.access(real_root, os.R_OK | os.W_OK | os.X_OK):
            raise PermissionError(errno.EACCES, "Permission denied", real_root)
    except OSError as err:
        if _is_permission(err):
            return _fail("env_workspace_permission", str(err))
        return _fail("env_workspace_invalid", str(err))
    try:
        exists = _lstat(ws) is not None
        if exists:
            refused = await _validate(ws, real_root, repository_url, branch, git)
            if refused:
                return refused
            await ensure_worker_git_hooks(_realpath(ws), real_root, git)
            return done(False)
        limit = (
            max_workspaces if max_workspaces is not None else max_workspaces_from_env()
        )
        count = _count_workspaces(real_root)
        if count >= limit:
            return _fail(
                "env_workspace_limit",
                f"{count} task workspaces exist; ARGUS_TASK_WORKSPACE_MAX is {limit}",
            )
        # Build aside and rename into place, so a workspace is either absent or complete.
        tmp = tempfile.mkdtemp(prefix=f".tmp-{task_id}-", dir=real_root)
        try:
            await git(["init", "-q", "--template=", tmp], real_root, real_root)
            await git(["symbolic-ref", "HEAD", f"refs/heads/{branch}"], tmp, real_root)
            await git(["remote", "add", "origin", repository_url], tmp, real_root)
            await ensure_worker_git_hooks(tmp, real_root, git)
            try:
                os.rename(tmp, ws)
                return done(True)
            except OSError as err:
                # A concurrent prepare of the same task won: use its workspace.
                if err.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        refused = await _validate(ws, real_root, repository_url, branch, git)
        if refused:
            return refused
        await ensure_worker_git_hooks(_realpath(ws), real_root, git)
        return done(False)
    except Exception as err:
        if _is_permission(err):
            return _fail("env_workspace_permission", str(err))
        return _fail("env_workspace_invalid", str(err))


_URL_USERINFO = re.compile(r"(://)[^/@\s'\"]+@")

# git stderr of a transfer cut off mid-flight; a retry can succeed. Only evidence of
# the connection ending counts: curl's receive/send/partial-file errors inside an RPC
# and a pack stream that ended early. `index-pack failed` and `unpack-objects` errors
# alone also come from a full disk or a corrupt pack, so they never count. A message
# that also matches `_PERMANENT`, or none of these, is never retried.
_TRANSIENT = re.compile(
    "|".join(
        (
            r"RPC failed; curl (?:18|52|55|56)\b",
            "early EOF",
            "unexpected disconnect while reading sideband packet",
        )
    ),
    re.IGNORECASE,
)
_PERMANENT = re.compile(
    "|".join(
        (
            "Authentication failed",
            "could not read Username",
            "Permission denied",
            "Repository not found",
            "does not appear to be a git repository",
            "not found",
            r"\bHTTP [45]\d\d\b",
            r"returned error: [45]\d\d\b",
            r"\b(?:401|403|404|407)\b",
            "Proxy Authentication",
            "Invalid username or password",
            "couldn't find remote ref",
            "unknown revision",
            # A local cause: another attempt will fail the same way.
            "No space left",
            "Disk quota",
            "Read-only file system",
            "Input/output error",
            "write error",
            "unable to (?:write|create|append)",
            "Cannot allocate memory",
            "out of memory",
            "corrupt",
            "bad object",
            "bad pack",
            "inflate",
            "SHA1 COLLISION",
            "does not match",
        )
    ),
    re.IGNORECASE,
)
FETCH_BACKOFF_S: tuple[float, ...] = (1.0, 2.0)  # waits between the attempts


def _is_transient(err: Exception) -> bool:
    if isinstance(err, GitTimeout):
        return True  # the group was killed; `_fetch_branches` bounds how often
    text = f"{err}\n{getattr(err, 'stderr', '')}"
    return bool(_TRANSIENT.search(text)) and not _PERMANENT.search(text)


async def _fetch_branches(
    repository_url: str,
    branch: str,
    ws: str,
    ceiling: str,
    git: GitRunner,
    backoff_s: Sequence[float] | None,
) -> str | None:
    """Ask the forge for the branch to check out and fetch every branch into
    `refs/remotes/origin/`; return that branch, or None when the forge has no default.

    Retrying after a cut-off fetch is safe: it writes only remote-tracking refs and
    objects, which `_held_by_unborn` ignores, so the workspace stays unborn and empty.
    A cancellation is not an `Exception`: it ends the wait or the git call at once."""
    delays = FETCH_BACKOFF_S if backoff_s is None else backoff_s
    timeouts = 0
    for attempt in range(len(delays) + 1):
        try:
            # `ref: refs/heads/main\tHEAD`, then `<sha>\t<name>` per matching ref.
            advertised = await git(
                [
                    "ls-remote",
                    "--symref",
                    repository_url,
                    "HEAD",
                    f"refs/heads/{branch}",
                ],
                ws,
                ceiling,
            )
            heads = [line.split() for line in advertised.split("\n") if line]
            source = next(
                (branch for p in heads if p[-1] == f"refs/heads/{branch}"), None
            ) or next(
                (
                    p[1].removeprefix("refs/heads/")
                    for p in heads
                    if p[0] == "ref:" and p[-1] == "HEAD"
                ),
                None,
            )
            if source is not None:
                await git(
                    [
                        "fetch",
                        "-q",
                        "--no-tags",
                        "--no-recurse-submodules",
                        repository_url,
                        "+refs/heads/*:refs/remotes/origin/*",
                    ],
                    ws,
                    ceiling,
                )
            return source
        except Exception as err:
            if not _is_transient(err):
                raise
            # A hang costs its whole limit: retry it once, not at every attempt.
            timeouts += isinstance(err, GitTimeout)
            if attempt == len(delays) or timeouts > 1:
                raise RuntimeError(
                    f"gave up after {attempt + 1} attempts: {err}"
                ) from err
            await asyncio.sleep(delays[attempt])
    raise AssertionError("unreachable")


def _held_by_unborn(ws: str, refs: str, index: str, git_dir: str) -> str | None:
    """What an unborn workspace already holds, or None when it holds nothing but
    remote-tracking refs. `git_dir` is where git keeps this worktree's index, which
    is not `<ws>/.git` for a linked worktree."""
    if any(name != ".git" for name in os.listdir(ws)):
        return "files in its working tree"
    if index:
        return "staged changes"
    if any(not r.startswith("refs/remotes/") for r in refs.split("\n") if r):
        return "local refs"
    if os.path.lexists(os.path.join(git_dir, "index.lock")):
        # Another git process, or a crashed one: the checkout would fail on it. The
        # file is never removed here.
        return "an index.lock from another git process"
    return None


async def _unborn_refusal(
    branch: str, ws: str, ceiling: str, git: GitRunner
) -> WorkspaceRefused | None:
    """Why an unborn workspace may not be populated, or None when it holds nothing."""
    try:
        unsafe = await find_non_inert_git_config(ws, ceiling, git)
        if unsafe:
            return _fail("env_workspace_invalid", unsafe)
        held = _held_by_unborn(
            ws,
            await git(["for-each-ref", "--format=%(refname)"], ws, ceiling),
            await git(["ls-files", "-z"], ws, ceiling),
            await git(["rev-parse", "--absolute-git-dir"], ws, ceiling),
        )
    except Exception as err:
        held = f"state git cannot read ({str(err)[:200]})"
    if held is None:
        return None
    return _fail(
        "env_workspace_invalid",
        f"branch {branch} has no commit but the workspace holds {held}. It was "
        "left untouched; save that work and move the directory aside, then retry",
    )


async def _head_ref(ws: str, ceiling: str, git: GitRunner) -> str | None:
    """The ref HEAD names, or None when it is detached."""
    try:
        return await git(["symbolic-ref", "-q", "HEAD"], ws, ceiling) or None
    except GitError:
        return None


async def _off_task_branch(
    branch: str, ws: str, ceiling: str, git: GitRunner
) -> WorkspaceRefused | None:
    """A refusal when a workspace that has a commit is not on the task branch."""
    head = await _head_ref(ws, ceiling, git)
    if head == f"refs/heads/{branch}":
        return None
    return _fail(
        "env_workspace_branch_mismatch",
        f"HEAD is {head or 'detached'}, expected refs/heads/{branch}; the workspace "
        "was left untouched",
    )


async def populate_unborn_workspace(
    ready: WorkspaceReady,
    repository_url: str,
    git: GitRunner = default_git,
    backoff_s: Sequence[float] | None = None,
) -> WorkspaceRefused | None:
    """Give a prepared workspace whose task branch has no commit its first checkout:
    the task branch as the forge has it, else the forge's default branch.

    A workspace with a HEAD commit is left exactly as it is, without any fetch. An
    unborn one is populated only when it holds no file, staged change or local ref;
    otherwise it is refused untouched. `git` carries the attempt's proxy settings in
    its environment, so nothing about the lease is written to the workspace.

    The lookup and fetch are retried when git reports an interrupted transfer
    (`_TRANSIENT`), up to one attempt more than `backoff_s` has delays."""
    ws = _realpath(ready.path)
    ceiling = os.path.dirname(ws)
    branch = ready.branch
    if await _git_ok(
        git, ["rev-parse", "--verify", "-q", "HEAD^{commit}"], ws, ceiling
    ):
        return await _off_task_branch(branch, ws, ceiling, git)
    if refusal := await _unborn_refusal(branch, ws, ceiling, git):
        return refusal
    try:
        source = await _fetch_branches(
            repository_url, branch, ws, ceiling, git, backoff_s
        )
        if source is None:
            return _fail(
                "env_repository_unavailable",
                "the repository advertises no default branch to check out",
            )
        # The fetch may have run for minutes and been retried: look again. Work that
        # appeared on the task branch is kept as it is.
        if await _git_ok(
            git, ["rev-parse", "--verify", "-q", "HEAD^{commit}"], ws, ceiling
        ):
            return await _off_task_branch(branch, ws, ceiling, git)
        if refusal := await _unborn_refusal(branch, ws, ceiling, git):
            return refusal
        try:
            # `-b`, not `-B`: git creates the branch only if it does not exist, so a
            # ref that appeared since the look is never reset. No --force, and
            # --no-overwrite-ignore (git's default replaces an ignored file): git
            # refuses to overwrite a file of any kind that appeared. HEAD becomes a commit only as the
            # last step, so an interrupted checkout leaves the workspace unborn.
            await git(
                [
                    "checkout",
                    "-q",
                    "--no-track",
                    "--no-overwrite-ignore",
                    "-b",
                    branch,
                    f"refs/remotes/origin/{source}",
                ],
                ws,
                ceiling,
            )
        except GitError:
            # Something may have appeared since the look: that, not the forge, is
            # then the reason.
            if refusal := await _unborn_refusal(branch, ws, ceiling, git):
                return refusal
            raise
    except Exception as err:
        detail = _URL_USERINFO.sub(r"\1***@", str(err))[:300]
        return _fail(
            "env_repository_unavailable",
            f"could not check out the repository into the task workspace: {detail}",
        )
    return None
