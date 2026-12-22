"""Host side of the narrowly scoped git write bridge (`argus-task commit` and bridged
`argus-task deliver`).

Under Codex's `workspace-write` Bubblewrap sandbox, `<workdir>/.git` is mounted read-only
so the model cannot tamper with `.git/config`, hooks, alternates, or refs, and network is
unshared. Rather than making `.git` writable or relaxing bwrap/seccomp/AppArmor, this relay
serves three narrowly scoped, host-validated operations for `repository:write` tasks over a
dedicated per-attempt bridge directory (`<group_dir>/argus-task-git-bridge`):

- `commit`: stage validated relative paths (or `--all`) and create one commit on the task
  branch with host-enforced git identity and commit-attribution rules.
- `sync`: fetch the base branch through the attempt's Credential Proxy and rebase cleanly
  onto it when behind (aborting and reporting conflicts otherwise).
- `publish`: verify the exact HEAD and clean worktree after in-container pre-push checks,
  check outgoing commits for prohibited attribution trailers, push ONLY
  `HEAD:refs/heads/<task_branch>` through the Credential Proxy, and open/update the PR.

Read-only tasks never create the bridge directory, never advertise the status file, and are
refused even if a request is injected. Host git always runs hardened (`core.hooksPath=/dev/null`,
`core.fsmonitor=false`, `maintenance.auto=false`, `gc.auto=0`, `GIT_CONFIG_NOSYSTEM=1`,
`GIT_CONFIG_GLOBAL=/dev/null`) after verifying `.git/config` is inert and still points
`core.hooksPath` at `/usr/local/lib/argus/git-hooks`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import ssl
import stat
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx2 as httpx
from argus_worker.delivery import GitIdentity
from argus_worker.workspace.checkout import (
    TASK_WORKSPACES_DIR,
    WORKER_GIT_HOOKS_PATH,
    find_non_inert_git_config,
    task_branch,
    task_workspace_path,
)
from argus_worker.workspace.git import GitError, GitRunner, default_git, git_with_env
from argus_worker.workspace.repository import (
    has_credentials,
    normalize_repository_url,
    same_repository_remote,
)

from ._common import Clock, assert_real_dir, reset_relay_file
from .spool import (
    Bridge,
    Parsed,
    Refusal,
    SpoolRelay,
    SpoolRequest,
    parse_request,
    reset_spool,
)
from .spool import Stored as GitBridgeStored

# Local stat/realpath aliases matching `workspace/checkout.py` (a few local stat calls).
_realpath = os.path.realpath
_lexists = os.path.lexists

# Dedicated bridge directory under `<group_dir>` so Codex `workspace-write` can add ONLY
# this directory to `writable_roots`, leaving `<workdir>/.git`, `<group_dir>`, and all
# sibling workspaces read-only.
GIT_BRIDGE_DIR_NAME = "argus-task-git-bridge"
GIT_BRIDGE_ENV = "ARGUS_GIT_BRIDGE_DIR"
GIT_REQUESTS_FILE = "argus-task-git.jsonl"
GIT_RECEIPTS_FILE = "argus-task-git-receipts.jsonl"
GIT_STATUS_FILE = "argus-task-git-status.json"
GIT_SPOOL_DIR = "argus-task-git-spool"
GIT_RESPONSES_DIR = "argus-task-git-responses"
GIT_PROTOCOL = 1
GIT_CAPABILITY = "git-write"
GIT_OPERATIONS = ("commit", "sync", "publish", "forge_read")
GIT_MAX_BYTES = 262_144  # 256 KiB (PR body limit)
COMMIT_MESSAGE_MAX_BYTES = 65_536
MAX_STAGE_PATHS = 500
MAX_PATH_LEN = 512
FORGE_READ_MAX_REQUESTS = 1000
FORGE_READ_MAX_JSON_BYTES = 2 * 1024 * 1024  # 2 MiB
FORGE_READ_MAX_LOG_BYTES = 4 * 1024 * 1024  # 4 MiB
FORGE_READ_ERROR_BODY_BYTES = 4096
FORGE_READ_MIN_TIMEOUT_MS = 500
FORGE_READ_MAX_TIMEOUT_MS = 15_000
FORGE_READ_DEFAULT_TIMEOUT_MS = 10_000
FORGE_READ_MAX_REDIRECT_HOPS = 3
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SHA_HEX = re.compile(r"^[0-9a-fA-F]{7,64}$")
_ISO_TS = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2}))?$"
)
_SAFE_TOKEN = re.compile(r"^[a-z_]{1,32}$")
_FORGE_READ_ALLOWED_HEADERS = (
    "content-type",
    "link",
    "x-total-count",
    "x-ratelimit-remaining",
    "retry-after",
)
_FORGE_READ_ALLOWED_KEYS = frozenset({"path", "query", "repository", "timeout_ms"})
_FORGE_READ_FORBIDDEN_KEYS = frozenset(
    {
        "method",
        "url",
        "headers",
        "body",
        "host",
        "origin",
        "proxy",
        "token",
        "authorization",
    }
)
_GITHUB_LOG_STORAGE_HOSTS = (
    ".actions.githubusercontent.com",
    ".blob.core.windows.net",
)
_FORGE_READ_PATHS: tuple[tuple[re.Pattern[str], frozenset[str], bool], ...] = (
    # PR metadata (head SHA, state, merged, mergeability)
    (re.compile(r"^/pulls/[1-9][0-9]{0,9}$"), frozenset(), False),
    # PR reviews (changes_requested, wait review)
    (
        re.compile(r"^/pulls/[1-9][0-9]{0,9}/reviews$"),
        frozenset({"page", "per_page", "limit"}),
        False,
    ),
    # PR / issue comments (reviewFindings, wait review)
    (
        re.compile(r"^/issues/[1-9][0-9]{0,9}/comments$"),
        frozenset({"page", "per_page", "limit", "since"}),
        False,
    ),
    # GitHub check runs for exact commit SHA
    (
        re.compile(r"^/commits/[0-9a-fA-F]{7,64}/check-runs$"),
        frozenset({"page", "per_page"}),
        False,
    ),
    # Combined commit status
    (
        re.compile(r"^/commits/[0-9a-fA-F]{7,64}/status$"),
        frozenset({"per_page", "limit"}),
        False,
    ),
    # Paginated commit statuses (Gitea reviewSignals)
    (
        re.compile(r"^/commits/[0-9a-fA-F]{7,64}/statuses$"),
        frozenset({"page", "per_page", "limit"}),
        False,
    ),
    # Gitea commit statuses
    (re.compile(r"^/statuses/[0-9a-fA-F]{7,64}$"), frozenset(), False),
    # Actions workflow runs (ci-digest / failureDiagnostics)
    (
        re.compile(r"^/actions/runs$"),
        frozenset(
            {"head_sha", "branch", "status", "event", "page", "per_page", "limit"}
        ),
        False,
    ),
    # Single workflow run (ci-digest --run-id)
    (re.compile(r"^/actions/runs/[1-9][0-9]{0,18}$"), frozenset(), False),
    # Workflow run jobs (ci-digest / failureDiagnostics)
    (
        re.compile(r"^/actions/runs/[1-9][0-9]{0,18}/jobs$"),
        frozenset({"page", "per_page", "limit"}),
        False,
    ),
    # Failed job logs (ci-digest / failureDiagnostics; bounded with strict redirect allowlist)
    (re.compile(r"^/actions/jobs/[1-9][0-9]{0,18}/logs$"), frozenset(), True),
)

# Keep in lockstep with `packages/worker-tools/engines/commit_attribution.py`
# (verified by a parity test).
PROHIBITED_TRAILER_RE = re.compile(
    r"^(?:"
    r"Co-Authored-By|"
    r"Contributed-By|Helped-by|"
    r"Reported-and-fixed-by|"
    r"Suggested-by|"
    r"Thanks-to|"
    r"Acked-and-tested-by"
    r")\s*:",
    re.MULTILINE | re.IGNORECASE,
)

# Keep in lockstep with `argus_api.tasks.pr_body.closing_reference` and `argus-task.mjs`.
_CLOSING_REF_RE = re.compile(
    r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?::[ \t]*|[ \t]+)"
    r"((?:[\w.-]+/[\w.-]+)?#\d+|https?://[^\s/]+/[\w.-]+/[\w.-]+/(?:issues|pulls?)/\d+)",
    re.IGNORECASE,
)

# Forbidden override keys a container must never pass to subvert hooks, identity, or scope.
_FORBIDDEN_REQUEST_KEYS = frozenset(
    {
        "author",
        "author_name",
        "author_email",
        "committer",
        "committer_name",
        "committer_email",
        "no_verify",
        "hooks_path",
        "config",
        "git_dir",
        "work_tree",
        "cwd",
        "workspace",
        "repository",
        "remote",
        "branch",
        "force",
        "force_with_lease",
        "rebased",
    }
)

_GIT_OPERATIONS = (
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase"),
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
)

GIT_BRIDGE = Bridge(
    label="GitBridge",
    request_type="git",
    capability=GIT_CAPABILITY,
    requests_file=GIT_REQUESTS_FILE,
    receipts_file=GIT_RECEIPTS_FILE,
    status_file=GIT_STATUS_FILE,
    spool_dir=GIT_SPOOL_DIR,
    protocol=GIT_PROTOCOL,
    max_requests=50,
    line_max=32 * 1024,  # explicit path lists can hold hundreds of relative paths
    empty_message="bytes must be a positive integer",
)


@dataclass(frozen=True)
class GitBridgeRequest(SpoolRequest):
    op: str
    stage_all: bool = False
    paths: tuple[str, ...] = ()


def git_bridge_path(group_dir: str | Path) -> Path:
    return Path(group_dir) / GIT_BRIDGE_DIR_NAME


def reset_git_bridge(group_dir: str | Path, *, writable: bool) -> Path | None:
    """Create a fresh empty bridge dir when `writable` is True; remove it when False."""
    root = Path(group_dir)
    if not root.is_dir():
        return None
    assert_real_dir(root)
    bridge = root / GIT_BRIDGE_DIR_NAME
    if bridge.is_symlink() or bridge.is_file():
        bridge.unlink()
    elif bridge.exists():
        shutil.rmtree(bridge, ignore_errors=True)
    if not writable:
        return None
    bridge.mkdir(mode=0o777)
    bridge.chmod(0o777)
    reset_spool(bridge, GIT_SPOOL_DIR)
    reset_spool(bridge, GIT_RESPONSES_DIR)
    reset_relay_file(bridge / GIT_REQUESTS_FILE)
    reset_relay_file(bridge / GIT_RECEIPTS_FILE)
    return bridge


def check_commit_message(message: str) -> Refusal | None:
    """Validate commit message text against Argus attribution rules (fail closed)."""
    if not message.strip():
        return Refusal("invalid_request", "commit message must not be empty")
    match = PROHIBITED_TRAILER_RE.search(message)
    if match is not None:
        line = message[match.start() :].splitlines()[0].strip()[:120]
        return Refusal(
            "commit_coauthor_trailer",
            "a commit message must not contain a Co-Authored-By or other co-author "
            f"attribution trailer ({line})",
        )
    return None


def closing_reference(body: str) -> tuple[str, str] | None:
    match = _CLOSING_REF_RE.search(body)
    return (match.group(1), match.group(2)) if match else None


def validate_branch_name(name: str) -> bool:
    if not name or len(name) > 250 or name.startswith("-") or ".." in name:
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in name):
        return False
    return not any(bad in name for bad in ("~", "^", ":", "?", "*", "[", "\\", "@{"))


def _validate_stage_path_syntax(raw: Any) -> str | Refusal:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PATH_LEN:
        return Refusal(
            "invalid_path",
            f"path must be a non-empty string of at most {MAX_PATH_LEN} characters",
        )
    if any(ch in raw for ch in ("\x00", "\r", "\n", "\\")):
        return Refusal("invalid_path", "path contains forbidden characters")
    if raw.startswith(("/", "-")):
        return Refusal(
            "invalid_path",
            "path must be relative to the workspace and not start with '-'",
        )
    parts = [p for p in raw.split("/") if p]
    if not parts:
        return Refusal("invalid_path", "path must name a file inside the workspace")
    for part in parts:
        if part in (".", ".."):
            return Refusal("invalid_path", "path must not contain '.' or '..' segments")
        if part == ".git":
            return Refusal("protected_path", "paths inside .git cannot be staged")
    return "/".join(parts)


def validate_stage_path_in_workspace(rel_path: str, real_ws: str) -> Refusal | None:
    """Confirm `rel_path` syntax and that no parent directory traverses outside `real_ws`."""
    checked = _validate_stage_path_syntax(rel_path)
    if isinstance(checked, Refusal):
        return checked
    parts = checked.split("/")
    cur = real_ws
    # Every existing parent directory component must resolve inside `real_ws`.
    for part in parts[:-1]:
        cur = os.path.join(cur, part)
        if os.path.lexists(cur):
            resolved = os.path.realpath(cur)
            if resolved != real_ws and not resolved.startswith(real_ws + os.sep):
                return Refusal(
                    "outside_workspace",
                    f"path {checked} traverses outside the task workspace",
                )
    return None


def _build(rec: dict[str, Any], base: SpoolRequest) -> GitBridgeRequest | Refusal:
    forbidden = sorted(_FORBIDDEN_REQUEST_KEYS.intersection(rec.keys()))
    if forbidden:
        return Refusal(
            "policy_denied",
            f"forbidden override field(s) in git request: {', '.join(forbidden)}",
        )
    op = rec.get("op")
    if op not in GIT_OPERATIONS:
        return Refusal(
            "invalid_request", f"op must be one of {', '.join(GIT_OPERATIONS)}"
        )
    if op != "commit":
        if "all" in rec or "paths" in rec:
            return Refusal(
                "invalid_request", "all/paths are only valid for op='commit'"
            )
        return GitBridgeRequest(
            base.request_id, base.nonce, base.bytes, base.sha256, op
        )
    stage_all = rec.get("all", False)
    if not isinstance(stage_all, bool):
        return Refusal("invalid_request", "all must be a boolean")
    raw_paths = rec.get("paths", [])
    if not isinstance(raw_paths, list) or len(raw_paths) > MAX_STAGE_PATHS:
        return Refusal(
            "invalid_request",
            f"paths must be an array of at most {MAX_STAGE_PATHS} relative paths",
        )
    if stage_all and raw_paths:
        return Refusal(
            "invalid_request", "pass either all=true or explicit paths, not both"
        )
    if not stage_all and not raw_paths:
        return Refusal(
            "invalid_request", "commit requires all=true or at least one path"
        )
    clean_paths: list[str] = []
    for entry in raw_paths:
        checked = _validate_stage_path_syntax(entry)
        if isinstance(checked, Refusal):
            return checked
        clean_paths.append(checked)
    return GitBridgeRequest(
        base.request_id,
        base.nonce,
        base.bytes,
        base.sha256,
        op,
        stage_all=stage_all,
        paths=tuple(clean_paths),
    )


def parse_git_bridge_request(
    raw: str, task_id: str, attempt: int, max_bytes: int = GIT_MAX_BYTES
) -> Parsed | None:
    return parse_request(raw, GIT_BRIDGE, task_id, attempt, max_bytes, _build)


def _is_real_dir(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _identity_env(identity: GitIdentity) -> dict[str, str]:
    return {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": identity.name,
        "GIT_AUTHOR_EMAIL": identity.email,
        "GIT_COMMITTER_NAME": identity.name,
        "GIT_COMMITTER_EMAIL": identity.email,
    }


def _ssl_context(ca_path: str | None) -> ssl.SSLContext | bool:
    if ca_path:
        return ssl.create_default_context(cafile=ca_path)
    return True


def _proxy_client(proxy_url: str | None, ca_path: str | None) -> httpx.AsyncClient:
    if not proxy_url:
        raise RuntimeError("repository Credential Proxy URL is not configured")
    return httpx.AsyncClient(
        proxy=proxy_url,
        verify=_ssl_context(ca_path),
        trust_env=False,
        timeout=30.0,
        follow_redirects=False,
    )


class _ForgeProxyClient:
    """Minimal credential-free GitHub/Gitea REST client over the attempt's Credential Proxy."""

    def __init__(
        self,
        repository_url: str,
        proxy_url: str | None,
        ca_path: str | None,
        *,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.repo = normalize_repository_url(repository_url)
        self.proxy_url = proxy_url
        self.ca_path = ca_path
        self._client_factory = client_factory

    def _client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return _proxy_client(self.proxy_url, self.ca_path)

    def _headers(self) -> dict[str, str]:
        if self.repo.provider == "github":
            return {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "argus-worker",
            }
        return {"Accept": "application/json", "User-Agent": "argus-worker"}

    def _api_url(self, suffix: str) -> str:
        if self.repo.provider == "github":
            return f"https://api.github.com/repos/{self.repo.owner}/{self.repo.repo}{suffix}"
        return f"{self.repo.origin}/api/v1/repos/{self.repo.owner}/{self.repo.repo}{suffix}"

    async def _request(
        self,
        method: str,
        suffix: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        url = self._api_url(suffix)
        async with self._client() as client:
            res = await client.request(
                method, url, params=params, json=json_body, headers=self._headers()
            )
        if res.status_code >= 400:
            raise RuntimeError(
                f"forge {method} {suffix} failed with HTTP {res.status_code}"
            )
        return res.json()

    async def default_branch(self) -> str:
        data = await self._request("GET", "")
        branch = data.get("default_branch") if isinstance(data, dict) else None
        if not isinstance(branch, str) or not validate_branch_name(branch):
            raise RuntimeError("repository has no valid default branch")
        return branch

    async def find_open_pr(self, head: str, base: str) -> dict[str, Any] | None:
        if self.repo.provider == "github":
            params = {
                "state": "open",
                "head": f"{self.repo.owner}:{head}",
                "base": base,
                "per_page": "50",
            }
        else:
            params = {"state": "open", "limit": "50"}
        data = await self._request("GET", "/pulls", params=params)
        if not isinstance(data, list):
            return None
        for pr in data:
            if not isinstance(pr, dict):
                continue
            pr_head = (pr.get("head") or {}).get("ref")
            pr_base = (pr.get("base") or {}).get("ref")
            if pr_head == head and pr_base == base:
                return pr
        return None

    async def create_pr(
        self, title: str, head: str, base: str, body: str
    ) -> dict[str, Any]:
        data = await self._request(
            "POST",
            "/pulls",
            json_body={"title": title, "head": head, "base": base, "body": body},
        )
        if not isinstance(data, dict):
            raise RuntimeError("forge returned invalid pull request response")
        return data

    async def update_pr(
        self, number: int, *, title: str | None = None, body: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if body is not None:
            payload["body"] = body
        data = await self._request("PATCH", f"/pulls/{number}", json_body=payload)
        if not isinstance(data, dict):
            raise RuntimeError("forge returned invalid pull request update response")
        return data

    async def create_comment(self, number: int, body: str) -> None:
        await self._request(
            "POST", f"/issues/{number}/comments", json_body={"body": body}
        )

    async def read_allowlisted(
        self,
        path: str,
        query: dict[str, str],
        *,
        timeout_ms: int,
        is_logs: bool,
    ) -> tuple[int, dict[str, str], bytes] | Refusal:
        """Execute one strictly read-only GET for an allowlisted repository path over the
        attempt's Credential Proxy, returning `(status, filtered_headers, body)` or a Refusal."""
        url = self._api_url(path)
        max_bytes = FORGE_READ_MAX_LOG_BYTES if is_logs else FORGE_READ_MAX_JSON_BYTES
        headers = self._headers()
        if is_logs:
            headers = {**headers, "Accept": "*/*"}
        timeout_s = timeout_ms / 1000.0
        try:
            async with self._client() as client:
                current_url = url
                current_params: dict[str, str] | None = query or None
                current_headers = headers
                for hop in range(FORGE_READ_MAX_REDIRECT_HOPS + 1):
                    async with client.stream(
                        "GET",
                        current_url,
                        params=current_params,
                        headers=current_headers,
                        timeout=timeout_s,
                        follow_redirects=False,
                    ) as res:
                        status = res.status_code
                        if status in (301, 302, 303, 307, 308):
                            location = res.headers.get("location")
                            if not is_logs:
                                return Refusal(
                                    "policy_denied",
                                    "redirect refused (API redirects are never followed)",
                                )
                            if hop >= FORGE_READ_MAX_REDIRECT_HOPS:
                                return Refusal("policy_denied", "too many redirects")
                            if not location:
                                return Refusal(
                                    "bad_response",
                                    "redirect without a valid location",
                                )
                            next_url = urljoin(current_url, location)
                            if not _is_allowed_log_redirect(next_url, self.repo):
                                return Refusal(
                                    "policy_denied",
                                    "redirect outside the allowlisted forge log storage refused",
                                )
                            current_url = next_url
                            current_params = None
                            # Never forward API headers or credentials across signed-storage redirects.
                            current_headers = {
                                "Accept": "*/*",
                                "User-Agent": "argus-worker",
                            }
                            continue
                        filtered_headers = {
                            k: v
                            for k in _FORGE_READ_ALLOWED_HEADERS
                            if (v := res.headers.get(k)) is not None
                        }
                        if status in (401, 403):
                            # Never echo auth/gateway error bodies.
                            return status, filtered_headers, b""
                        cap = (
                            FORGE_READ_ERROR_BODY_BYTES if status >= 400 else max_bytes
                        )
                        declared = res.headers.get("content-length")
                        if (
                            status < 400
                            and declared is not None
                            and declared.isdigit()
                            and int(declared) > cap
                        ):
                            return Refusal(
                                "limit_exceeded",
                                f"forge response exceeds {cap} byte limit",
                            )
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in res.aiter_bytes():
                            total += len(chunk)
                            if total > cap:
                                if status >= 400:
                                    keep = cap - (total - len(chunk))
                                    if keep > 0:
                                        chunks.append(chunk[:keep])
                                    break
                                return Refusal(
                                    "limit_exceeded",
                                    f"forge response exceeds {cap} byte limit",
                                )
                            chunks.append(chunk)
                        return status, filtered_headers, b"".join(chunks)
                return Refusal("policy_denied", "too many redirects")
        except httpx.TimeoutException:
            return Refusal("forge_timeout", "forge read timed out", retryable=True)
        except (httpx.HTTPError, OSError) as err:
            return Refusal(
                "forge_transport",
                f"forge transport error ({type(err).__name__})",
                retryable=True,
            )
        except RuntimeError as err:
            return Refusal("forge_transport", str(err)[:200], retryable=False)


def _is_allowed_log_redirect(next_url: str, repo: Any) -> bool:
    """Only allow HTTPS redirects without userinfo to GitHub signed job-log storage
    or to the same allowlisted Gitea repository namespace."""
    parts = urlsplit(next_url)
    if (
        parts.scheme != "https"
        or parts.username
        or parts.password
        or not parts.hostname
    ):
        return False
    host = parts.hostname.lower()
    if repo.provider == "github":
        return bool(parts.query) and any(
            host.endswith(suffix) for suffix in _GITHUB_LOG_STORAGE_HOSTS
        )
    origin = f"{parts.scheme}://{parts.netloc}"
    if origin != repo.origin:
        return False
    pathname = parts.path
    if (
        not pathname.startswith("/")
        or pathname.startswith("//")
        or any(bad in pathname.lower() for bad in ("\\", "#", "%2e", "%2f", "%5c"))
        or any(seg in (".", "..") for seg in pathname.split("/"))
    ):
        return False
    api_prefix = f"/api/v1/repos/{repo.owner}/{repo.repo}"
    web_prefix = f"/{repo.owner}/{repo.repo}"
    return pathname in (api_prefix, web_prefix) or pathname.startswith(
        (f"{api_prefix}/", f"{web_prefix}/")
    )


def _validate_forge_query_value(key: str, raw: Any) -> str | Refusal:
    if not isinstance(raw, str) or not raw or len(raw) > 256:
        return Refusal(
            "invalid_request", f"query parameter {key} must be a non-empty string"
        )
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        return Refusal(
            "invalid_request", f"query parameter {key} contains control characters"
        )
    if key == "page":
        if not raw.isdigit() or not (1 <= int(raw) <= 500):
            return Refusal("invalid_request", "page must be an integer in 1..500")
        return raw
    if key in ("per_page", "limit"):
        if not raw.isdigit() or not (1 <= int(raw) <= 100):
            return Refusal("invalid_request", f"{key} must be an integer in 1..100")
        return raw
    if key == "head_sha":
        if not _SHA_HEX.fullmatch(raw):
            return Refusal(
                "invalid_request", "head_sha must be 7-64 hexadecimal characters"
            )
        return raw.lower()
    if key == "since":
        if not _ISO_TS.fullmatch(raw):
            return Refusal(
                "invalid_request", "since must be an ISO 8601 date or timestamp"
            )
        return raw
    if key == "branch":
        if not validate_branch_name(raw):
            return Refusal("invalid_request", "branch must be a valid branch name")
        return raw
    if key in ("status", "event"):
        if not _SAFE_TOKEN.fullmatch(raw):
            return Refusal("invalid_request", f"{key} has an invalid value")
        return raw
    return Refusal("policy_denied", f"query parameter {key} is not allowed")


def validate_forge_read_payload(
    payload: Any, expected_repository_url: str
) -> tuple[str, dict[str, str], int, bool] | Refusal:
    """Validate one `forge_read` request payload against the closed read-only allowlist."""
    if not isinstance(payload, dict):
        return Refusal("invalid_request", "forge_read payload must be a JSON object")
    forbidden = sorted(_FORGE_READ_FORBIDDEN_KEYS.intersection(payload.keys()))
    if forbidden:
        return Refusal(
            "policy_denied",
            f"forbidden field(s) in forge_read request: {', '.join(forbidden)}",
        )
    unknown = sorted(set(payload.keys()) - _FORGE_READ_ALLOWED_KEYS)
    if unknown:
        return Refusal(
            "invalid_request",
            f"unknown field(s) in forge_read request: {', '.join(unknown)}",
        )
    req_repo = payload.get("repository")
    if req_repo is not None and (
        not isinstance(req_repo, str)
        or not req_repo
        or has_credentials(req_repo)
        or not same_repository_remote(req_repo, expected_repository_url)
    ):
        return Refusal(
            "policy_denied",
            "repository does not match the task's allowlisted repository",
        )
    raw_path = payload.get("path")
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or len(raw_path) > 256
        or not raw_path.isascii()
        or any(ch in raw_path for ch in ("%", "\\", "?", "#", " ", "\t", "\r", "\n"))
        or ".." in raw_path
        or "//" in raw_path
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw_path)
    ):
        return Refusal(
            "policy_denied", "path is not in the mediated forge read allowlist"
        )
    matched: tuple[frozenset[str], bool] | None = None
    for pattern, allowed_query, is_logs in _FORGE_READ_PATHS:
        if pattern.fullmatch(raw_path):
            matched = (allowed_query, is_logs)
            break
    if matched is None:
        return Refusal(
            "policy_denied", "path is not in the mediated forge read allowlist"
        )
    allowed_query, is_logs = matched
    raw_query = payload.get("query")
    clean_query: dict[str, str] = {}
    if raw_query is not None:
        if not isinstance(raw_query, dict):
            return Refusal("invalid_request", "query must be an object")
        for key, val in raw_query.items():
            if not isinstance(key, str) or key not in allowed_query:
                return Refusal(
                    "policy_denied",
                    f"query parameter {key!r} is not allowed for this path",
                )
            checked = _validate_forge_query_value(key, val)
            if isinstance(checked, Refusal):
                return checked
            clean_query[key] = checked
    raw_timeout = payload.get("timeout_ms")
    if raw_timeout is None:
        timeout_ms = FORGE_READ_DEFAULT_TIMEOUT_MS
    elif type(raw_timeout) is not int or raw_timeout < 1:
        return Refusal("invalid_request", "timeout_ms must be a positive integer")
    else:
        timeout_ms = max(
            FORGE_READ_MIN_TIMEOUT_MS, min(FORGE_READ_MAX_TIMEOUT_MS, raw_timeout)
        )
    return raw_path, clean_query, timeout_ms, is_logs


def _write_response_file(
    bridge_dir: Path, nonce: str, body: bytes
) -> tuple[str, int, str]:
    """Write a mediated response body into `<bridge_dir>/argus-task-git-responses/<name>`
    without ever following a symlink. Returns `(filename, byte_len, sha256)`."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    digest = hashlib.sha256(body).hexdigest()
    name = f"{nonce}-{secrets.token_hex(8)}"
    temp = f".tmp-{os.getpid()}-{secrets.token_hex(8)}"
    b_fd = os.open(bridge_dir, dir_flags)
    try:
        r_fd = os.open(GIT_RESPONSES_DIR, dir_flags, dir_fd=b_fd)
    except BaseException:
        os.close(b_fd)
        raise
    try:
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o644,
            dir_fd=r_fd,
        )
        try:
            view = memoryview(body)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)
        os.rename(temp, name, src_dir_fd=r_fd, dst_dir_fd=r_fd)
        return name, len(body), digest
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp, dir_fd=r_fd)
        raise
    finally:
        os.close(r_fd)
        os.close(b_fd)


def _undo_note_body(
    reason: str, branch: str, old_head: str, new_head: str, rebased: bool
) -> str:
    restore = (
        f"git push --force-with-lease={branch}:{new_head} origin {old_head}:refs/heads/{branch}"
        if rebased
        else f"git revert --no-edit {old_head}..{new_head}"
    )
    how = (
        "Restore the old head (the branch was rebased and pushed with lease):"
        if rebased
        else "Undo this push (fast-forward), then push:"
    )
    return "\n".join(
        [
            f"Automated push to `{branch}`: {reason}",
            "",
            f"Old head: `{old_head}`",
            f"New head: `{new_head}`",
            "",
            how,
            "",
            "```",
            restore,
            "```",
        ]
    )


def _refused(refusal: Refusal) -> GitBridgeStored:
    return {
        "ok": False,
        "code": refusal.code,
        "message": refusal.message,
        "retryable": refusal.retryable,
    }


def _remote_moved(branch: str, detail: str) -> Refusal:
    return Refusal(
        "remote_moved",
        f"origin/{branch} {detail}; nothing was pushed. Run `argus-task deliver` again; "
        "if it still refuses, someone else pushed to this branch: report it as a blocker",
    )


def _replaced_refs(branch: str) -> str:
    return f"refs/argus/replaced/{branch}/"


class GitBridgeRelay(SpoolRelay):
    """Serves narrowly scoped host-side git write operations for one writable attempt."""

    name = "git_bridge"
    bridge = GIT_BRIDGE

    def __init__(
        self,
        group_dir: Path | str,
        task_id: str,
        attempt: int,
        active: Callable[[], bool],
        *,
        writable: bool,
        repository_url: str | None,
        git_identity: GitIdentity | None,
        local_git: GitRunner = default_git,
        remote_git: GitRunner | None = None,
        proxy_url: str | None = None,
        ca_path: str | None = None,
        pr_body_refs_only: bool = False,
        review_before_pr: bool = False,
        forge_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        on_pr_published: Callable[[int, str, str], Awaitable[None]] | None = None,
        now: Clock | None = None,
    ) -> None:
        self.group_dir = str(group_dir)
        self._writable = bool(writable)
        self.repository_url = repository_url
        self.git_identity = git_identity
        self._local_git = local_git
        self._remote_git = remote_git or local_git
        self._proxy_url = proxy_url
        self._ca_path = ca_path
        self._pr_body_refs_only = pr_body_refs_only
        self._review_before_pr = review_before_pr
        self._forge_client_factory = forge_client_factory
        self._on_pr_published = on_pr_published
        self._last_rebase: str | None = None  # the head it produced, for the receipt
        self._read_served = 0
        bridge_dir = git_bridge_path(group_dir)
        super().__init__(
            bridge_dir,
            task_id,
            attempt,
            active,
            self._handle,
            GIT_MAX_BYTES,
            now,
        )

    def _build(self, rec: dict[str, Any], base: SpoolRequest) -> Any:
        return _build(rec, base)

    def _admit_request(self, request: Any) -> Refusal | None:
        if isinstance(request, GitBridgeRequest) and request.op == "forge_read":
            if self._read_served >= FORGE_READ_MAX_REQUESTS:
                return Refusal(
                    "too_many",
                    f"at most {FORGE_READ_MAX_REQUESTS} forge_read requests per attempt",
                )
            self._read_served += 1
            return None
        return super()._admit_request(request)

    def _refund_request(self, request: Any) -> None:
        if isinstance(request, GitBridgeRequest) and request.op == "forge_read":
            self._read_served -= 1
            return
        super()._refund_request(request)

    def _offer(self) -> dict[str, Any]:
        branch = ""
        with contextlib.suppress(ValueError):
            branch = task_branch(self.task_id)
        return {
            "operations": list(GIT_OPERATIONS),
            "branch": branch,
        }

    def _receipt_fields(self, stored: GitBridgeStored) -> dict[str, Any]:
        return {k: v for k, v in stored.items() if k != "ok"}

    # -- workspace validation -------------------------------------------------------

    async def _verify_workspace(self) -> tuple[str, str, str] | Refusal:
        """Verify task workspace integrity, branch, remote, inert config, hooksPath,
        and absence of in-progress git operations. Returns `(real_ws, real_root, branch)`."""
        if not self._writable:
            return Refusal(
                "read_only_task",
                "git write operations are not permitted for read-only tasks",
            )
        if not self.repository_url or has_credentials(self.repository_url):
            return Refusal(
                "workspace_invalid",
                "task repository URL is missing or carries credentials",
            )
        try:
            ws = task_workspace_path(self.group_dir, self.task_id)
            branch = task_branch(self.task_id)
        except ValueError as err:
            return Refusal("workspace_invalid", str(err))

        root = os.path.dirname(ws)
        if not _is_real_dir(root):
            return Refusal(
                "workspace_invalid", "task workspaces root is not a directory"
            )
        real_root = _realpath(root)
        expected_root = os.path.join(_realpath(self.group_dir), TASK_WORKSPACES_DIR)
        if real_root != expected_root:
            return Refusal(
                "workspace_invalid", "task workspaces root resolves outside the group"
            )
        if not _is_real_dir(ws):
            return Refusal(
                "workspace_invalid", "task workspace is missing or not a directory"
            )
        real_ws = _realpath(ws)
        if os.path.dirname(real_ws) != real_root:
            return Refusal(
                "workspace_invalid", "task workspace resolves outside workspaces root"
            )
        dot_git = os.path.join(real_ws, ".git")
        if not _is_real_dir(dot_git):
            return Refusal(
                "workspace_invalid", "workspace .git is not a real directory"
            )
        try:
            git_dir = await self._local_git(
                ["rev-parse", "--absolute-git-dir"], real_ws, real_root
            )
        except Exception as err:
            return Refusal("workspace_invalid", f"workspace git check failed: {err}")
        if git_dir != dot_git:
            return Refusal("workspace_invalid", f"unexpected git dir: {git_dir}")

        try:
            origin_raw = await self._local_git(
                [
                    "config",
                    "--file",
                    os.path.join(dot_git, "config"),
                    "--get-all",
                    "remote.origin.url",
                ],
                real_ws,
                real_root,
            )
        except Exception:
            return Refusal("workspace_invalid", "workspace origin remote is unreadable")
        origins = [ln for ln in origin_raw.split("\n") if ln]
        if len(origins) != 1 or not same_repository_remote(
            origins[0], self.repository_url
        ):
            return Refusal(
                "workspace_invalid", "workspace origin does not match task repository"
            )

        non_inert = await find_non_inert_git_config(real_ws, real_root, self._local_git)
        if non_inert is not None:
            return Refusal("protected_git_config", non_inert)

        try:
            hooks_path = await self._local_git(
                [
                    "config",
                    "--file",
                    os.path.join(dot_git, "config"),
                    "--get",
                    "core.hooksPath",
                ],
                real_ws,
                real_root,
            )
        except Exception:
            hooks_path = ""
        if hooks_path.strip() != WORKER_GIT_HOOKS_PATH:
            return Refusal(
                "protected_git_config",
                "workspace core.hooksPath must equal the worker hook directory",
            )

        for marker, operation in _GIT_OPERATIONS:
            if _lexists(os.path.join(dot_git, marker)):
                return Refusal(
                    "git_operation_in_progress",
                    f"a {operation} is already in progress in this workspace",
                )

        try:
            head = await self._local_git(
                ["symbolic-ref", "-q", "HEAD"], real_ws, real_root
            )
        except Exception:
            head = ""
        if head != f"refs/heads/{branch}":
            return Refusal(
                "branch_mismatch",
                f"HEAD is {head or 'detached'}, expected refs/heads/{branch}",
            )

        return real_ws, real_root, branch

    # -- dispatcher -----------------------------------------------------------------

    async def _handle(self, req: dict[str, Any]) -> GitBridgeStored:
        if not self._writable:
            return {
                "ok": False,
                "code": "read_only_task",
                "message": "git write operations are not permitted for read-only tasks",
                "retryable": False,
            }
        op = req["op"]
        data = bytes(req["data"])
        if op == "commit":
            return await self._do_commit(req, data)
        if op == "sync":
            return await self._do_sync(data)
        if op == "publish":
            return await self._do_publish(data)
        if op == "forge_read":
            return await self._do_forge_read(req, data)
        return {
            "ok": False,
            "code": "invalid_request",
            "message": f"unsupported git bridge op: {op}",
            "retryable": False,
        }

    # -- forge_read (strictly read-only allowlisted GET over host Credential Proxy) -

    async def _do_forge_read(self, req: dict[str, Any], data: bytes) -> GitBridgeStored:
        if not self.repository_url or has_credentials(self.repository_url):
            return {
                "ok": False,
                "code": "workspace_invalid",
                "message": "task repository URL is missing or carries credentials",
                "retryable": False,
            }
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "forge_read payload must be a JSON object",
                "retryable": False,
            }
        validated = validate_forge_read_payload(payload, self.repository_url)
        if isinstance(validated, Refusal):
            return {
                "ok": False,
                "code": validated.code,
                "message": validated.message,
                "retryable": validated.retryable,
            }
        path, query, timeout_ms, is_logs = validated
        outcome = await self._forge().read_allowlisted(
            path, query, timeout_ms=timeout_ms, is_logs=is_logs
        )
        if isinstance(outcome, Refusal):
            return {
                "ok": False,
                "code": outcome.code,
                "message": outcome.message,
                "retryable": outcome.retryable,
            }
        status, headers, body = outcome
        if body:
            try:
                resp_file, resp_bytes, resp_sha = await asyncio.to_thread(
                    _write_response_file, self.dir, str(req["nonce"]), body
                )
            except OSError:
                return {
                    "ok": False,
                    "code": "unsafe_spool",
                    "message": "response directory is unavailable or unsafe",
                    "retryable": False,
                }
        else:
            resp_file, resp_bytes, resp_sha = (
                None,
                0,
                hashlib.sha256(b"").hexdigest(),
            )
        return {
            "ok": True,
            "op": "forge_read",
            "status": status,
            "headers": headers,
            "response_file": resp_file,
            "response_bytes": resp_bytes,
            "response_sha256": resp_sha,
        }

    # -- commit ---------------------------------------------------------------------

    async def _do_commit(self, req: dict[str, Any], data: bytes) -> GitBridgeStored:
        if len(data) > COMMIT_MESSAGE_MAX_BYTES:
            return {
                "ok": False,
                "code": "too_large",
                "message": f"commit message exceeds {COMMIT_MESSAGE_MAX_BYTES} bytes",
                "retryable": False,
            }
        try:
            message = data.decode("utf-8")
        except UnicodeDecodeError:
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "commit message must be UTF-8 text",
                "retryable": False,
            }
        if refusal := check_commit_message(message):
            return {
                "ok": False,
                "code": refusal.code,
                "message": refusal.message,
                "retryable": False,
            }
        if self.git_identity is None or not (
            self.git_identity.name and self.git_identity.email
        ):
            return {
                "ok": False,
                "code": "git_identity_missing",
                "message": (
                    "no git author identity is configured; set the git.identity setting "
                    "(global or project), then restart the worker"
                ),
                "retryable": False,
            }
        verified = await self._verify_workspace()
        if isinstance(verified, Refusal):
            return {
                "ok": False,
                "code": verified.code,
                "message": verified.message,
                "retryable": False,
            }
        real_ws, real_root, branch = verified

        stage_all = bool(req.get("stage_all"))
        paths: list[str] = list(req.get("paths") or ())
        if not stage_all:
            for p in paths:
                if refusal := validate_stage_path_in_workspace(p, real_ws):
                    return {
                        "ok": False,
                        "code": refusal.code,
                        "message": refusal.message,
                        "retryable": False,
                    }

        id_env = _identity_env(self.git_identity)
        commit_git = (
            git_with_env(id_env) if self._local_git is default_git else self._local_git
        )

        try:
            if stage_all:
                await commit_git(["add", "-A", "--"], real_ws, real_root)
            else:
                await commit_git(["add", "--", *paths], real_ws, real_root)
            staged_raw = await commit_git(
                ["diff", "--cached", "--name-only", "-z"], real_ws, real_root
            )
            staged = [p for p in staged_raw.split("\0") if p]
            if not staged:
                return {
                    "ok": False,
                    "code": "nothing_to_commit",
                    "message": "no staged changes to commit",
                    "retryable": False,
                }
            fd, msg_path = tempfile.mkstemp(prefix="argus-commit-msg-")
            try:
                os.chmod(msg_path, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(message)
                await commit_git(
                    ["commit", "--no-gpg-sign", "--cleanup=strip", "-F", msg_path],
                    real_ws,
                    real_root,
                )
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(msg_path)

            sha = await commit_git(["rev-parse", "HEAD"], real_ws, real_root)
            meta = await commit_git(
                ["log", "-1", "--format=%s%n%an%n%ae%n%cn%n%ce", "HEAD"],
                real_ws,
                real_root,
            )
        except GitError as err:
            return {
                "ok": False,
                "code": "git_failed",
                "message": str(err)[:300],
                "retryable": False,
            }

        lines = meta.split("\n")
        subject = lines[0] if len(lines) > 0 else ""
        author_name = lines[1] if len(lines) > 1 else self.git_identity.name
        author_email = lines[2] if len(lines) > 2 else self.git_identity.email
        committer_name = lines[3] if len(lines) > 3 else self.git_identity.name
        committer_email = lines[4] if len(lines) > 4 else self.git_identity.email
        return {
            "ok": True,
            "op": "commit",
            "sha": sha,
            "branch": branch,
            "subject": subject,
            "author_name": author_name,
            "author_email": author_email,
            "committer_name": committer_name,
            "committer_email": committer_email,
            "files": staged[:200],
            "bytes": req["bytes"],
            "sha256": req["sha256"],
        }

    # -- sync (deliver phase 1: fetch base + clean rebase if behind) ----------------

    def _forge(self) -> _ForgeProxyClient:
        assert self.repository_url is not None
        return _ForgeProxyClient(
            self.repository_url,
            self._proxy_url,
            self._ca_path,
            client_factory=self._forge_client_factory,
        )

    async def _do_sync(self, data: bytes) -> GitBridgeStored:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "sync payload must be a JSON object",
                "retryable": False,
            }
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "sync payload must be a JSON object",
                "retryable": False,
            }
        verified = await self._verify_workspace()
        if isinstance(verified, Refusal):
            return {
                "ok": False,
                "code": verified.code,
                "message": verified.message,
                "retryable": False,
            }
        real_ws, real_root, branch = verified

        try:
            await self._local_git(
                ["rev-parse", "--verify", "-q", "HEAD"], real_ws, real_root
            )
        except GitError:
            return {
                "ok": False,
                "code": "unborn_branch",
                "message": f"branch {branch} has no commits yet",
                "retryable": False,
            }
        try:
            dirty = await self._local_git(
                ["status", "--porcelain", "--untracked-files=no"], real_ws, real_root
            )
        except GitError as err:
            return {
                "ok": False,
                "code": "git_failed",
                "message": str(err)[:300],
                "retryable": False,
            }
        if dirty:
            return {
                "ok": False,
                "code": "dirty_worktree",
                "message": "the worktree has uncommitted tracked changes; commit them first",
                "retryable": False,
            }

        req_base = payload.get("base")
        if req_base is not None:
            if not isinstance(req_base, str) or not validate_branch_name(req_base):
                return {
                    "ok": False,
                    "code": "invalid_request",
                    "message": "base must be a valid branch name",
                    "retryable": False,
                }
            base = req_base
        else:
            try:
                base = await self._forge().default_branch()
            except Exception as err:
                return {
                    "ok": False,
                    "code": "forge_failed",
                    "message": str(err)[:300],
                    "retryable": True,
                }
        if base == branch:
            return {
                "ok": False,
                "code": "invalid_request",
                "message": f"deliver refuses to push the base branch {base}",
                "retryable": False,
            }

        try:
            await self._remote_git(
                ["fetch", "--quiet", "origin", base], real_ws, real_root
            )
        except GitError as err:
            return {
                "ok": False,
                "code": "git_failed",
                "message": str(err)[:300],
                "retryable": True,
            }

        rebased = False
        ancestor = True
        try:
            await self._local_git(
                ["merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD"],
                real_ws,
                real_root,
            )
        except GitError as err:
            if err.code != 1:
                return {
                    "ok": False,
                    "code": "git_failed",
                    "message": str(err)[:300],
                    "retryable": False,
                }
            ancestor = False

        if not ancestor:
            if self.git_identity is None or not (
                self.git_identity.name and self.git_identity.email
            ):
                return {
                    "ok": False,
                    "code": "git_identity_missing",
                    "message": "no git author identity is configured for rebase",
                    "retryable": False,
                }
            try:
                old = await self._local_git(["rev-parse", "HEAD"], real_ws, real_root)
            except GitError as err:
                return _refused(Refusal("git_failed", str(err)[:300]))
            rebase_git = (
                git_with_env(_identity_env(self.git_identity))
                if self._local_git is default_git
                else self._local_git
            )
            try:
                await rebase_git(
                    ["rebase", "--quiet", "FETCH_HEAD"], real_ws, real_root
                )
            except GitError as err:
                dot_git = os.path.join(real_ws, ".git")
                in_rebase = _lexists(os.path.join(dot_git, "rebase-merge")) or _lexists(
                    os.path.join(dot_git, "rebase-apply")
                )
                if not in_rebase:
                    return {
                        "ok": False,
                        "code": "git_failed",
                        "message": str(err)[:300],
                        "retryable": False,
                    }
                conflicts: list[str] = []
                with contextlib.suppress(GitError):
                    diff_u = await self._local_git(
                        ["diff", "--name-only", "--diff-filter=U"], real_ws, real_root
                    )
                    conflicts = [c for c in diff_u.split("\n") if c]
                with contextlib.suppress(GitError):
                    await self._local_git(["rebase", "--abort"], real_ws, real_root)
                return {
                    "ok": False,
                    "code": "rebase_conflict",
                    "message": (
                        f"rebase onto origin/{base} conflicted in: "
                        + ", ".join(conflicts[:20])
                    )
                    if conflicts
                    else f"rebase onto origin/{base} conflicted",
                    "retryable": False,
                }
            rebased = True
            try:
                await self._local_git(
                    ["update-ref", f"{_replaced_refs(branch)}{old}", old],
                    real_ws,
                    real_root,
                )
            except GitError as err:
                return _refused(Refusal("git_failed", str(err)[:300]))

        try:
            head_sha = await self._local_git(["rev-parse", "HEAD"], real_ws, real_root)
        except GitError as err:
            return {
                "ok": False,
                "code": "git_failed",
                "message": str(err)[:300],
                "retryable": False,
            }
        self._last_rebase = head_sha if rebased else None
        # The pre-push checks run on this pair in the sandbox, which has no network.
        remote_sha = await self._observe_remote(real_ws, real_root, branch, head_sha)
        if isinstance(remote_sha, Refusal):
            return _refused(remote_sha)
        return {
            "ok": True,
            "op": "sync",
            "branch": branch,
            "base": base,
            "head_sha": head_sha,
            "remote_sha": remote_sha,
            "rebased": rebased,
        }

    async def _is_ancestor(
        self, real_ws: str, real_root: str, sha: str, head: str
    ) -> bool:
        """False also for an object this workspace does not have."""
        try:
            await self._local_git(
                ["merge-base", "--is-ancestor", sha, head], real_ws, real_root
            )
        except GitError:
            return False
        return True

    async def _replaced_heads(
        self, real_ws: str, real_root: str, branch: str
    ) -> list[str]:
        """The heads a delivery rebase replaced and has not published (`argus-task.mjs`
        writes the same refs). They outlive this relay, so a rebase whose checks failed
        stays publishable in the next attempt."""
        out = await self._local_git(
            ["for-each-ref", "--format=%(objectname)", _replaced_refs(branch)],
            real_ws,
            real_root,
        )
        return [sha for sha in out.split("\n") if sha]

    async def _remote_head(
        self, real_ws: str, real_root: str, branch: str
    ) -> str | Refusal | None:
        """The task branch's head on the remote now; None when it has no such branch."""
        ref = f"refs/heads/{branch}"
        try:
            out = await self._remote_git(
                ["ls-remote", "origin", ref], real_ws, real_root
            )
        except GitError as err:
            return Refusal("git_failed", str(err)[:300], True)
        for line in out.split("\n"):
            sha, _, name = line.partition("\t")
            if name == ref:
                if not _SHA40.fullmatch(sha):
                    return Refusal("git_failed", f"unexpected remote head for {branch}")
                return sha
        return None

    async def _observe_remote(
        self, real_ws: str, real_root: str, branch: str, head: str
    ) -> str | Refusal | None:
        """The remote head this push would replace, or a refusal when replacing it would
        drop commits: it must be in HEAD, or in what the branch was before a delivery
        rebase."""
        remote = await self._remote_head(real_ws, real_root, branch)
        if remote is None or isinstance(remote, Refusal):
            return remote
        try:
            known = [head, *await self._replaced_heads(real_ws, real_root, branch)]
        except GitError as err:
            return Refusal("git_failed", str(err)[:300])
        for old in known:
            if await self._is_ancestor(real_ws, real_root, remote, old):
                return remote
        return _remote_moved(
            branch, f"is at {remote[:12]}, a commit this branch does not contain"
        )

    # -- publish (deliver phase 3: attribution check + push + PR create/update) -----

    async def _check_outgoing_trailers(
        self, real_ws: str, real_root: str, base: str, branch: str
    ) -> Refusal | None:
        """Check every outgoing commit (reachable from HEAD, not on origin/<base> or
        origin/<branch>) for prohibited attribution trailers."""
        exclusions: list[str] = []
        for ref in (f"refs/remotes/origin/{base}", f"refs/remotes/origin/{branch}"):
            with contextlib.suppress(GitError):
                sha = await self._local_git(
                    ["rev-parse", "--verify", "-q", ref], real_ws, real_root
                )
                if sha:
                    exclusions.append(f"^{sha}")
        try:
            rev_out = await self._local_git(
                ["rev-list", "--reverse", "HEAD", *exclusions], real_ws, real_root
            )
        except GitError as err:
            return Refusal("git_failed", f"cannot validate outgoing commits: {err}")
        for sha in [s for s in rev_out.split("\n") if s]:
            try:
                body = await self._local_git(
                    ["show", "-s", "--format=%B", sha], real_ws, real_root
                )
            except GitError as err:
                return Refusal("git_failed", f"cannot inspect commit {sha}: {err}")
            if PROHIBITED_TRAILER_RE.search(body):
                return Refusal(
                    "push_outgoing_trailer",
                    f"outgoing commit {sha[:12]} contains a prohibited co-author "
                    "attribution trailer",
                )
        return None

    async def _do_publish(self, data: bytes) -> GitBridgeStored:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "publish payload must be a JSON object",
                "retryable": False,
            }
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "publish payload must be a JSON object",
                "retryable": False,
            }
        expected_head = payload.get("expected_head")
        if not isinstance(expected_head, str) or not _SHA40.fullmatch(expected_head):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "expected_head must be a 40-character lowercase hex SHA",
                "retryable": False,
            }
        base = payload.get("base")
        if not isinstance(base, str) or not validate_branch_name(base):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "base must be a valid branch name",
                "retryable": False,
            }
        expected_remote = payload.get("expected_remote")
        if expected_remote is not None and (
            not isinstance(expected_remote, str)
            or not _SHA40.fullmatch(expected_remote)
        ):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "expected_remote must be null or a 40-character lowercase hex SHA",
                "retryable": False,
            }
        title = payload.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > 500):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "title must be a string of at most 500 characters",
                "retryable": False,
            }
        body = payload.get("body")
        if body is not None and (
            not isinstance(body, str) or len(body) > GIT_MAX_BYTES
        ):
            return {
                "ok": False,
                "code": "invalid_request",
                "message": "body must be a string within the size limit",
                "retryable": False,
            }
        undo_note = payload.get("undo_note")
        if undo_note is not None:
            if (
                not isinstance(undo_note, str)
                or not undo_note.strip()
                or len(undo_note.strip()) > 200
                or "\n" in undo_note
                or "\r" in undo_note
            ):
                return {
                    "ok": False,
                    "code": "invalid_request",
                    "message": "undo_note must be one non-empty line of at most 200 chars",
                    "retryable": False,
                }
            undo_note = undo_note.strip()

        if self._pr_body_refs_only and body:
            closing = closing_reference(body)
            if closing is not None:
                kw, ref = closing
                return {
                    "ok": False,
                    "code": "pr_body_closing_keyword",
                    "message": (
                        f"PR body uses the closing keyword '{kw} {ref}'; this project "
                        f"requires Refs-only PR bodies. Replace it with 'Refs {ref}'."
                    ),
                    "retryable": False,
                }

        verified = await self._verify_workspace()
        if isinstance(verified, Refusal):
            return {
                "ok": False,
                "code": verified.code,
                "message": verified.message,
                "retryable": False,
            }
        real_ws, real_root, branch = verified
        if base == branch:
            return {
                "ok": False,
                "code": "invalid_request",
                "message": f"deliver refuses to push the base branch {base}",
                "retryable": False,
            }

        try:
            head = await self._local_git(["rev-parse", "HEAD"], real_ws, real_root)
            status = await self._local_git(
                ["status", "--porcelain"], real_ws, real_root
            )
        except GitError as err:
            return {
                "ok": False,
                "code": "git_failed",
                "message": str(err)[:300],
                "retryable": False,
            }
        if head != expected_head:
            return {
                "ok": False,
                "code": "head_mismatch",
                "message": f"HEAD ({head[:12]}) changed since pre-push checks ({expected_head[:12]})",
                "retryable": False,
            }
        if status:
            return {
                "ok": False,
                "code": "dirty_worktree",
                "message": "worktree is not clean; nothing was pushed",
                "retryable": False,
            }

        if refusal := await self._check_outgoing_trailers(
            real_ws, real_root, base, branch
        ):
            return {
                "ok": False,
                "code": refusal.code,
                "message": refusal.message,
                "retryable": False,
            }

        rebased = self._last_rebase == head
        remote = await self._observe_remote(real_ws, real_root, branch, head)
        if isinstance(remote, Refusal):
            return _refused(remote)
        # A helper older than this field sends none: the push is still leased below.
        if "expected_remote" in payload and remote != expected_remote:
            return _refused(_remote_moved(branch, "moved while the checks ran"))
        forge = self._forge()
        before: dict[str, Any] | None = None
        if undo_note is not None:
            try:
                before = await forge.find_open_pr(branch, base)
            except Exception as err:
                return {
                    "ok": False,
                    "code": "forge_failed",
                    "message": str(err)[:300],
                    "retryable": True,
                }

        rewritten = remote is not None and not await self._is_ancestor(
            real_ws, real_root, remote, head
        )
        # The verified commit by its SHA, and only over the remote head the checks saw.
        ref = f"refs/heads/{branch}"
        try:
            await self._remote_git(
                [
                    "push",
                    "--quiet",
                    f"--force-with-lease={ref}:{remote or ''}",
                    "origin",
                    f"{head}:{ref}",
                ],
                real_ws,
                real_root,
            )
        except GitError as err:
            now = await self._remote_head(real_ws, real_root, branch)
            # The push can land and still report an error, such as a timeout.
            if now != head:
                if not isinstance(now, Refusal) and now != remote:
                    return _refused(_remote_moved(branch, "moved while the checks ran"))
                return _refused(Refusal("git_failed", str(err)[:300], True))
        with contextlib.suppress(GitError):
            for old in await self._replaced_heads(real_ws, real_root, branch):
                await self._local_git(
                    ["update-ref", "-d", f"{_replaced_refs(branch)}{old}"],
                    real_ws,
                    real_root,
                )
        published = await self._remote_head(real_ws, real_root, branch)
        if isinstance(published, Refusal):
            return _refused(published)
        if published != head:
            return _refused(
                Refusal(
                    "publish_mismatch",
                    f"origin/{branch} is at {(published or 'no commit')[:12]} after the push, not "
                    f"at the verified commit {head[:12]}; no pull request was created or "
                    "updated. Run `argus-task deliver` again",
                )
            )

        try:
            existing = (
                before if before is not None else await forge.find_open_pr(branch, base)
            )
        except Exception as err:
            return {
                "ok": False,
                "code": "forge_failed",
                "message": str(err)[:300],
                "retryable": True,
            }

        if existing is None and self._review_before_pr:
            return {
                "ok": True,
                "op": "publish",
                "pushed": True,
                "pr": None,
                "awaiting_review": True,
                "head_sha": head,
                "branch": branch,
                "base": base,
                "rebased": rebased,
            }

        try:
            if existing is not None:
                pr = existing
                if title is not None or body is not None:
                    pr = await forge.update_pr(
                        int(existing["number"]), title=title, body=body
                    )
            else:
                pr_title = (
                    title
                    if title is not None
                    else await self._local_git(
                        ["log", "-1", "--format=%s", "HEAD"], real_ws, real_root
                    )
                )
                pr = await forge.create_pr(pr_title, branch, base, body or "")
        except Exception as err:
            return {
                "ok": False,
                "code": "forge_failed",
                "message": str(err)[:300],
                "retryable": True,
            }

        undo_status: str | None = None
        old_head = ((before or {}).get("head") or {}).get("sha") if before else None
        if (
            undo_note is not None
            and before is not None
            and old_head
            and old_head != head
        ):
            try:
                await forge.create_comment(
                    int(before["number"]),
                    _undo_note_body(undo_note, branch, str(old_head), head, rewritten),
                )
                undo_status = "posted"
            except Exception:
                undo_status = "failed"

        pr_url = pr.get("html_url") or pr.get("url")
        pr_number = pr.get("number")
        if (
            self._on_pr_published is not None
            and isinstance(pr_number, int)
            and isinstance(pr_url, str)
            and pr_url
        ):
            with contextlib.suppress(Exception):
                await self._on_pr_published(pr_number, pr_url, head)

        result: dict[str, Any] = {
            "ok": True,
            "op": "publish",
            "url": pr_url,
            "number": pr_number,
            "head_sha": head,
            "branch": branch,
            "base": base,
            "created": existing is None,
            "rebased": rebased,
        }
        if undo_status is not None:
            result["undo_note"] = undo_status
        return result


__all__ = [
    "COMMIT_MESSAGE_MAX_BYTES",
    "FORGE_READ_MAX_REQUESTS",
    "GIT_BRIDGE",
    "GIT_BRIDGE_DIR_NAME",
    "GIT_BRIDGE_ENV",
    "GIT_CAPABILITY",
    "GIT_MAX_BYTES",
    "GIT_OPERATIONS",
    "GIT_PROTOCOL",
    "GIT_RECEIPTS_FILE",
    "GIT_REQUESTS_FILE",
    "GIT_RESPONSES_DIR",
    "GIT_SPOOL_DIR",
    "GIT_STATUS_FILE",
    "PROHIBITED_TRAILER_RE",
    "GitBridgeRelay",
    "GitBridgeRequest",
    "GitBridgeStored",
    "check_commit_message",
    "closing_reference",
    "git_bridge_path",
    "parse_git_bridge_request",
    "reset_git_bridge",
    "validate_branch_name",
    "validate_forge_read_payload",
    "validate_stage_path_in_workspace",
]
