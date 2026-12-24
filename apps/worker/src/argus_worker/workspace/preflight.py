"""Repository preflight: is this attempt's repository leased, readable and, for a task
that pushes, writable?
(docs/specs/failure-classes.spec.md 3.3.1)"""

from __future__ import annotations

import logging
import re
import tempfile
from dataclasses import dataclass

from argus_worker.api_client import ForgeProxyLease

from .git import GitError, GitRunner
from .repository import normalize_repository_url

log = logging.getLogger("argus_worker")

_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # known to every git
_PROBE_REF = "refs/heads/argus-write-check"
_NON_PRINTABLE = re.compile(r"[^\x20-\x7e]+")
_URL_USERINFO = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s/?#@]*@", re.IGNORECASE)
_PROXY_VAR = re.compile(r"\b((?:https?|all|no)_proxy\s*[=:]\s*)\S+", re.IGNORECASE)
_TOKEN_SHAPES = re.compile(
    r"\b(?:bearer\s+|sk-|eyJ|ghp_|github_pat_)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE
)
_SECRET_ASSIGN = re.compile(
    r"((?:token|secret|password|passwd|pwd|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"']?)"
    r"[^\s\"',;]+",
    re.IGNORECASE,
)
_GIT_AUTH_DENIED = re.compile(
    r"(?:401|403|Authentication failed|could not read Username|repo_scope_denied|denied)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PreflightFailure:
    reason: str
    error: str


def _safe_text(text: str, max_length: int = 500) -> str:
    """Bounded, printable, credential-scrubbed text for errors not of our making."""
    text = _NON_PRINTABLE.sub(" ", text)
    text = _URL_USERINFO.sub(r"\1[redacted]@", text)
    text = _PROXY_VAR.sub(r"\1[redacted]", text)
    text = _TOKEN_SHAPES.sub("[redacted]", text)
    text = _SECRET_ASSIGN.sub(r"\1[redacted]", text)
    return text[:max_length]


async def _push_denied(clone_url: str, git: GitRunner) -> str | None:
    """What the forge said when it refused a push, or None. A dry run asks for the push
    advertisement, which needs write access, and sends nothing. Anything but a refusal
    proves nothing, so it does not stop the task."""
    try:
        with tempfile.TemporaryDirectory(prefix="argus-write-check-") as tmp:
            await git(["init", "--quiet", "--bare"], tmp, tmp)
            identity = ["-c", "user.name=argus", "-c", "user.email=argus@localhost"]
            commit = await git(
                [*identity, "commit-tree", _EMPTY_TREE, "-m", "write check"], tmp, tmp
            )
            push = ["push", "--dry-run", clone_url, f"{commit}:{_PROBE_REF}"]
            try:
                await git(push, tmp, tmp)
            except GitError as err:
                text = err.stderr or str(err)
                if _GIT_AUTH_DENIED.search(text):
                    return text
                raise
    except (GitError, OSError) as err:
        text = getattr(err, "stderr", "") or str(err)
        log.warning("push access not checked: %s", _safe_text(text))
    return None


async def run_repository_preflight(
    lease: ForgeProxyLease,
    repository_url: str,
    *,
    git: GitRunner,
    cwd: str,
    write: bool = False,
) -> PreflightFailure | None:
    """None when `lease` is for this repository and `git`, which goes through the
    credential proxy, can read it and, with `write`, may push to it."""
    n = normalize_repository_url(repository_url)
    leased = f"{lease.provider}/{lease.host}/{lease.owner}/{lease.repo}"
    if leased.lower() != f"{n.provider}/{n.host}/{n.owner}/{n.repo}".lower():
        return PreflightFailure(
            "env_repository_unavailable",
            "repository preflight assignment_missing: the leased forge credential is"
            " for another repository",
        )
    try:
        await git(["ls-remote", "--heads", n.clone_url], cwd, cwd)
    except GitError as err:
        text = err.stderr or str(err)
        denied = _GIT_AUTH_DENIED.search(text)
        outcome = "forge_denied" if denied else "network_failure"
    except Exception as err:
        text, outcome = str(err), "session_failure"
    else:
        denied_push = await _push_denied(n.clone_url, git) if write else None
        if denied_push is None:
            return None
        return PreflightFailure(
            "env_repository_unavailable",
            "repository preflight write_denied: the forge credential cannot push to"
            f" this repository: {_safe_text(denied_push)}",
        )
    return PreflightFailure(
        "env_repository_unreachable",
        f"repository preflight {outcome}: {_safe_text(text)}",
    )
