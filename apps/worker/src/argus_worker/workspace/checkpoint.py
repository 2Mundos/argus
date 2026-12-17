# ruff: noqa: ASYNC230, ASYNC240
"""Task WIP checkpoints (task checkpoint spec).

Port of `integrations/nanoclaw/argus-checkpoint.ts`. When an attempt ends without
success, the unpublished work of its task workspace (local commits, staged, unstaged
and untracked files) is written to a node-local store, hash-verified; the next attempt
restores it into its own instance before any model starts, or the task is blocked with
a typed reason; a checkpoint a published commit provably covers is superseded.
Nothing here deletes or overwrites unpublished work, touches the network or handles a
credential. The store is on one node: a checkpoint carries its node id and is refused
anywhere else.

The manifest JSON is byte-identical to the TypeScript format (digests are pinned by
reference), so key order and `indent=2` formatting are part of the contract.
"""

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Literal

from .checkout import (
    TASK_WORKSPACES_DIR,
    ExpectedCheckpoint,
    find_non_inert_git_config,
    task_branch,
    task_workspace_path,
)
from .git import GitError, GitRunner, default_git, git_env, run_in_group
from .repository import has_credentials, same_repository_remote

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CKPT_ID = re.compile(r"[0-9]{14}-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SAFE_NAME = re.compile(r"[A-Za-z0-9._-]+")
# Current manifest format: patches carry full-length object ids. Format 1 is still
# verifiable.
FORMAT = 2
LEGACY_FORMAT = 1
# The resolution record's own format, independent of the manifest's (its digest is
# pinned).
RESOLUTION_FORMAT = 1
SUPERSESSION_FORMAT = 1
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
MAX_UNTRACKED_FILES = 5000
MAX_NAMES = 5000
KEEP_PER_TASK = 3
LEASE_TTL_MS = 120_000
LEASE_FILE = ".lease"
MANIFEST = "manifest.json"
RESOLUTION = "resolution.json"
SUPERSESSION = "supersession.json"
TOMBSTONE = ".superseded-"
# Every git step's time limit (task-checkpoint spec 3.6); a step past it is
# env_checkpoint_limit.
GIT_STEP_TIMEOUT_S = 30.0
_MAX_GIT_OUTPUT = 1024 * 1024 * 1024

CheckpointFailureReason = Literal[
    "env_checkpoint_unavailable",  # expected, but absent, incomplete, or another node
    "env_checkpoint_invalid",  # fails integrity, identity or safety checks
    "env_checkpoint_conflict",  # the destination already holds different work
    "env_checkpoint_busy",  # another holder owns the task's checkpoint lease
    "env_checkpoint_limit",  # the work exceeds the size or file limits
]

Manifest = dict[str, Any]
Clock = Callable[[], float]
Release = Callable[[], Awaitable[None]]


class CheckpointError(Exception):
    """A typed checkpoint failure."""

    def __init__(self, reason: CheckpointFailureReason, message: str):
        super().__init__(message)
        self.reason: CheckpointFailureReason = reason


@dataclass(frozen=True)
class CheckpointResult:
    """`ok` with `empty` (nothing unpublished), or `ok` with the saved checkpoint, or a
    failure (`reason`, `error`)."""

    ok: bool
    empty: bool = False
    id: str | None = None
    manifest_sha256: str | None = None
    ref: str | None = None
    bytes: int | None = None
    reason: CheckpointFailureReason | None = None
    error: str | None = None


@dataclass(frozen=True, kw_only=True)
class RestoreProof:
    """Evidence that restore verified the workspace equals one checkpoint (manifest +
    content).

    `equivalent_attempts`: attempts of other complete checkpoints in this node's store
    whose verified manifest holds exactly the same work (task, repository, node, head,
    file digests, change sets), saved by a later attempt after it restored this one.
    Never different or newer work. `superseded_attempts`: attempts of older checkpoints
    that an audited supersession record (`supersede_older_checkpoint`) binds to this
    checkpoint, directly or through a chain of such records; each one still verifies
    with the recorded digest. `contained_attempts`: attempts of older checkpoints whose
    whole work this checkpoint's head commit holds (a restored draft committed unchanged,
    possibly on a newer base): each still verifies, is older on every axis, every own
    ref of its bundle is an ancestor of that head, and every staged, unstaged and
    untracked path is byte-equal there. Never inferred from order, never newer work."""

    task_id: str
    repository_url: str
    node_id: str
    checkpoint_id: str
    manifest_sha256: str
    manifest_attempt: int
    equivalent_attempts: list[int]
    superseded_attempts: list[int] = field(default_factory=list)
    contained_attempts: list[int] = field(default_factory=list)
    verified: Literal["restored", "already_present"]


@dataclass(frozen=True)
class RestoreResult:
    """`restored` False with reason `none` or `already_present` (and a proof), or True
    with the checkpoint and its proof, or a failure (`reason`, `error`)."""

    ok: bool
    restored: bool = False
    reason: str | None = None
    error: str | None = None
    id: str | None = None
    manifest_sha256: str | None = None
    head: str | None = None
    proof: RestoreProof | None = None


@dataclass(frozen=True)
class PublicationProof:
    """The task's work as a host-side forge read reported it published: branch head."""

    repository_url: str
    task_id: str
    branch: str
    sha: str
    node_id: str | None = None


@dataclass(frozen=True)
class Retained:
    id: str
    reason: str


@dataclass(frozen=True)
class SupersedeResult:
    ok: bool
    superseded: list[str] = field(default_factory=list)
    retained: list[Retained] = field(default_factory=list)
    reason: CheckpointFailureReason | None = None
    error: str | None = None


@dataclass(frozen=True)
class CheckpointResolution:
    """The audited record that one checkpoint's work is published; bytes stay."""

    format: int
    task_id: str
    repository_url: str
    node_id: str
    checkpoint_id: str
    manifest_sha256: str
    published_sha: str
    branch: str
    actor: str
    reason: str
    resolved_at: str


@dataclass(frozen=True)
class ResolutionEvidence:
    """What the node hands the operator to post to Argus's attest route: the six
    identifying fields of the resolution (never the actor or reason, which are asserted,
    not verified) and the sha256 of their canonical JSON (sorted keys, no whitespace),
    which the API recomputes."""

    record: dict[str, str]
    digest: str


@dataclass(frozen=True)
class ResolveResult:
    ok: bool
    resolution: CheckpointResolution | None = None
    evidence: ResolutionEvidence | None = None
    already: bool = False
    reason: CheckpointFailureReason | None = None
    error: str | None = None


@dataclass(frozen=True)
class SupersededBy:
    checkpoint_id: str
    manifest_sha256: str
    attempt: int
    head: str


@dataclass(frozen=True)
class CheckpointSupersession:
    """The audited record that an older checkpoint was superseded by a newer one at the
    published head. Distinct from a resolution: the older work need not be in the
    published commit; its bytes stay and must keep verifying for the record to count.
    `content` is `published` when the commit holds all of the older work, else the first
    path it replaced."""

    format: int
    task_id: str
    repository_url: str
    node_id: str
    checkpoint_id: str
    manifest_sha256: str
    attempt: int
    superseded_by: SupersededBy
    published_sha: str
    branch: str
    content: str
    actor: str
    reason: str
    superseded_at: str


@dataclass(frozen=True)
class SupersedeOlderResult:
    ok: bool
    supersession: CheckpointSupersession | None = None
    already: bool = False
    reason: CheckpointFailureReason | None = None
    error: str | None = None


def _failed[R](cls: Callable[..., R], err: BaseException) -> R:
    reason, error = _failure_of(err)
    return cls(ok=False, reason=reason, error=error)


def _fail[R](cls: Callable[..., R], reason: CheckpointFailureReason, error: str) -> R:
    return cls(ok=False, reason=reason, error=error)


def _failure_of(err: BaseException) -> tuple[CheckpointFailureReason, str]:
    if isinstance(err, CheckpointError):
        return err.reason, str(err)
    if isinstance(err, OSError) and err.errno in (errno.ENOSPC, errno.EDQUOT):
        return "env_checkpoint_limit", f"no space: {errno.errorcode[err.errno]}"
    # A git step past its timeout (a large history to bundle).
    if isinstance(err, TimeoutError) or (
        isinstance(err, GitError) and "timed out" in str(err)
    ):
        return "env_checkpoint_limit", "a git step exceeded its time or output limit"
    return "env_checkpoint_invalid", str(err)[:300]


_NOT_CONFIGURED = "the group directory, store or repository is not configured"


def _precheck(
    group_dir: str | None, store_root: str | None, repository_url: str | None
) -> tuple[CheckpointFailureReason, str] | None:
    if not group_dir or not store_root or not repository_url:
        return "env_checkpoint_unavailable", _NOT_CONFIGURED
    if has_credentials(repository_url):
        return "env_checkpoint_invalid", "the repository URL carries credentials"
    return None


def default_node_id() -> str:
    """A name the node can be told apart by; tests pass distinct ids to simulate two."""
    return os.environ.get("ARGUS_NODE_ID") or socket.gethostname()


def max_checkpoint_bytes_from_env() -> int:
    try:
        n = float(os.environ.get("ARGUS_CHECKPOINT_MAX_BYTES", ""))
    except ValueError:
        return DEFAULT_MAX_BYTES
    return int(n) if n.is_integer() and n > 0 else DEFAULT_MAX_BYTES


def checkpoint_ref(id: str, manifest_sha256: str) -> str:
    """`checkpoint:<id>:<sha256 of manifest.json>`, the reference reported to Argus."""
    return f"checkpoint:{id}:{manifest_sha256}"


_CHECKPOINT_REF = re.compile(r"checkpoint:([0-9]{14}-[0-9a-f]{12}):([0-9a-f]{64})")
_PRESERVATION_REF = re.compile(r"preservation:([0-9]{14}-[0-9a-f]{12}):([0-9a-f]{64})")


def parse_checkpoint_ref(ref: str | None) -> ExpectedCheckpoint | None:
    m = _CHECKPOINT_REF.fullmatch(ref or "")
    return ExpectedCheckpoint(id=m[1], sha256=m[2]) if m else None


def preservation_ref(id: str, manifest_sha256: str) -> str:
    """`preservation:<id>:<sha256 of manifest.json>`, the wip ref recorded after a
    channel restore."""
    return f"preservation:{id}:{manifest_sha256}"


def parse_preservation_ref(ref: str | None) -> ExpectedCheckpoint | None:
    m = _PRESERVATION_REF.fullmatch(ref or "")
    return ExpectedCheckpoint(id=m[1], sha256=m[2]) if m else None


_SENSITIVE_DIRS = [".ssh", ".aws", ".gnupg", ".config/gh", ".docker", "secrets"]
_SENSITIVE_FILES = [
    re.compile(p)
    for p in (
        r"^\.env",
        r"\.pem\Z",
        r"\.key\Z",
        r"^id_",
        r"^\.netrc\Z",
        r"^\.git-credentials\Z",
        r"^auth\.json\Z",
        r"^credentials",
        r"^\.credentials\.json\Z",
    )
]


def is_sensitive(rel: str) -> bool:
    parts = rel.split("/")
    joined = f"/{'/'.join(parts)}/"
    if any(f"/{d}/" in joined for d in _SENSITIVE_DIRS):
        return True
    return any(p.search(parts[-1]) for p in _SENSITIVE_FILES)


def _safe_rel(p: Any) -> bool:
    if not isinstance(p, str):
        return False
    segments = p.split("/")
    return (
        len(p) > 0
        and not p.startswith("/")
        and "\0" not in p
        and not any(s in ("..", ".", "") for s in segments)
        and segments[0] != ".git"
    )


def _safe_link_target(rel: str, target: str) -> bool:
    import posixpath

    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(rel), target))
    return (
        not resolved.startswith("..")
        and resolved != "."
        and not posixpath.isabs(resolved)
        and resolved.split("/")[0] != ".git"
    )


def _sha256_of(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def _iso(ms: float) -> str:
    whole, millis = divmod(int(ms), 1000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(whole)) + f".{millis:03d}Z"


def _stamp(ms: float) -> str:
    return time.strftime("%Y%m%d%H%M%S", time.gmtime(int(ms) // 1000))


def _now_ms() -> float:
    return time.time() * 1000


def _json(value: Any) -> str:
    """`JSON.stringify(value, null, 2)`."""
    return json.dumps(value, indent=2, ensure_ascii=False)


def _json_compact(value: Any) -> str:
    """`JSON.stringify(value)`."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _lstat(path: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _is_dir(st: os.stat_result | None) -> bool:
    return st is not None and stat.S_ISDIR(st.st_mode)


def _read_text(path: str) -> str | None:
    try:
        with open(path, "rb") as fh:
            return fh.read().decode(errors="replace")
    except OSError:
        return None


def _write_new(
    path: str, data: bytes | str, *, mode: int = 0o600, overwrite: bool = False
) -> None:
    """`writeFile(path, data, {mode, flag: overwrite ? "w" : "wx"})`."""
    if isinstance(data, str):
        data = data.encode()
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
    fd = os.open(path, flags, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def _unlink(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def _rm(path: str) -> None:
    """`rm(path, {recursive, force})`."""
    try:
        if stat.S_ISDIR(os.lstat(path).st_mode):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    except FileNotFoundError:
        pass


def _hash_file_sync(path: str) -> tuple[str, int]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    h = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


async def _hash_file(path: str) -> tuple[str, int]:
    """(sha256, bytes); refuses a symlink."""
    return await asyncio.to_thread(_hash_file_sync, path)


def _copy_exclusive(src: str, dst: str) -> None:
    with open(src, "rb") as fin, open(dst, "xb") as fout:
        shutil.copyfileobj(fin, fout)


async def _git_raw(
    args: list[str], cwd: str, ceiling: str, timeout_s: float = GIT_STEP_TIMEOUT_S
) -> bytes:
    """Raw git output (patches may be binary and need their final newline)."""
    argv = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "maintenance.auto=false",
        "-c",
        "gc.auto=0",
        *args,
    ]
    try:
        code, out, err_out = await run_in_group(
            argv, timeout_s, cwd=cwd, env=git_env(ceiling)
        )
    except TimeoutError as err:
        raise GitError("git timed out") from err
    except OSError as err:
        raise GitError(f"git failed to start: {err}") from err
    if code:
        stderr = err_out.decode(errors="replace")
        raise GitError(
            f"git {args[0] if args else ''} exited {code}: {stderr.strip()}",
            code=code,
            stderr=stderr,
        )
    if len(out) > _MAX_GIT_OUTPUT:
        raise CheckpointError(
            "env_checkpoint_limit", "a git step exceeded its time or output limit"
        )
    return out


async def _git_to_file(args: list[str], cwd: str, ceiling: str, file: str) -> None:
    out = await _git_raw(args, cwd, ceiling, timeout_s=GIT_STEP_TIMEOUT_S)
    _write_new(file, out)


def _check_store(root: str) -> str:
    """The store root must be a real directory, owned by us, closed to other users."""
    os.makedirs(root, mode=0o700, exist_ok=True)
    st = os.lstat(root)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise CheckpointError(
            "env_checkpoint_invalid", "the checkpoint store is not a real directory"
        )
    if st.st_uid != os.getuid():
        raise CheckpointError(
            "env_checkpoint_invalid", "the checkpoint store belongs to another user"
        )
    if st.st_mode & 0o077:
        raise CheckpointError(
            "env_checkpoint_invalid", "the checkpoint store is open to other users"
        )
    return os.path.realpath(root)


def _task_dir(root: str, task_id: str, create: bool) -> str | None:
    if not _UUID.fullmatch(task_id):
        raise CheckpointError("env_checkpoint_invalid", "malformed task id")
    real = _check_store(root)
    d = os.path.join(real, task_id)
    st = _lstat(d)
    if st is None:
        if not create:
            return None
        try:
            os.mkdir(d, 0o700)
            return d
        except FileExistsError:
            # A concurrent holder created it first: validate theirs like any other.
            st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o077:
        raise CheckpointError(
            "env_checkpoint_invalid", "the task checkpoint directory is not private"
        )
    return d


def _lease_expired(raw: str | None, now: Clock) -> bool:
    try:
        return raw is not None and json.loads(raw)["expires_at"] <= now()
    except Exception:
        return False  # unreadable: fail closed


async def acquire_lease(
    dir: str,
    owner: str,
    now: Clock,
    ttl_ms: float,
    before_takeover: Callable[[], Awaitable[None]] | None = None,
) -> Release:
    """A lease on the task's checkpoint directory: created exclusively, expires after a
    TTL. An expired one is taken over by whoever first creates the takeover token named
    after it, and replaced by an atomic rename: the lease file never goes missing, so
    neither a late taker nor a newcomer can slip in. `before_takeover` lets tests
    interleave racers."""
    file = os.path.join(dir, LEASE_FILE)
    nonce = secrets.token_hex(8)
    text = _json_compact({"owner": owner, "nonce": nonce, "expires_at": now() + ttl_ms})
    tmp = os.path.join(dir, f".lease-{nonce}")
    _write_new(tmp, text)
    try:
        try:
            os.link(tmp, file)  # fails when another holder exists
        except FileExistsError:
            seen = _read_text(file)
            if seen is None or not _lease_expired(seen, now):
                raise CheckpointError(
                    "env_checkpoint_busy",
                    "another holder has the task's checkpoint lease",
                ) from None
            if before_takeover is not None:
                await before_takeover()
            # A token left by a taker that died is expired too, and taken over the same
            # way.
            dead: list[str] = []
            token = os.path.join(dir, f".lease-takeover-{_sha256_of(seen)[:16]}")
            while True:
                try:
                    _write_new(token, text)
                    break
                except FileExistsError:
                    held = _read_text(token)
                    if len(dead) >= 3 or held is None or not _lease_expired(held, now):
                        raise CheckpointError(
                            "env_checkpoint_busy",
                            "another holder is taking over the expired lease",
                        ) from None
                    dead.append(token)
                    token = f"{token}-{_sha256_of(held)[:8]}"
            try:
                if _read_text(file) != seen:
                    raise CheckpointError(
                        "env_checkpoint_busy",
                        "the checkpoint lease changed while taking it over",
                    )
                os.rename(tmp, file)
            finally:
                # Every token here names the lease just replaced (or changed): none
                # guards anything now.
                for t in (token, *dead):
                    _unlink(t)
    finally:
        _unlink(tmp)

    async def release() -> None:
        if _read_text(file) == text:
            _unlink(file)

    return release


@dataclass(frozen=True)
class _WorkspaceCtx:
    ws: str
    ceiling: str
    branch: str


async def _open_workspace(
    group_dir: str, task_id: str, repository_url: str, git: GitRunner
) -> _WorkspaceCtx | None:
    """Identity checks of a source workspace, read-only: real directory, our origin, our
    branch."""
    ws = task_workspace_path(group_dir, task_id)
    st = _lstat(ws)
    if st is None:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise CheckpointError(
            "env_checkpoint_invalid", "the workspace is not a real directory"
        )
    ceiling = os.path.dirname(os.path.realpath(ws))
    dot_git = _lstat(os.path.join(ws, ".git"))
    if dot_git is None or not stat.S_ISDIR(dot_git.st_mode):
        raise CheckpointError(
            "env_checkpoint_invalid", "the workspace is not a git repository"
        )
    try:
        raw = await git(
            [
                "config",
                "--file",
                os.path.join(ws, ".git", "config"),
                "--get-all",
                "remote.origin.url",
            ],
            ws,
            ceiling,
        )
    except Exception:
        raw = ""
    origin = [line for line in raw.split("\n") if line]
    if len(origin) != 1 or not same_repository_remote(origin[0], repository_url):
        raise CheckpointError(
            "env_checkpoint_invalid",
            "the workspace origin does not match the task repository",
        )
    try:
        head = await git(["symbolic-ref", "-q", "HEAD"], ws, ceiling)
    except Exception:
        head = ""
    if head != f"refs/heads/{task_branch(task_id)}":
        raise CheckpointError(
            "env_checkpoint_invalid", "the workspace is not on the task branch"
        )
    return _WorkspaceCtx(ws=ws, ceiling=ceiling, branch=task_branch(task_id))


async def _assert_inert_git(ctx: _WorkspaceCtx, git: GitRunner) -> None:
    """Fails closed unless the workspace's git setup can neither run a program nor read
    elsewhere."""
    err = await find_non_inert_git_config(ctx.ws, ctx.ceiling, git)
    if err:
        raise CheckpointError("env_checkpoint_invalid", err)


def _z(s: str) -> list[str]:
    return [p for p in s.split("\0") if p]


async def _git_or(git: GitRunner, args: list[str], cwd: str, ceiling: str) -> str:
    try:
        return await git(args, cwd, ceiling)
    except Exception:
        return ""


@dataclass
class _Observed:
    head: str | None
    staged: list[str]
    unstaged: list[str]
    untracked: list[str]
    local_commits: int
    sensitive_in_commits: list[str]

    def has_work(self) -> bool:
        """Real local work. A bare HEAD is not work: whether it is behind the checkpoint's
        head is decided against the rebuilt repository."""
        return bool(
            self.local_commits or self.staged or self.unstaged or self.untracked
        )


async def _own_refs(ctx: _WorkspaceCtx, git: GitRunner) -> list[str]:
    """The task branch and the stash: the only refs a checkpoint's own work rests on."""
    stash = await _git_or(
        git, ["rev-parse", "--verify", "-q", "refs/stash"], ctx.ws, ctx.ceiling
    )
    return [f"refs/heads/{ctx.branch}", *(["refs/stash"] if stash else [])]


async def _observe(ctx: _WorkspaceCtx, git: GitRunner) -> _Observed:
    ws, ceiling = ctx.ws, ctx.ceiling
    own = await _own_refs(ctx, git)
    head = (
        await _git_or(git, ["rev-parse", "--verify", "-q", "HEAD"], ws, ceiling)
    ) or None
    diff = [
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--name-only",
        "-z",
    ]
    staged = _z(await git([*diff, "--cached"], ws, ceiling))
    unstaged = _z(await git(diff, ws, ceiling))
    untracked = _z(
        await git(["ls-files", "--others", "--exclude-standard", "-z"], ws, ceiling)
    )
    local_commits = 0
    sensitive: list[str] = []
    if head:
        local_commits = int(
            (
                await git(
                    ["rev-list", "--count", *own, "--not", "--remotes"], ws, ceiling
                )
            )
            or 0
        )
        if local_commits > 0:
            names = _z(
                await git(
                    [
                        "log",
                        *own,
                        "--not",
                        "--remotes",
                        "--name-only",
                        "-z",
                        "--format=",
                    ],
                    ws,
                    ceiling,
                )
            )
            sensitive = sorted({n for n in names if is_sensitive(n)})
    return _Observed(head, staged, unstaged, untracked, local_commits, sensitive)


def _pathspec_excludes() -> list[str]:
    return [
        *(f":(exclude,glob)**/{d}/**" for d in _SENSITIVE_DIRS),
        ":(exclude,glob)**/.env*",
        ":(exclude,glob)**/*.pem",
        ":(exclude,glob)**/*.key",
        ":(exclude,glob)**/id_*",
        ":(exclude,glob)**/.netrc",
        ":(exclude,glob)**/.git-credentials",
        ":(exclude,glob)**/auth.json",
        ":(exclude,glob)**/credentials*",
        ":(exclude,glob)**/.credentials.json",
    ]


_PATCH_ARGS = [
    "diff",
    "--binary",
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--no-renames",
    "--full-index",
    "--src-prefix=a/",
    "--dst-prefix=b/",
]


async def checkpoint_task_workspace(
    *,
    group_dir: str | None,
    store_root: str | None,
    task_id: str,
    attempt: int,
    repository_url: str | None,
    node_id: str | None = None,
    max_bytes: int | None = None,
    git: GitRunner = default_git,
    now: Clock = _now_ms,
    lease_ttl_ms: float | None = None,
) -> CheckpointResult:
    """Write a verified checkpoint of the task workspace. `empty` when nothing is
    unpublished (or no workspace exists). Never modifies the workspace."""
    bad = _precheck(group_dir, store_root, repository_url)
    if bad:
        return _fail(CheckpointResult, *bad)
    assert group_dir and store_root and repository_url
    limit = max_bytes if max_bytes is not None else max_checkpoint_bytes_from_env()
    release: Release | None = None
    tmp: str | None = None
    try:
        ctx = await _open_workspace(group_dir, task_id, repository_url, git)
        if ctx is None:
            return CheckpointResult(ok=True, empty=True)
        await _assert_inert_git(ctx, git)
        seen = await _observe(ctx, git)
        if not (seen.local_commits or seen.staged or seen.unstaged or seen.untracked):
            return CheckpointResult(ok=True, empty=True)
        if (
            len(seen.untracked) > MAX_UNTRACKED_FILES
            or len(seen.staged) + len(seen.unstaged) > MAX_NAMES
        ):
            raise CheckpointError(
                "env_checkpoint_limit", "the workspace has too many changed files"
            )
        dir_ = _task_dir(store_root, task_id, True)
        assert dir_ is not None
        release = await acquire_lease(
            dir_,
            f"checkpoint:{attempt}",
            now,
            lease_ttl_ms if lease_ttl_ms is not None else LEASE_TTL_MS,
        )
        created_ms = now()
        ckpt_id = f"{_stamp(created_ms)}-{secrets.token_hex(6)}"
        tmp = os.path.join(dir_, f".tmp-{ckpt_id}")
        os.mkdir(tmp, 0o700)
        files: list[dict[str, Any]] = []
        total = 0

        async def record(name: str) -> tuple[str, int]:
            nonlocal total
            assert tmp is not None
            sha, size = await _hash_file(os.path.join(tmp, name))
            total += size
            if total > limit:
                raise CheckpointError(
                    "env_checkpoint_limit", "the work exceeds the checkpoint size limit"
                )
            files.append({"name": name, "sha256": sha, "bytes": size})
            return sha, size

        if seen.head:
            bundle = os.path.join(tmp, "work.bundle")
            await git(
                ["bundle", "create", bundle, *(await _own_refs(ctx, git))],
                ctx.ws,
                ctx.ceiling,
            )
            await git(["bundle", "verify", "-q", bundle], ctx.ws, ctx.ceiling)
            os.chmod(bundle, 0o600)
            await record("work.bundle")
        staged = [p for p in seen.staged if not is_sensitive(p)]
        unstaged = [p for p in seen.unstaged if not is_sensitive(p)]
        for label, extra, names in (
            ("staged", ["--cached"], staged),
            ("unstaged", [], unstaged),
        ):
            if not names:
                continue
            await _git_to_file(
                [*_PATCH_ARGS, *extra, "--", ".", *_pathspec_excludes()],
                ctx.ws,
                ctx.ceiling,
                os.path.join(tmp, f"{label}.patch"),
            )
            await record(f"{label}.patch")
        skipped = {
            p
            for p in (*seen.staged, *seen.unstaged, *seen.untracked)
            if is_sensitive(p)
        }
        untracked: list[dict[str, Any]] = []
        nested: list[str] = []
        n = 0
        for rel in seen.untracked:
            if is_sensitive(rel):
                continue
            if rel.endswith("/"):
                # git lists a nested repository as its directory: named, not copied
                nested.append(rel)
                continue
            if not _safe_rel(rel):
                raise CheckpointError(
                    "env_checkpoint_invalid", "an untracked path is unsafe"
                )
            full = os.path.join(ctx.ws, rel)
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(full)
                if os.path.isabs(target) or not _safe_link_target(rel, target):
                    raise CheckpointError(
                        "env_checkpoint_invalid",
                        "an untracked symlink points outside the workspace",
                    )
                untracked.append(
                    {
                        "path": rel,
                        "type": "symlink",
                        "mode": st.st_mode & 0o777,
                        "target": target,
                    }
                )
                continue
            if not stat.S_ISREG(st.st_mode):
                continue  # special files are not copied
            stored = f"untracked-{n}"
            n += 1
            copy = os.path.join(tmp, stored)
            _copy_exclusive(full, copy)
            os.chmod(copy, 0o600)
            sha, size = await record(stored)
            untracked.append(
                {
                    "path": rel,
                    "type": "file",
                    "mode": st.st_mode & 0o777,
                    "stored": stored,
                    "bytes": size,
                    "sha256": sha,
                }
            )
        manifest: Manifest = {
            "format": FORMAT,
            "task_id": task_id,
            "checkpoint_id": ckpt_id,
            "attempt": attempt,
            "node_id": node_id if node_id is not None else default_node_id(),
            "repository_url": repository_url,
            "branch": task_branch(task_id),
            "head": seen.head,
            "created_at": _iso(created_ms),
            "files": files,
            "staged": staged,
            "unstaged": unstaged,
            "untracked": untracked,
            "skipped_sensitive": sorted(skipped),
            "skipped_nested": sorted(nested),
            "sensitive_in_commits": seen.sensitive_in_commits,
        }
        text = _json(manifest)
        _write_new(os.path.join(tmp, MANIFEST), text)
        os.rename(
            tmp, os.path.join(dir_, ckpt_id)
        )  # complete once manifest is in place
        tmp = None
        digest = _sha256_of(text)
        _prune(dir_, ckpt_id)
        return CheckpointResult(
            ok=True,
            id=ckpt_id,
            manifest_sha256=digest,
            ref=checkpoint_ref(ckpt_id, digest),
            bytes=total,
        )
    except Exception as err:
        return _failed(CheckpointResult, err)
    finally:
        if tmp:
            _rm(tmp)
        if release:
            await release()


def _prune(dir_: str, keep: str) -> None:
    """Keep the newest KEEP_PER_TASK complete checkpoints; only this task's, never the
    one just written. A superseded checkpoint is kept and not counted: its bytes are the
    evidence that reconciles its attempt, and supersessions are bounded by the task's
    attempts."""
    ids = [
        i
        for i in sorted(_complete_ids(dir_))
        if _supersession_of(os.path.join(dir_, i)) is None
    ]
    for i in ids[: max(0, len(ids) - KEEP_PER_TASK)]:
        if i != keep:
            _rm(os.path.join(dir_, i))


def _complete_ids(dir_: str) -> list[str]:
    out: list[str] = []
    with os.scandir(dir_) as entries:
        for e in entries:
            if not _CKPT_ID.fullmatch(e.name) or not e.is_dir(follow_symlinks=False):
                continue
            if os.path.exists(os.path.join(dir_, e.name, MANIFEST)):
                out.append(e.name)
    return out


def _work_of(m: Manifest) -> dict[str, Any]:
    """The work a manifest holds, without its identity (id, attempt, time) or repository
    spelling."""
    work = {
        k: v
        for k, v in m.items()
        if k not in ("checkpoint_id", "attempt", "created_at", "repository_url")
    }
    work["files"] = sorted(m["files"], key=lambda f: f["name"])
    work["staged"] = sorted(m["staged"])
    work["unstaged"] = sorted(m["unstaged"])
    work["untracked"] = sorted(m["untracked"], key=lambda u: u["path"])
    return work


@dataclass(frozen=True)
class _Expect:
    task_id: str
    repository_url: str
    node_id: str
    sha256: str | None = None


@dataclass(frozen=True)
class _Verified:
    manifest: Manifest
    manifest_sha256: str
    dir: str


async def _equivalent_attempts(
    dir_: str, ids: list[str], chosen: str, m: Manifest, expect: _Expect
) -> list[tuple[str, str, int]]:
    """(id, sha256, attempt) of the other complete checkpoints of the task that verify
    (same task, repository and node, intact files) and hold byte-identical work to `m`.
    A checkpoint that fails any check, or differs in any byte, is skipped: it stays
    unreconciled."""
    out: list[tuple[str, str, int]] = []
    for i in ids:
        if i == chosen:
            continue
        try:
            other = await _load_verified(dir_, i, expect)
        except Exception:  # noqa: S112
            continue
        if _work_of(other.manifest) == _work_of(m):
            out.append((i, other.manifest_sha256, other.manifest["attempt"]))
    return out


async def _superseded_attempts(
    dir_: str, ids: list[str], covered: dict[str, str], expect: _Expect
) -> list[int]:
    """Attempts of the other checkpoints whose supersession record binds them, directly
    or through other such checkpoints, to one in `covered` (the chosen checkpoint and its
    byte-equal ones, by id and manifest digest). Each superseded checkpoint must still
    verify with the digest its record names and be older than its successor; a missing,
    damaged, rewritten or unbound one is not listed, so its row keeps blocking."""
    out: list[int] = []
    pending = [i for i in ids if i not in covered]
    grew = True
    while grew:
        grew = False
        for i in list(pending):
            s = _supersession_of(os.path.join(dir_, i))
            if s is None:
                pending.remove(i)
                continue
            if (
                covered.get(s.superseded_by.checkpoint_id)
                != s.superseded_by.manifest_sha256
            ):
                continue
            pending.remove(i)
            try:
                v = await _load_verified(
                    dir_,
                    i,
                    _Expect(
                        expect.task_id,
                        expect.repository_url,
                        expect.node_id,
                        s.manifest_sha256 or None,
                    ),
                )
            except Exception:  # noqa: S112
                continue
            if (
                s.checkpoint_id != i
                or s.task_id != expect.task_id
                or s.node_id != expect.node_id
                or s.attempt != v.manifest["attempt"]
                or not s.superseded_by.attempt > v.manifest["attempt"]
            ):
                continue
            covered[i] = v.manifest_sha256
            out.append(v.manifest["attempt"])
            grew = True
    return out


async def _contained_attempts(
    dir_: str,
    ids: list[str],
    covered: dict[str, str],
    chosen: _Verified,
    expect: _Expect,
    git: GitRunner,
) -> list[int]:
    """Attempts of the other checkpoints (not byte-equal, not superseded) whose whole
    work the chosen checkpoint's head commit holds: the restored draft a later attempt
    committed unchanged, on the same or a newer base, before anything was published.
    Each must verify for this task, repository and node, be older than the chosen one on
    every axis (attempt, id, `created_at`), have every own bundle ref (task branch,
    stash) be an ancestor of that head, and have every staged, unstaged and untracked
    path byte-equal (mode and blob, index too when staged) in that head's tree: the
    supersession check (3.3), judged against the chosen checkpoint's own bytes instead
    of a published commit. Anything else, including any failure, is not listed and its
    row keeps blocking. Read-only: it rebuilds in a scratch directory of the store."""
    m = chosen.manifest
    head = m["head"]
    pending = [i for i in ids if i not in covered]
    if not head or not pending:
        return []
    out: list[int] = []
    scratch = tempfile.mkdtemp(prefix=".tmp-contained-", dir=dir_)
    try:
        repo = os.path.join(scratch, "repo")
        os.mkdir(repo, 0o700)
        await _rebuild(repo, dir_, chosen.dir, m, m["repository_url"], git)
        ctx = _WorkspaceCtx(ws=repo, ceiling=dir_, branch=m["branch"])
        for i in pending:
            try:
                o = await _load_verified(dir_, i, expect)
                om = o.manifest
                if (
                    not om["attempt"] < m["attempt"]
                    or not i < m["checkpoint_id"]
                    or not _parse_iso(om["created_at"]) < _parse_iso(m["created_at"])
                ):
                    continue
                if await _uncovered(ctx, dir_, o.dir, om, head, git) is None:
                    out.append(om["attempt"])
            except Exception:  # noqa: S112
                continue
    except Exception:
        return []
    finally:
        _rm(scratch)
    return out


async def _load_verified(dir_: str, id_: str, expect: _Expect) -> _Verified:
    """Reads and verifies one checkpoint; raises CheckpointError on any mismatch."""
    cdir = os.path.join(dir_, id_)
    st = _lstat(cdir)
    if (
        st is None
        or stat.S_ISLNK(st.st_mode)
        or not stat.S_ISDIR(st.st_mode)
        or st.st_mode & 0o077
    ):
        raise CheckpointError(
            "env_checkpoint_invalid", "the checkpoint directory is not private"
        )
    mfile = os.path.join(cdir, MANIFEST)
    mst = _lstat(mfile)
    if mst is None:
        raise CheckpointError(
            "env_checkpoint_unavailable", "the checkpoint is incomplete (no manifest)"
        )
    if not stat.S_ISREG(mst.st_mode):
        raise CheckpointError(
            "env_checkpoint_invalid", "the manifest is not a regular file"
        )
    with open(mfile, "rb") as fh:
        raw_bytes = fh.read()
    digest = _sha256_of(raw_bytes)
    if expect.sha256 and digest != expect.sha256:
        raise CheckpointError(
            "env_checkpoint_invalid",
            "the manifest digest differs from the expected reference",
        )
    try:
        m = json.loads(raw_bytes.decode(errors="replace"))
    except ValueError:
        raise CheckpointError(
            "env_checkpoint_invalid", "the manifest is not valid JSON"
        ) from None
    if not isinstance(m, dict) or m.get("format") not in (FORMAT, LEGACY_FORMAT):
        raise CheckpointError("env_checkpoint_invalid", "unsupported checkpoint format")
    if (
        m.get("task_id") != expect.task_id
        or m.get("checkpoint_id") != id_
        or m.get("branch") != task_branch(expect.task_id)
    ):
        raise CheckpointError(
            "env_checkpoint_invalid", "the checkpoint belongs to another task or branch"
        )
    url = m.get("repository_url")
    if not isinstance(url, str) or not same_repository_remote(
        url, expect.repository_url
    ):
        raise CheckpointError(
            "env_checkpoint_invalid", "the checkpoint belongs to another repository"
        )
    if m.get("node_id") != expect.node_id:
        raise CheckpointError(
            "env_checkpoint_unavailable",
            f"the checkpoint was written on node {m.get('node_id')}; "
            f"there is no proven transport to {expect.node_id}",
        )
    if not all(
        isinstance(m.get(k), list) for k in ("files", "untracked", "staged", "unstaged")
    ):
        raise CheckpointError("env_checkpoint_invalid", "the manifest is malformed")
    head = m.get("head", False)
    if head is not None and not (isinstance(head, str) and _OID.fullmatch(head)):
        raise CheckpointError(
            "env_checkpoint_invalid", "the manifest head is malformed"
        )
    names: set[str] = set()
    for f in m["files"]:
        name = f.get("name")
        if (
            not isinstance(name, str)
            or not _SAFE_NAME.fullmatch(name)
            or name == MANIFEST
            or not isinstance(f.get("sha256"), str)
            or not _SHA256.fullmatch(f["sha256"])
        ):
            raise CheckpointError(
                "env_checkpoint_invalid", "the manifest names an unsafe file"
            )
        fst = _lstat(os.path.join(cdir, name))
        if fst is None:
            raise CheckpointError(
                "env_checkpoint_unavailable",
                f"the checkpoint is incomplete ({name} is missing)",
            )
        if not stat.S_ISREG(fst.st_mode) or fst.st_size != f.get("bytes"):
            raise CheckpointError(
                "env_checkpoint_invalid", f"{name} has the wrong size"
            )
        sha, _ = await _hash_file(os.path.join(cdir, name))
        if sha != f["sha256"]:
            raise CheckpointError("env_checkpoint_invalid", f"{name} fails its hash")
        names.add(name)
    for u in m["untracked"]:
        if not _safe_rel(u.get("path")):
            raise CheckpointError(
                "env_checkpoint_invalid", "an untracked path is unsafe"
            )
        if u.get("type") == "file":
            f = next((x for x in m["files"] if x.get("name") == u.get("stored")), None)
            if (
                f is None
                or f.get("sha256") != u.get("sha256")
                or u["stored"] not in names
            ):
                raise CheckpointError(
                    "env_checkpoint_invalid",
                    "an untracked file is not covered by the manifest",
                )
        elif (
            u.get("type") != "symlink"
            or not isinstance(u.get("target"), str)
            or os.path.isabs(u["target"])
            or not _safe_link_target(u["path"], u["target"])
        ):
            raise CheckpointError(
                "env_checkpoint_invalid", "an untracked entry is unsafe"
            )
    if (m["head"] is not None) != ("work.bundle" in names):
        raise CheckpointError(
            "env_checkpoint_unavailable", "the checkpoint is incomplete (bundle)"
        )
    if (len(m["staged"]) > 0) != ("staged.patch" in names) or (
        len(m["unstaged"]) > 0
    ) != ("unstaged.patch" in names):
        raise CheckpointError(
            "env_checkpoint_unavailable", "the checkpoint is incomplete (patch)"
        )
    return _Verified(manifest=m, manifest_sha256=digest, dir=cdir)


def _restore_proof(
    m: Manifest,
    manifest_sha256: str,
    verified: Literal["restored", "already_present"],
    equivalent: list[int],
    superseded: list[int],
    contained: list[int],
) -> RestoreProof:
    return RestoreProof(
        task_id=m["task_id"],
        repository_url=m["repository_url"],
        node_id=m["node_id"],
        checkpoint_id=m["checkpoint_id"],
        manifest_sha256=manifest_sha256,
        manifest_attempt=m["attempt"],
        equivalent_attempts=equivalent,
        superseded_attempts=superseded,
        contained_attempts=contained,
        verified=verified,
    )


async def restore_task_workspace(
    *,
    group_dir: str | None,
    store_root: str | None,
    task_id: str,
    repository_url: str | None,
    attempt: int,
    expected: ExpectedCheckpoint | None = None,
    node_id: str | None = None,
    git: GitRunner = default_git,
    now: Clock = _now_ms,
    lease_ttl_ms: float | None = None,
) -> RestoreResult:
    """Restore the latest verified checkpoint of the task into its workspace, before any
    model starts. `none` when no checkpoint exists and none was expected. Existing work
    in the destination is never replaced: it must be absent, clean at the checkpoint's base
    (no local commits, no staged, unstaged or untracked changes, HEAD at or behind the
    checkpoint's head), or already equal.
    `expected` is from the task's continuation WIP reference: that exact checkpoint is
    required."""
    bad = _precheck(group_dir, store_root, repository_url)
    if bad:
        return _fail(RestoreResult, *bad)
    assert group_dir and store_root and repository_url
    node = node_id if node_id is not None else default_node_id()
    release: Release | None = None
    tmp: str | None = None
    try:
        dir_ = _task_dir(store_root, task_id, False)
        if dir_ is None:
            if expected:
                raise CheckpointError(
                    "env_checkpoint_unavailable",
                    "the expected checkpoint is not in this node's store",
                )
            return RestoreResult(ok=True, reason="none")
        release = await acquire_lease(
            dir_,
            f"restore:{attempt}",
            now,
            lease_ttl_ms if lease_ttl_ms is not None else LEASE_TTL_MS,
        )
        # A resolved checkpoint's work is published: it is never restored again.
        ids = [
            c
            for c in sorted(_complete_ids(dir_))
            if _resolution_of(os.path.join(dir_, c)) is None
        ]
        if expected:
            if expected.id not in ids:
                raise CheckpointError(
                    "env_checkpoint_unavailable",
                    "the expected checkpoint is not in this node's store",
                )
            chosen = expected.id
        elif ids:
            chosen = ids[-1]
        else:
            return RestoreResult(ok=True, reason="none")
        # Only the chosen checkpoint is validated: a damaged older one does not block a
        # good newer one.
        ex = _Expect(task_id, repository_url, node)
        v = await _load_verified(
            dir_,
            chosen,
            _Expect(
                task_id, repository_url, node, expected.sha256 if expected else None
            ),
        )
        m, digest = v.manifest, v.manifest_sha256
        cdir = os.path.join(dir_, chosen)
        equal = await _equivalent_attempts(dir_, ids, chosen, m, ex)
        same = [e[2] for e in equal]
        covered = {chosen: digest, **{e[0]: e[1] for e in equal}}
        older = await _superseded_attempts(dir_, ids, covered, ex)
        contained = await _contained_attempts(dir_, ids, covered, v, ex, git)
        ws = task_workspace_path(group_dir, task_id)
        root = os.path.dirname(ws)
        os.makedirs(root, mode=0o700, exist_ok=True)
        rst = os.lstat(root)
        if stat.S_ISLNK(rst.st_mode) or not stat.S_ISDIR(rst.st_mode):
            raise CheckpointError(
                "env_checkpoint_invalid", "the workspaces root is not a real directory"
            )
        real_root = os.path.realpath(root)
        if real_root != os.path.join(os.path.realpath(group_dir), TASK_WORKSPACES_DIR):
            raise CheckpointError(
                "env_checkpoint_invalid",
                "the workspaces root resolves outside the group",
            )

        existing = _lstat(ws)
        leftover_head: str | None = None
        if existing is not None:
            try:
                ctx = await _open_workspace(group_dir, task_id, repository_url, git)
            except CheckpointError as err:
                raise CheckpointError("env_checkpoint_conflict", str(err)) from err
            if ctx is None:
                raise CheckpointError(
                    "env_checkpoint_conflict", "the workspace vanished while restoring"
                )
            await _assert_inert_git(ctx, git)
            here = await _observe(ctx, git)
            if _matches_manifest(
                here, m, await _local_heads_match(ctx, git, m)
            ) and await _content_matches(ctx, m, real_root, cdir):
                return RestoreResult(
                    ok=True,
                    reason="already_present",
                    proof=_restore_proof(
                        m, digest, "already_present", same, older, contained
                    ),
                )
            if here.has_work():
                raise CheckpointError(
                    "env_checkpoint_conflict",
                    "the workspace already holds different work; nothing was replaced",
                )
            # A clean checkout may be replaced only when its HEAD is behind the checkpoint's:
            # checked below, in the rebuilt repository that holds the bundle's objects.
            leftover_head = here.head

        tmp = os.path.join(real_root, f".tmp-restore-{task_id}-{secrets.token_hex(4)}")
        os.mkdir(tmp, 0o700)
        await _rebuild(tmp, real_root, cdir, m, repository_url, git)
        built = _WorkspaceCtx(ws=tmp, ceiling=real_root, branch=m["branch"])
        after = await _observe(built, git)
        if not _matches_manifest(after, m, True) or not await _content_matches(
            built, m, real_root, cdir
        ):
            raise CheckpointError(
                "env_checkpoint_invalid",
                "the restored workspace differs from the manifest",
            )
        if existing is not None:
            if leftover_head and leftover_head != m["head"]:
                behind = False
                if m["head"]:
                    try:
                        await git(
                            ["merge-base", "--is-ancestor", leftover_head, m["head"]],
                            tmp,
                            real_root,
                        )
                        behind = True
                    except Exception:
                        behind = False
                if not behind:
                    raise CheckpointError(
                        "env_checkpoint_conflict",
                        "the workspace already holds different work; nothing was replaced",
                    )
            # Verified clean above (no work, HEAD at or behind the checkpoint): move it
            # aside, swap, then drop it.
            aside = os.path.join(
                real_root, f".tmp-leftover-{task_id}-{secrets.token_hex(4)}"
            )
            os.rename(ws, aside)
            try:
                os.rename(tmp, ws)
            except Exception:
                with contextlib.suppress(OSError):
                    os.rename(aside, ws)
                raise
            _rm(aside)
        else:
            os.rename(tmp, ws)
        tmp = None
        return RestoreResult(
            ok=True,
            restored=True,
            id=chosen,
            manifest_sha256=digest,
            head=m["head"],
            proof=_restore_proof(m, digest, "restored", same, older, contained),
        )
    except Exception as err:
        return _failed(RestoreResult, err)
    finally:
        if tmp:
            _rm(tmp)
        if release:
            await release()


async def _rebuild(
    tmp: str,
    ceiling: str,
    cdir: str,
    m: Manifest,
    repository_url: str,
    git: GitRunner,
) -> None:
    """Rebuild a checkpoint's repository in the empty directory `tmp`: its refs, index
    and tree."""

    async def g(args: list[str]) -> str:
        return await git(args, tmp, ceiling)

    await git(["init", "-q", "--template=", tmp], ceiling, ceiling)
    await g(["symbolic-ref", "HEAD", f"refs/heads/{m['branch']}"])
    await g(["remote", "add", "origin", repository_url])
    if m["head"]:
        await g(
            [
                "fetch",
                "-q",
                "--update-head-ok",
                os.path.join(cdir, "work.bundle"),
                "refs/*:refs/*",
            ]
        )
        await g(["reset", "-q", "--hard", m["head"]])
        if await g(["rev-parse", "--verify", "HEAD"]) != m["head"]:
            raise CheckpointError(
                "env_checkpoint_invalid", "the restored head differs from the manifest"
            )
    if m["staged"]:
        await g(["apply", "--index", "--binary", os.path.join(cdir, "staged.patch")])
    if m["unstaged"]:
        await g(["apply", "--binary", os.path.join(cdir, "unstaged.patch")])
    await _normalize_index_modes(tmp, git, ceiling)
    for u in m["untracked"]:
        _restore_untracked(tmp, cdir, u)


async def _normalize_index_modes(tmp: str, git: GitRunner, ceiling: str) -> None:
    """Clear group/other write bits on rebuilt tracked files. Git materializes
    them through this process's umask (an executable arrives group-writable
    under umask 002), while the checkpoint carries only the git mode
    (100644/100755); the restored tree must not depend on who rebuilds it.
    Read and execute bits stay as git applied them, so an unstaged mode
    change survives; untracked files are not in the index and keep their
    recorded modes."""
    out = await git(["ls-files", "-s", "-z"], tmp, ceiling)
    for rec in _z(out):
        path, entry = _split_entry(rec, 2)
        if entry.split(" ", 1)[0] not in ("100644", "100755"):
            continue
        full = os.path.join(tmp, path)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        with contextlib.suppress(OSError):
            os.chmod(full, (st.st_mode & 0o777) & ~0o022)


def _published_proof_error(
    published: PublicationProof, task_id: str, repository_url: str, node_id: str
) -> CheckpointError | None:
    if (
        published.task_id != task_id
        or published.repository_url != repository_url
        or published.branch != task_branch(task_id)
        or (published.node_id is not None and published.node_id != node_id)
        or not _OID.fullmatch(published.sha)
    ):
        return CheckpointError(
            "env_checkpoint_invalid", "the publication proof is for another task"
        )
    return None


async def supersede_checkpoints(
    *,
    group_dir: str | None,
    store_root: str | None,
    task_id: str,
    attempt: int,
    repository_url: str | None,
    published: PublicationProof | None,
    node_id: str | None = None,
    git: GitRunner = default_git,
    now: Clock = _now_ms,
    lease_ttl_ms: float | None = None,
) -> SupersedeResult:
    """Remove the task's checkpoints whose work the published commit provably holds, so
    a stale one no longer conflicts with the workspace after the work was pushed. Under
    the task's lease, the workspace must be clean, hold nothing unpublished and sit at
    the proof's commit; each checkpoint is then judged on its own: every ref in its
    bundle is an ancestor of that commit, and every staged, unstaged and untracked path
    has, in both its rebuilt index and tree, the published entry (mode and blob, or
    absence). Anything unverifiable or not covered is retained. Never touches the
    workspace or the network."""
    bad = _precheck(group_dir, store_root, repository_url)
    if bad:
        return _fail(SupersedeResult, *bad)
    assert group_dir and store_root and repository_url
    if published is None:
        return _fail(
            SupersedeResult, "env_checkpoint_unavailable", "no publication proof"
        )
    node = node_id if node_id is not None else default_node_id()
    release: Release | None = None
    try:
        if err := _published_proof_error(published, task_id, repository_url, node):
            raise err
        dir_ = _task_dir(store_root, task_id, False)
        if dir_ is None:
            return SupersedeResult(ok=True)
        release = await acquire_lease(
            dir_,
            f"supersede:{attempt}",
            now,
            lease_ttl_ms if lease_ttl_ms is not None else LEASE_TTL_MS,
        )
        for e in os.listdir(dir_):
            if e.startswith(TOMBSTONE):
                _rm(os.path.join(dir_, e))
        ctx = await _open_workspace(group_dir, task_id, repository_url, git)
        if ctx is None:
            raise CheckpointError(
                "env_checkpoint_unavailable", "the task has no workspace"
            )
        await _assert_inert_git(ctx, git)
        here = await _observe(ctx, git)
        if (
            here.head != published.sha
            or here.local_commits
            or here.staged
            or here.unstaged
            or here.untracked
        ):
            raise CheckpointError(
                "env_checkpoint_conflict",
                "the workspace is not clean at the published commit; "
                "nothing was superseded",
            )
        superseded: list[str] = []
        retained: list[Retained] = []
        expect = _Expect(task_id, repository_url, node)
        for i in sorted(_complete_ids(dir_)):
            why: str | None
            try:
                v = await _load_verified(dir_, i, expect)
                # Its bytes reconcile its attempt's row: removing them would block it
                # again.
                if _supersession_of(os.path.join(dir_, i)) is not None:
                    retained.append(
                        Retained(i, "the checkpoint is superseded; its bytes are kept")
                    )
                    continue
                why = await _uncovered(
                    ctx, dir_, os.path.join(dir_, i), v.manifest, published.sha, git
                )
            except Exception as err:
                reason, error = _failure_of(err)
                why = f"{reason}: {error}"
            if why:
                retained.append(Retained(i, why))
                continue
            # Hidden by an atomic rename first: a crash before the removal leaves no
            # checkpoint.
            tomb = os.path.join(dir_, f"{TOMBSTONE}{i}")
            os.rename(os.path.join(dir_, i), tomb)
            _rm(tomb)
            superseded.append(i)
        return SupersedeResult(ok=True, superseded=superseded, retained=retained)
    except Exception as err:
        return _failed(SupersedeResult, err)
    finally:
        if release:
            await release()


def resolution_evidence(r: CheckpointResolution) -> ResolutionEvidence:
    record = {
        "checkpoint_id": r.checkpoint_id,
        "manifest_sha256": r.manifest_sha256,
        "node_id": r.node_id,
        "published_sha": r.published_sha,
        "repository_url": r.repository_url,
        "task_id": r.task_id,
    }
    return ResolutionEvidence(record=record, digest=_sha256_of(_json_compact(record)))


def _field_names(cls: Any) -> list[str]:
    return [f.name for f in fields(cls)]


def _resolution_of(cdir: str) -> CheckpointResolution | None:
    raw = _read_text(os.path.join(cdir, RESOLUTION))
    if raw is None:
        return None
    try:
        d = json.loads(raw)
    except ValueError:
        # Unreadable is not a resolution: the checkpoint keeps blocking.
        return None
    if not isinstance(d, dict):
        return None
    return CheckpointResolution(
        **{k: d.get(k) for k in _field_names(CheckpointResolution)}
    )


async def resolve_stale_checkpoint(
    *,
    group_dir: str | None,
    store_root: str | None,
    task_id: str,
    attempt: int,
    repository_url: str | None,
    checkpoint: ExpectedCheckpoint,
    published: PublicationProof | None,
    actor: str,
    reason: str,
    node_id: str | None = None,
    git: GitRunner = default_git,
    now: Clock = _now_ms,
    lease_ttl_ms: float | None = None,
) -> ResolveResult:
    """Operator path for a stale `saved` checkpoint: record that its work is published,
    only on positive evidence, so the fence no longer treats it as unpublished work. On
    the node that wrote it and under the task's lease, the checkpoint must verify
    (manifest pin, files, task, repository, node), the proof's commit must be in the
    task workspace's history, and that commit must hold all of the manifest's work:
    every bundled ref an ancestor of it and every changed path byte-equal to the
    published entry (the same check as supersession). Any miss keeps the fence closed.
    The reason and actor are recorded, never accepted as evidence. Writes
    `resolution.json` beside the manifest and deletes nothing; restore then skips the
    checkpoint. Never touches the workspace or the network."""
    bad = _precheck(group_dir, store_root, repository_url)
    if bad:
        return _fail(ResolveResult, *bad)
    assert group_dir and store_root and repository_url
    if published is None:
        return _fail(
            ResolveResult, "env_checkpoint_unavailable", "no publication proof"
        )
    actor = actor.strip()
    reason = reason.strip()
    if not actor or not reason:
        return _fail(
            ResolveResult,
            "env_checkpoint_invalid",
            "an actor and a reason are required",
        )
    node = node_id if node_id is not None else default_node_id()
    release: Release | None = None
    try:
        if err := _published_proof_error(published, task_id, repository_url, node):
            raise err
        if not _CKPT_ID.fullmatch(checkpoint.id) or not _SHA256.fullmatch(
            checkpoint.sha256
        ):
            raise CheckpointError(
                "env_checkpoint_invalid", "the checkpoint reference is malformed"
            )
        dir_ = _task_dir(store_root, task_id, False)
        if dir_ is None:
            raise CheckpointError(
                "env_checkpoint_unavailable", "this node's store has no such checkpoint"
            )
        release = await acquire_lease(
            dir_,
            f"resolve:{attempt}",
            now,
            lease_ttl_ms if lease_ttl_ms is not None else LEASE_TTL_MS,
        )
        v = await _load_verified(
            dir_,
            checkpoint.id,
            _Expect(task_id, repository_url, node, checkpoint.sha256),
        )
        manifest, digest = v.manifest, v.manifest_sha256
        cdir = os.path.join(dir_, checkpoint.id)
        prior = _resolution_of(cdir)
        if (
            prior is not None
            and prior.manifest_sha256 == digest
            and prior.published_sha == published.sha
        ):
            return ResolveResult(
                ok=True,
                resolution=prior,
                evidence=resolution_evidence(prior),
                already=True,
            )
        ctx = await _open_workspace(group_dir, task_id, repository_url, git)
        if ctx is None:
            raise CheckpointError(
                "env_checkpoint_unavailable", "the task has no workspace"
            )
        await _assert_inert_git(ctx, git)
        await _assert_commit_known(ctx, published.sha, git)
        why = await _uncovered(ctx, dir_, cdir, manifest, published.sha, git)
        if why:
            raise CheckpointError(
                "env_checkpoint_conflict", f"the work is not published: {why}"
            )
        resolution = CheckpointResolution(
            format=RESOLUTION_FORMAT,
            task_id=task_id,
            repository_url=manifest["repository_url"],
            node_id=node,
            checkpoint_id=checkpoint.id,
            manifest_sha256=digest,
            published_sha=published.sha,
            branch=manifest["branch"],
            actor=actor,
            reason=reason[:500],
            resolved_at=_iso(now()),
        )
        _write_new(
            os.path.join(cdir, RESOLUTION),
            f"{_json(asdict(resolution))}\n",
            overwrite=prior is not None,
        )
        return ResolveResult(
            ok=True, resolution=resolution, evidence=resolution_evidence(resolution)
        )
    except Exception as err:
        return _failed(ResolveResult, err)
    finally:
        if release:
            await release()


async def _assert_commit_known(ctx: _WorkspaceCtx, sha: str, git: GitRunner) -> None:
    known = await _git_or(
        git, ["cat-file", "-t", f"{sha}^{{commit}}"], ctx.ws, ctx.ceiling
    )
    if known != "commit":
        raise CheckpointError(
            "env_checkpoint_unavailable",
            "the published commit is not in the task workspace; fetch it first",
        )


def _supersession_of(cdir: str) -> CheckpointSupersession | None:
    raw = _read_text(os.path.join(cdir, SUPERSESSION))
    if raw is None:
        return None
    try:
        s = json.loads(raw)
        by = s["superseded_by"]
        # Unreadable or malformed is not a supersession: the checkpoint keeps blocking.
        if (
            s.get("format") != SUPERSESSION_FORMAT
            or not isinstance(by["checkpoint_id"], str)
            or not isinstance(by["manifest_sha256"], str)
            or isinstance(by["attempt"], bool)
            or not isinstance(by["attempt"], int | float)
        ):
            return None
        fields = {k: s.get(k) for k in _field_names(CheckpointSupersession)}
        fields["superseded_by"] = SupersededBy(
            **{k: by.get(k) for k in _field_names(SupersededBy)}
        )
        return CheckpointSupersession(**fields)
    except Exception:
        return None


async def supersede_older_checkpoint(
    *,
    group_dir: str | None,
    store_root: str | None,
    task_id: str,
    attempt: int,
    repository_url: str | None,
    older: ExpectedCheckpoint,
    newer: ExpectedCheckpoint,
    published: PublicationProof | None,
    actor: str,
    reason: str,
    node_id: str | None = None,
    git: GitRunner = default_git,
    now: Clock = _now_ms,
    lease_ttl_ms: float | None = None,
) -> SupersedeOlderResult:
    """Operator path for an older `saved` checkpoint once a newer one of the same task is
    saved at the published head. On the node that wrote both and under the task's lease:
    both checkpoints verify by their exact references, the older one is from an earlier
    attempt and was written first, the newer one's head is the proof's commit, that
    commit is in the task workspace's history, and every own ref of the older bundle
    (task branch, stash) is that commit or its ancestor. Its staged, unstaged and
    untracked content may differ from the published tree (a whole-tree snapshot on an
    older base): it is recorded, not judged, and the bytes stay on disk. A missing,
    damaged or foreign older checkpoint is `env_checkpoint_unavailable`/`invalid`, and
    an unpublished own ref (the only copy of a commit) is `env_checkpoint_conflict`.
    Writes `supersession.json` beside the older manifest and deletes nothing. Never
    touches the workspace or the network."""
    bad = _precheck(group_dir, store_root, repository_url)
    if bad:
        return _fail(SupersedeOlderResult, *bad)
    assert group_dir and store_root and repository_url
    if published is None:
        return _fail(
            SupersedeOlderResult, "env_checkpoint_unavailable", "no publication proof"
        )
    actor = actor.strip()
    reason = reason.strip()
    if not actor or not reason:
        return _fail(
            SupersedeOlderResult,
            "env_checkpoint_invalid",
            "an actor and a reason are required",
        )
    node = node_id if node_id is not None else default_node_id()
    release: Release | None = None
    try:
        if err := _published_proof_error(published, task_id, repository_url, node):
            raise err
        for ref in (older, newer):
            if not _CKPT_ID.fullmatch(ref.id) or not _SHA256.fullmatch(ref.sha256):
                raise CheckpointError(
                    "env_checkpoint_invalid", "a checkpoint reference is malformed"
                )
        if older.id == newer.id:
            raise CheckpointError(
                "env_checkpoint_invalid", "a checkpoint cannot supersede itself"
            )
        dir_ = _task_dir(store_root, task_id, False)
        if dir_ is None:
            raise CheckpointError(
                "env_checkpoint_unavailable", "this node's store has no such checkpoint"
            )
        release = await acquire_lease(
            dir_,
            f"supersede-older:{attempt}",
            now,
            lease_ttl_ms if lease_ttl_ms is not None else LEASE_TTL_MS,
        )
        n = await _load_verified(
            dir_, newer.id, _Expect(task_id, repository_url, node, newer.sha256)
        )
        if n.manifest["head"] != published.sha:
            raise CheckpointError(
                "env_checkpoint_conflict",
                "the newer checkpoint's head is not the published commit",
            )
        # Fails closed when the older bytes are gone: then it may be the only copy.
        if _lstat(os.path.join(dir_, older.id)) is None:
            raise CheckpointError(
                "env_checkpoint_unavailable",
                "the older checkpoint is not in this node's store; "
                "nothing proves its work survives",
            )
        o = await _load_verified(
            dir_, older.id, _Expect(task_id, repository_url, node, older.sha256)
        )
        if (
            not o.manifest["attempt"] < n.manifest["attempt"]
            or not older.id < newer.id
            or not _parse_iso(o.manifest["created_at"])
            < _parse_iso(n.manifest["created_at"])
        ):
            raise CheckpointError(
                "env_checkpoint_invalid",
                "the older checkpoint is not from an earlier attempt than the newer one",
            )
        cdir = os.path.join(dir_, older.id)
        prior = _supersession_of(cdir)
        if (
            prior is not None
            and prior.manifest_sha256 == o.manifest_sha256
            and prior.superseded_by.checkpoint_id == newer.id
            and prior.superseded_by.manifest_sha256 == n.manifest_sha256
            and prior.published_sha == published.sha
        ):
            return SupersedeOlderResult(ok=True, supersession=prior, already=True)
        ctx = await _open_workspace(group_dir, task_id, repository_url, git)
        if ctx is None:
            raise CheckpointError(
                "env_checkpoint_unavailable", "the task has no workspace"
            )
        await _assert_inert_git(ctx, git)
        await _assert_commit_known(ctx, published.sha, git)
        refs = await _own_refs_unpublished(ctx, cdir, o.manifest, published.sha, git)
        if refs:
            raise CheckpointError(
                "env_checkpoint_conflict",
                f"the older checkpoint holds unpublished commits: {refs}",
            )
        content = (
            await _uncovered(ctx, dir_, cdir, o.manifest, published.sha, git)
        ) or "published"
        supersession = CheckpointSupersession(
            format=SUPERSESSION_FORMAT,
            task_id=task_id,
            repository_url=o.manifest["repository_url"],
            node_id=node,
            checkpoint_id=older.id,
            manifest_sha256=o.manifest_sha256,
            attempt=o.manifest["attempt"],
            superseded_by=SupersededBy(
                checkpoint_id=newer.id,
                manifest_sha256=n.manifest_sha256,
                attempt=n.manifest["attempt"],
                head=published.sha,
            ),
            published_sha=published.sha,
            branch=o.manifest["branch"],
            content=content[:500],
            actor=actor,
            reason=reason[:500],
            superseded_at=_iso(now()),
        )
        _write_new(
            os.path.join(cdir, SUPERSESSION),
            f"{_json(asdict(supersession))}\n",
            overwrite=prior is not None,
        )
        return SupersedeOlderResult(ok=True, supersession=supersession)
    except Exception as err:
        return _failed(SupersedeOlderResult, err)
    finally:
        if release:
            await release()


def _parse_iso(s: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _split_entry(rec: str, fields: int) -> tuple[str, str]:
    """`<mode> <type|oid> ...\\t<path>` -> (path, "<mode> <oid>")."""
    tab = rec.index("\t")
    parts = rec[:tab].split(" ")
    oid = parts[2] if fields == 3 else parts[1]
    return rec[tab + 1 :], f"{parts[0]} {oid}"


async def _uncovered(
    ctx: _WorkspaceCtx,
    dir_: str,
    cdir: str,
    m: Manifest,
    sha: str,
    git: GitRunner,
) -> str | None:
    """None when the published commit holds all of the checkpoint's work, else why not."""
    # Skipped sensitive files and nested repositories were never saved, so removing the
    # checkpoint loses none of them: only what it holds is judged.
    refs = await _own_refs_unpublished(ctx, cdir, m, sha, git)
    if refs:
        return refs
    paths = list(
        dict.fromkeys(
            [*m["staged"], *m["unstaged"], *(u["path"] for u in m["untracked"])]
        )
    )
    if not paths:
        return None
    if not all(_safe_rel(p) for p in paths):
        return "the manifest names an unsafe path"
    literal = ["--literal-pathspecs"]
    # `<mode> <type> <oid>\t<path>`
    ls_tree = await git(
        [*literal, "ls-tree", "-r", "-z", "--full-tree", sha, "--", *paths],
        ctx.ws,
        ctx.ceiling,
    )
    published = dict(_split_entry(rec, 3) for rec in _z(ls_tree))
    scratch = tempfile.mkdtemp(prefix=".tmp-supersede-", dir=dir_)
    try:
        repo = os.path.join(scratch, "repo")
        os.mkdir(repo, 0o700)
        await _rebuild(repo, dir_, cdir, m, m["repository_url"], git)
        # `<mode> <oid> <stage>\t<path>`
        index = (
            dict(
                _split_entry(rec, 2)
                for rec in _z(
                    await git(
                        [*literal, "ls-files", "-s", "-z", "--", *m["staged"]],
                        repo,
                        dir_,
                    )
                )
            )
            if m["staged"]
            else {}
        )
        algo = "sha256" if len(sha) == 64 else "sha1"
        for p in paths:
            want = published.get(p)
            # A staged path's index is work too; an unstaged-only one indexes the
            # bundled head.
            if p in m["staged"] and index.get(p) != want:
                return f"the staged {p} differs from the published commit"
            if _tree_entry(os.path.join(repo, p), algo) != want:
                return f"{p} differs from the published commit"
        return None
    finally:
        _rm(scratch)


async def _own_refs_unpublished(
    ctx: _WorkspaceCtx, cdir: str, m: Manifest, sha: str, git: GitRunner
) -> str | None:
    """None when every own ref of the checkpoint's bundle (its task branch, which must
    be the manifest head, and the stash) is the published commit or its ancestor, else
    why not. Other refs an older bundle carries (remote-tracking branches of other
    tasks) are not its work. An unborn checkpoint has no refs."""
    if not m["head"]:
        return None
    listing = await git(
        ["bundle", "list-heads", os.path.join(cdir, "work.bundle")], ctx.ws, ctx.ceiling
    )
    mine: dict[str, str] = {}
    branch_ref = f"refs/heads/{m['branch']}"
    for line in listing.split("\n"):
        if not line:
            continue
        parts = line.split(" ")
        if len(parts) >= 2 and parts[1] in (branch_ref, "refs/stash"):
            mine[parts[1]] = parts[0]
    if branch_ref not in mine:
        return f"{branch_ref} is not in the checkpoint bundle"
    if mine[branch_ref] != m["head"]:
        return f"{branch_ref} is not the checkpoint's head"
    for ref, oid in mine.items():
        try:
            await git(["merge-base", "--is-ancestor", oid, sha], ctx.ws, ctx.ceiling)
        except Exception:
            return f"{ref} is not in the published commit"
    return None


def _tree_entry(file: str, algo: str) -> str | None:
    """A path as git would record it, `<mode> <blob id>`; None when absent."""
    st = _lstat(file)
    if st is None:
        return None

    def blob(body: bytes) -> str:
        h = hashlib.new(algo)
        h.update(f"blob {len(body)}\0".encode())
        h.update(body)
        return h.hexdigest()

    if stat.S_ISLNK(st.st_mode):
        return f"120000 {blob(os.fsencode(os.readlink(file)))}"
    if not stat.S_ISREG(st.st_mode):
        return "other"
    with open(file, "rb") as fh:
        body = fh.read()
    return f"{'100755' if st.st_mode & 0o100 else '100644'} {blob(body)}"  # as git does


async def _local_heads_match(ctx: _WorkspaceCtx, git: GitRunner, m: Manifest) -> bool:
    if not m["head"]:
        return True
    head = await _git_or(
        git, ["rev-parse", "--verify", "-q", "HEAD"], ctx.ws, ctx.ceiling
    )
    return head == m["head"]


def _same_set(a: list[str], b: list[str]) -> bool:
    return len(a) == len(b) and sorted(a) == sorted(b)


_INDEX_IDS = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+", re.M)


def _drop_object_ids(buf: bytes) -> str:
    """Format 1 patches were written with git's auto-abbreviated object ids, whose length
    depends on the object count of the repository that produced them. Dropping the ids
    from the `index` lines (keeping the mode) leaves every path, mode, hunk and binary
    payload to compare."""
    return _INDEX_IDS.sub("index", buf.decode("latin1"))


async def _content_matches(
    ctx: _WorkspaceCtx, m: Manifest, scratch_root: str, cdir: str
) -> bool:
    """True when the workspace content equals the manifest: the staged and unstaged
    patches regenerate to the recorded hashes and every untracked file or link is
    identical. Names alone are not enough: the same paths can hold different bytes."""
    scratch = tempfile.mkdtemp(prefix=".tmp-compare-", dir=scratch_root)
    try:
        for label, extra in (("staged", ["--cached"]), ("unstaged", [])):
            if not m[label]:
                continue
            want = next(
                (f["sha256"] for f in m["files"] if f["name"] == f"{label}.patch"), None
            )
            file = os.path.join(scratch, f"{label}.patch")
            await _git_to_file(
                [*_PATCH_ARGS, *extra, "--", ".", *_pathspec_excludes()],
                ctx.ws,
                ctx.ceiling,
                file,
            )
            if m["format"] == LEGACY_FORMAT:
                # The stored patch was already verified against the manifest hash when
                # it was loaded.
                with open(os.path.join(cdir, f"{label}.patch"), "rb") as fh:
                    recorded = fh.read()
                with open(file, "rb") as fh:
                    current = fh.read()
                if _drop_object_ids(recorded) != _drop_object_ids(current):
                    return False
            elif (await _hash_file(file))[0] != want:
                return False
        for u in m["untracked"]:
            full = os.path.join(ctx.ws, u["path"])
            st = _lstat(full)
            if st is None:
                return False
            if u["type"] == "symlink":
                if not stat.S_ISLNK(st.st_mode) or os.readlink(full) != u["target"]:
                    return False
            elif (
                not stat.S_ISREG(st.st_mode)
                or (await _hash_file(full))[0] != u["sha256"]
            ):
                return False
        return True
    finally:
        _rm(scratch)


def _matches_manifest(o: _Observed, m: Manifest, head_ok: bool) -> bool:
    """True when the observed workspace is exactly the checkpointed work (names and HEAD
    only)."""
    if not head_ok or o.head != m["head"]:
        return False

    def tracked(names: list[str]) -> list[str]:
        return [p for p in names if not is_sensitive(p)]

    return (
        _same_set(tracked(o.staged), m["staged"])
        and _same_set(tracked(o.unstaged), m["unstaged"])
        and _same_set(
            [p for p in o.untracked if not is_sensitive(p) and not p.endswith("/")],
            [u["path"] for u in m["untracked"]],
        )
    )


def _restore_untracked(tmp: str, cdir: str, u: dict[str, Any]) -> None:
    parts = u["path"].split("/")
    parent = tmp
    for part in parts[:-1]:
        parent = os.path.join(parent, part)
        st = _lstat(parent)
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise CheckpointError(
                "env_checkpoint_invalid", "a restored path crosses a symlink"
            )
        if st is None:
            os.mkdir(parent, 0o755)
    target = os.path.join(parent, parts[-1])
    if _lstat(target) is not None:
        raise CheckpointError(
            "env_checkpoint_invalid", "a restored untracked path already exists"
        )
    if u["type"] == "symlink":
        os.symlink(u["target"], target)
        return
    _copy_exclusive(os.path.join(cdir, u["stored"]), target)
    os.chmod(target, u["mode"] & 0o777)
    if _hash_file_sync(target)[0] != u["sha256"]:
        raise CheckpointError(
            "env_checkpoint_invalid", "a restored file fails its hash"
        )
