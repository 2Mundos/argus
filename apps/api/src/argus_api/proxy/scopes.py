"""Per-provider host and path scopes (credential-proxy spec 3.3).

Data and pure functions only: no I/O and no credential material. `decide` answers,
for one request, whether a lease's credential may be injected (`Allow`), must be
refused (`Deny`, with the wire error) or is not a credential target at all
(`PassThrough`: the proxy forwards or tunnels the request without injecting
anything).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import unquote, urlsplit

from argus_core.custom_accounts import PROVIDER as CUSTOM_PROVIDER
from argus_core.custom_accounts import check_base_url

from argus_api.proxy.merge_guard import MERGE_QUEUE_ONLY, api_allowed

# Cursor and Google material within this margin of expiry is refused (specs
# cursor-accounts and google-accounts).
EXPIRY_MARGIN = timedelta(minutes=5)

ANTHROPIC_HOST = "api.anthropic.com"
OPENAI_API_HOST = "api.openai.com"
CHATGPT_HOST = "chatgpt.com"
CURSOR_HOST = "api2.cursor.sh"
GEMINI_HOST = "generativelanguage.googleapis.com"
GOOGLE_USERINFO_HOST = "www.googleapis.com"
CLOUDCODE_HOSTS = ("daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com")
MUSE_HOST = "api.meta.ai"
GITHUB_GIT_HOST = "github.com"
GITHUB_API_HOST = "api.github.com"
GITEA_API_PREFIX = "/api/v1"

PATH_REJECTED = "path_rejected"
PATH_SCOPE_DENIED = "path_scope_denied"
REPO_SCOPE_DENIED = "repo_scope_denied"

_SMART_HTTP = frozenset({"info/refs", "git-upload-pack", "git-receive-pack"})


@dataclass(frozen=True)
class Allow:
    """Inject the lease's credential. `path` is the normalized path to forward. With
    `guarded` branches, the request must also pass `merge_guard.guard`."""

    host: str
    path: str
    guarded: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Deny:
    """Refuse without injecting anything."""

    status: int
    code: str


@dataclass(frozen=True)
class PassThrough:
    """Not a credential target for this lease."""


Decision = Allow | Deny | PassThrough


@dataclass(frozen=True)
class ForgeTarget:
    """The one repository a `repository` lease reaches. Argus compares forge
    identities lowercased everywhere today (`tasks.delivery.parse_repository`,
    the forge check), for GitHub and Gitea alike, so `fold_case` defaults on."""

    provider: str  # "github" | "gitea"
    host: str
    owner: str
    repo: str
    fold_case: bool = True
    # Base branches only the merge queue may move (merge queue spec 3.8).
    guarded: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ScopeSpec:
    """What a lease is, as far as scoping goes (never a secret).

    `auth_mode` tells credentials of one provider apart where the hosts differ:
    `google` is `api_key` or `oauth`; `openai` is `apikey` or `chatgpt`.
    `base_url` is the `custom` account's own endpoint."""

    role: str
    provider: str
    auth_mode: str | None = None
    base_url: str | None = None
    forge: ForgeTarget | None = None


class PathRejected(ValueError):
    """The path is not one the proxy will look at (`400 path_rejected`)."""


def normalize_path(raw: str) -> str:
    """Percent-decode once, then refuse a path that still has a `%`, a `..`, a
    `//`, a backslash, a non-ASCII character, a space or control character, or a
    `?` or `#` (only a decoded `%3F` or `%23` can bring one into a path). Applied
    before every match, never to the raw path; the caller forwards the normalized
    path."""
    path = unquote(raw, errors="strict") if raw.isascii() else None
    if (
        path is None
        or not path.isascii()
        or not path.startswith("/")
        or "%" in path
        or ".." in path
        or "//" in path
        or "\\" in path
        or "?" in path
        or "#" in path
        or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in path)
    ):
        raise PathRejected(raw)
    return path


def _strip_git(segment: str) -> str:
    return segment.removesuffix(".git")


def _canonical(authority: str, default_port: int = 443) -> str | None:
    """Lowercase `host[:port]` with the scheme's default port dropped; None when
    the authority does not parse."""
    parts = urlsplit(f"//{authority}")
    try:
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    host = parts.hostname.rstrip(".").lower()
    if ":" in host:
        host = f"[{host}]"
    return host if port in (None, default_port) else f"{host}:{port}"


def origin_of(base_url: str) -> tuple[str, str]:
    """`(scheme, authority)` of a custom account's `base_url`, re-validated with
    the same rule the account was created under. Private and LAN hosts are fine:
    the guard is that a lease reaches only this origin."""
    scheme, authority, _ = origin_and_prefix_of(base_url)
    return scheme, authority


def origin_and_prefix_of(base_url: str) -> tuple[str, str, str]:
    """`(scheme, authority, base_path_prefix)` of a custom account's `base_url`.
    `base_path_prefix` is `""` when the URL has no path (or `/`), otherwise a
    normalized leading-slash path without trailing slash (e.g. `/v1beta/openai`)."""
    parts = urlsplit(check_base_url(base_url))
    default = 443 if parts.scheme == "https" else 80
    authority = _canonical(parts.netloc, default)
    if authority is None:
        raise ValueError("base_url has no usable host")
    raw_prefix = parts.path.rstrip("/")
    prefix = normalize_path(raw_prefix) if raw_prefix else ""
    return parts.scheme, authority, prefix


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _starts(path: str, prefix: str) -> bool:
    return path.startswith(prefix)


def _host_scopes(spec: ScopeSpec) -> dict[str, tuple[str, ...]]:
    """Host -> allowed path rules for non-forge providers. A rule ending in `*`
    is a prefix match; one ending in `/` allows that directory and itself; any
    other is exact."""
    match spec.provider:
        case "anthropic":
            return {ANTHROPIC_HOST: ("/v1/",)}
        case "openai":
            scopes = {OPENAI_API_HOST: ("/v1/",)}
            if spec.auth_mode == "chatgpt":
                scopes[CHATGPT_HOST] = ("/backend-api/",)
            return scopes
        case "cursor":
            return {CURSOR_HOST: ("/agent.v1.*", "/aiserver.v1.*")}
        case "google":
            if spec.auth_mode == "api_key":
                return {GEMINI_HOST: ("/v1beta/models*",)}
            return {
                GOOGLE_USERINFO_HOST: ("/oauth2/v2/userinfo",),
                **dict.fromkeys(CLOUDCODE_HOSTS, ("/v1internal*",)),
            }
        case "muse":
            return {MUSE_HOST: ("/",)}
    return {}


def _path_allowed(path: str, rules: tuple[str, ...]) -> bool:
    for rule in rules:
        if rule.endswith("*"):
            if _starts(path, rule[:-1]):
                return True
        elif rule == "/":
            return True
        elif rule.endswith("/"):
            if _under(path, rule[:-1]):
                return True
        elif path == rule:
            return True
    return False


def _forge(target: ForgeTarget, host: str, method: str, path: str) -> Decision:
    git_host = host == target.host
    api_prefix = ""
    if target.provider == "github":
        api_host = host == GITHUB_API_HOST and target.host == GITHUB_GIT_HOST
        git_host = git_host and not api_host
    else:
        api_host = git_host
        api_prefix = GITEA_API_PREFIX
    if not (git_host or api_host):
        return PassThrough()  # LFS and every other host: never a credential target
    owner, repo = target.owner, target.repo
    if target.fold_case:
        owner, repo = owner.lower(), repo.lower()

    def same(seg_owner: str, seg_repo: str) -> bool:
        seg_repo = _strip_git(seg_repo)
        if target.fold_case:
            seg_owner, seg_repo = seg_owner.lower(), seg_repo.lower()
        return seg_owner == owner and seg_repo == repo

    segments = path.split("/")[1:]
    if (
        git_host
        and len(segments) >= 3
        and same(segments[0], segments[1])
        and "/".join(segments[2:]) in _SMART_HTTP
    ):
        return Allow(host, path, target.guarded)
    if api_host:
        base = api_prefix.split("/")[1:] if api_prefix else []
        n = len(base)
        if (
            segments[:n] == base
            and len(segments) >= n + 3
            and segments[n] == "repos"
            and same(segments[n + 1], segments[n + 2])
        ):
            suffix = "".join(f"/{s}" for s in segments[n + 3 :])
            if target.guarded and not api_allowed(method, suffix):
                return Deny(403, MERGE_QUEUE_ONLY)
            return Allow(host, path, target.guarded)
    return Deny(403, REPO_SCOPE_DENIED)


def decide(spec: ScopeSpec, host: str, method: str, raw_path: str) -> Decision:
    """May a lease of `spec` have its credential injected on this request?

    `host` is the request authority; `raw_path` the request path without query.
    The method matters only on a repository whose merge queue lands."""
    if spec.provider == "local":
        return PassThrough()
    if spec.forge is not None:
        default_port = 80 if host.endswith(":80") else 443
        authority = _canonical(host, default_port)
        if authority is None:
            return PassThrough()
        forge_hosts_allowed = {spec.forge.host}
        if spec.forge.provider == "github" and spec.forge.host == GITHUB_GIT_HOST:
            forge_hosts_allowed.add(GITHUB_API_HOST)
        try:
            path = normalize_path(raw_path)
        except PathRejected:
            if authority in forge_hosts_allowed:
                return Deny(400, PATH_REJECTED)
            return PassThrough()
        return _forge(spec.forge, authority, method, path)
    if spec.provider == CUSTOM_PROVIDER:
        if not spec.base_url:
            return PassThrough()
        scheme, origin, prefix = origin_and_prefix_of(spec.base_url)
        if _canonical(host, 443 if scheme == "https" else 80) != origin:
            return PassThrough()
        try:
            path = normalize_path(raw_path)
        except PathRejected:
            return Deny(400, PATH_REJECTED)
        if prefix and not _under(path, prefix):
            return Deny(403, PATH_SCOPE_DENIED)
        return Allow(origin, path)
    scopes = _host_scopes(spec)
    authority = _canonical(host)
    if authority is None or authority not in scopes:
        return PassThrough()
    try:
        path = normalize_path(raw_path)
    except PathRejected:
        return Deny(400, PATH_REJECTED)
    if _path_allowed(path, scopes[authority]):
        return Allow(authority, path)
    return Deny(403, PATH_SCOPE_DENIED)


def hosts_for(spec: ScopeSpec) -> frozenset[str]:
    """The hosts a lease's credential can ever be injected on."""
    if spec.forge is not None:
        hosts = {spec.forge.host}
        if spec.forge.provider == "github" and spec.forge.host == GITHUB_GIT_HOST:
            hosts.add(GITHUB_API_HOST)
        return frozenset(hosts)
    if spec.provider == CUSTOM_PROVIDER and spec.base_url:
        return frozenset({origin_of(spec.base_url)[1]})
    return frozenset(_host_scopes(spec))


def margin_for(provider: str) -> timedelta:
    """Expiry margin: Cursor and Google 5 minutes; others refuse only when past."""
    return EXPIRY_MARGIN if provider in {"cursor", "google"} else timedelta(0)


_OAUTH_EXPIRY_REQUIRED = frozenset({("cursor", "oauth"), ("google", "oauth")})


def is_fresh(
    provider: str,
    expires_at: datetime | None,
    now: datetime,
    *,
    auth_mode: str | None = None,
) -> bool:
    """False when the material is expired or inside the provider's margin. OAuth
    credentials with a mandatory expiry margin (`cursor`/`google` `oauth`) fail
    closed when `expires_at` is absent; API keys without expiry remain fresh."""
    if expires_at is None:
        return (provider, auth_mode) not in _OAUTH_EXPIRY_REQUIRED
    return expires_at - margin_for(provider) > now
