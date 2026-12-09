"""Repository URL identity (port of `argus-accounts.ts` repository helpers)."""

import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class NormalizedRepositoryUrl:
    # github.com is GitHub; every other host is Gitea.
    provider: Literal["gitea", "github"]
    origin: str
    host: str
    owner: str
    repo: str
    api_host: str
    api_path: str
    git_path_pattern: str
    clone_url: str


def normalize_repository_url(raw: str) -> NormalizedRepositoryUrl:
    """Normalize repo and repo.git URLs to one API identity and one Git remote."""
    try:
        url = urlsplit(raw)
        host = url.netloc
        _ = url.port
    except ValueError as err:
        raise ValueError("repository URL is invalid") from err
    if not url.scheme or not host:
        raise ValueError("repository URL is invalid")
    if (
        url.scheme != "https"
        or "@" in host
        or url.query
        or url.fragment
        or "?" in raw
        or "#" in raw
        or url.path.endswith("/")
    ):
        raise ValueError("repository URL must be a plain HTTPS repository URL")
    parts = [p for p in url.path.split("/") if p]
    if len(parts) != 2 or not all(_SEGMENT.match(p) for p in parts):
        raise ValueError("repository URL must identify exactly owner/repository")
    owner, raw_repo = parts
    repo = raw_repo.removesuffix(".git")
    if not repo:
        raise ValueError("repository name must not be empty")
    github = host == "github.com"
    origin = f"https://{host}"
    git_path = f"/{owner}/{repo}.git"
    return NormalizedRepositoryUrl(
        provider="github" if github else "gitea",
        origin=origin,
        host=host,
        owner=owner,
        repo=repo,
        api_host="api.github.com" if github else host,
        api_path=(
            f"/repos/{owner}/{repo}" if github else f"/api/v1/repos/{owner}/{repo}"
        ),
        git_path_pattern=f"{git_path}/*",
        clone_url=f"{origin}{git_path}",
    )


def strict_repository_url(raw: str) -> NormalizedRepositoryUrl | None:
    """`raw` parsed only when written exactly as `origin/owner/repo` or its clone URL."""
    try:
        n = normalize_repository_url(raw)
    except ValueError:
        return None
    return n if raw in (n.clone_url, f"{n.origin}/{n.owner}/{n.repo}") else None


def same_repository_remote(actual: str, expected: str) -> bool:
    """Whether a remote names the expected repository: the same text, or, for
    github.com only, the same origin with owner and repository differing in letter
    case (and an optional `.git`). Nothing is lowercased or rewritten."""
    if actual == expected:
        return True
    a = strict_repository_url(actual)
    e = strict_repository_url(expected)
    return (
        a is not None
        and e is not None
        and e.provider == "github"
        and a.origin == e.origin
        and a.owner.lower() == e.owner.lower()
        and a.repo.lower() == e.repo.lower()
    )


def verified_canonical_repository_url(configured_url: str, reported: Any) -> str | None:
    """GitHub's own spelling of the configured repository, from its authenticated
    repository answer (`full_name`, `clone_url`), or None."""
    try:
        configured = normalize_repository_url(configured_url)
    except ValueError:
        return None
    if configured.provider != "github" or not isinstance(reported, dict):
        return None
    full_name = reported.get("full_name")
    clone_url = reported.get("clone_url")
    if not isinstance(full_name, str) or not isinstance(clone_url, str):
        return None
    n = strict_repository_url(clone_url)
    if n is None or clone_url != n.clone_url or full_name != f"{n.owner}/{n.repo}":
        return None
    return (
        n.clone_url
        if same_repository_remote(n.clone_url, configured.clone_url)
        else None
    )


def has_credentials(url: str) -> bool:
    """True when the URL carries userinfo (a credential must never reach .git/config)."""
    try:
        u = urlsplit(url)
        return bool(u.username or u.password)
    except ValueError:
        return False
