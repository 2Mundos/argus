"""Credential proxy phase 2a: tokens, scopes, config, resolver, listener."""

import asyncio
import base64
import contextlib
import json
import logging
import socket
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2 as httpx
import pytest
from api_support import insert_agent
from argus_api.config import Settings, parse_proxy_bind
from argus_api.db import Database, ts
from argus_api.errors import ConflictError
from argus_api.events import Event, EventBus, record
from argus_api.main import app
from argus_api.ops import LoopStats
from argus_api.proxy import resolver as resolver_mod
from argus_api.proxy.cursor_exchange import EXCHANGE_URL, CursorExchanger
from argus_api.proxy.resolver import (
    CREDENTIAL_EXPIRED,
    CREDENTIAL_UNAVAILABLE,
    LEASE_INACTIVE,
    LeaseResolver,
    ProxyAuthError,
    extract,
)
from argus_api.proxy.reverse import ReverseProxy
from argus_api.proxy.scopes import (
    Allow,
    Deny,
    ForgeTarget,
    PassThrough,
    PathRejected,
    ScopeSpec,
    decide,
    hosts_for,
    is_fresh,
    normalize_path,
    origin_of,
)
from argus_api.proxy.server import (
    MalformedRequest,
    Observation,
    ProxyServer,
    ProxyStats,
    Request,
    read_request,
    respond,
)
from argus_api.proxy.tokens import (
    KEY_FILE,
    TOKEN_PREFIX,
    TokenKeyError,
    TokenMinter,
)
from argus_api.secrets import MemorySecretStore
from fastapi.testclient import TestClient

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
AGENT = "agent-p"


# ---------------------------------------------------------------- tokens


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_token_round_trip_survives_restart(tmp_path: Path) -> None:
    ca = tmp_path / "proxy-ca"
    token = TokenMinter(ca).mint("lease-1")
    assert token.startswith(TOKEN_PREFIX)
    assert TokenMinter(ca).verify(token) == "lease-1"  # a new process, same key


def test_token_key_modes_and_reuse(tmp_path: Path) -> None:
    ca = tmp_path / "proxy-ca"
    TokenMinter(ca).ensure_key()
    assert mode(ca / KEY_FILE) == 0o600
    assert mode(ca) == 0o700
    first = (ca / KEY_FILE).read_bytes()
    assert len(first) == 32
    TokenMinter(ca).ensure_key()
    assert (ca / KEY_FILE).read_bytes() == first


def test_token_invalid_after_key_rotation(tmp_path: Path) -> None:
    ca = tmp_path / "proxy-ca"
    token = TokenMinter(ca).mint("lease-1")
    (ca / KEY_FILE).unlink()
    assert TokenMinter(ca).verify(token) is None


def test_distinct_leases_get_distinct_tokens(tmp_path: Path) -> None:
    minter = TokenMinter(tmp_path / "ca")
    assert minter.mint("a") != minter.mint("b")
    assert minter.verify(minter.mint("a")) == "a"


@pytest.mark.parametrize(
    "tamper",
    [
        lambda t: t[:-1] + ("A" if t[-1] != "A" else "B"),  # mac bit flip
        lambda t: t.replace("lease-1", "lease-2"),  # other lease, old mac
        lambda t: t.removeprefix(TOKEN_PREFIX),
        lambda t: t + "x",
        lambda t: t.rpartition(".")[0],  # no mac
        lambda t: t + ".extra",
        lambda t: "",
        lambda t: TOKEN_PREFIX + ".",
        lambda t: t.upper(),
    ],
)
def test_tampered_token_rejected(tmp_path: Path, tamper: Callable[[str], str]) -> None:
    minter = TokenMinter(tmp_path / "ca")
    token = minter.mint("lease-1")
    assert minter.verify(tamper(token)) is None


def test_token_compare_is_constant_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus_api.proxy import tokens

    calls: list[tuple[str, str]] = []
    real = tokens.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(tokens.hmac, "compare_digest", spy)
    minter = TokenMinter(tmp_path / "ca")
    assert minter.verify(minter.mint("lease-1")) == "lease-1"
    assert len(calls) == 1


def test_mint_refuses_odd_lease_ids(tmp_path: Path) -> None:
    minter = TokenMinter(tmp_path / "ca")
    for bad in ("", "a.b", "a/b", "x" * 65):
        with pytest.raises(ValueError, match="shape"):
            minter.mint(bad)


def test_short_key_file_is_an_error_that_hides_bytes(tmp_path: Path) -> None:
    ca = tmp_path / "ca"
    ca.mkdir()
    (ca / KEY_FILE).write_bytes(b"short-secret")
    with pytest.raises(TokenKeyError) as err:
        TokenMinter(ca).ensure_key()
    assert "short-secret" not in str(err.value)


# ---------------------------------------------------------------- config


@pytest.mark.parametrize(
    ("value", "parsed"),
    [
        ("127.0.0.1:8099", ("127.0.0.1", 8099)),
        ("172.17.0.1:9000", ("172.17.0.1", 9000)),
        ("[::1]:8099", ("::1", 8099)),
        ("localhost:1", ("localhost", 1)),
    ],
)
def test_parse_proxy_bind(value: str, parsed: tuple[str, int]) -> None:
    assert parse_proxy_bind(value) == parsed


@pytest.mark.parametrize(
    "value",
    [
        "0.0.0.0:8099",
        "[::]:8099",
        "::",
        ":8099",
        "[]:8099",
        "",
        "127.0.0.1",
        "127.0.0.1:0",
        "127.0.0.1:70000",
        "127.0.0.1:http",
        "[0:0:0:0:0:0:0:0]:80",
    ],
)
def test_parse_proxy_bind_rejects(value: str) -> None:
    with pytest.raises(ValueError):
        parse_proxy_bind(value)


def test_settings_default_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_BIND", raising=False)
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
    off = Settings.from_env()
    assert off.credential_proxy_bind is None
    assert off.credential_proxy_ca_path == tmp_path / "proxy-ca"
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", "127.0.0.1:8099")
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", str(tmp_path / "elsewhere"))
    on = Settings.from_env()
    assert on.credential_proxy_bind == "127.0.0.1:8099"
    assert on.credential_proxy_ca_path == tmp_path / "elsewhere"


@pytest.mark.parametrize("bad", ["0.0.0.0:8099", "[::]:8099", ":8099"])
def test_settings_reject_wildcard_bind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", bad)
    with pytest.raises(ValueError, match="ARGUS_CREDENTIAL_PROXY_BIND"):
        Settings.from_env()


# ---------------------------------------------------------------- scopes

ANTHROPIC = ScopeSpec("engine", "anthropic", "api_key")
OPENAI_KEY = ScopeSpec("engine", "openai", "apikey")
OPENAI_CHATGPT = ScopeSpec("engine", "openai", "chatgpt")
CURSOR = ScopeSpec("engine", "cursor", "oauth")
GOOGLE_KEY = ScopeSpec("engine", "google", "api_key")
GOOGLE_OAUTH = ScopeSpec("engine", "google", "oauth")
MUSE = ScopeSpec("engine", "muse", "api_key")
LOCAL = ScopeSpec("engine", "local")
CUSTOM = ScopeSpec(
    "engine", "custom", "api_key", base_url="https://llm.internal.example:8443/api"
)
CUSTOM_LAN = ScopeSpec("engine", "custom", "api_key", base_url="http://10.1.2.3:8000")
GITHUB = ScopeSpec(
    "repository", "github", forge=ForgeTarget("github", "github.com", "Acme", "Repo")
)
GITEA = ScopeSpec(
    "repository",
    "gitea",
    forge=ForgeTarget("gitea", "git.example.org", "Acme", "Repo"),
)

ALLOW = "allow"
PASS = "pass"
D403 = (403, "path_scope_denied")
D403R = (403, "repo_scope_denied")
D400 = (400, "path_rejected")

SCOPE_ROWS = [
    # anthropic: api.anthropic.com /v1/*
    (ANTHROPIC, "api.anthropic.com", "/v1/messages", ALLOW),
    (ANTHROPIC, "api.anthropic.com", "/v1/messages/count_tokens", ALLOW),
    (ANTHROPIC, "api.anthropic.com", "/v1", ALLOW),
    (ANTHROPIC, "API.Anthropic.com:443", "/v1/messages", ALLOW),
    (ANTHROPIC, "api.anthropic.com", "/", D403),
    (ANTHROPIC, "api.anthropic.com", "/v1evil", D403),
    (ANTHROPIC, "api.anthropic.com", "/api/oauth/profile", D403),
    (ANTHROPIC, "api.anthropic.com:8443", "/v1/messages", PASS),
    (ANTHROPIC, "example.com", "/v1/messages", PASS),
    (ANTHROPIC, "api.openai.com", "/v1/models", PASS),
    # openai: api.openai.com /v1/*, chatgpt.com /backend-api/* only in chatgpt mode
    (OPENAI_KEY, "api.openai.com", "/v1/responses", ALLOW),
    (OPENAI_KEY, "api.openai.com", "/dashboard", D403),
    (OPENAI_KEY, "chatgpt.com", "/backend-api/codex/responses", PASS),
    (OPENAI_CHATGPT, "chatgpt.com", "/backend-api/codex/responses", ALLOW),
    (OPENAI_CHATGPT, "chatgpt.com", "/backend-api", ALLOW),
    (OPENAI_CHATGPT, "chatgpt.com", "/c/abc", D403),
    (OPENAI_CHATGPT, "api.openai.com", "/v1/responses", ALLOW),
    # cursor: api2.cursor.sh /agent.v1.* and /aiserver.v1.*
    (CURSOR, "api2.cursor.sh", "/agent.v1.AgentService/Run", ALLOW),
    (CURSOR, "api2.cursor.sh", "/aiserver.v1.AiService/StreamChat", ALLOW),
    (CURSOR, "api2.cursor.sh", "/auth/exchange_user_api_key", D403),
    (CURSOR, "api2.cursor.sh", "/", D403),
    (CURSOR, "cursor.com", "/agent.v1.X", PASS),
    # google api_key: generativelanguage /v1beta/models*
    (GOOGLE_KEY, "generativelanguage.googleapis.com", "/v1beta/models", ALLOW),
    (
        GOOGLE_KEY,
        "generativelanguage.googleapis.com",
        "/v1beta/models/gemini-2.5-pro:streamGenerateContent",
        ALLOW,
    ),
    (GOOGLE_KEY, "generativelanguage.googleapis.com", "/v1beta/files", D403),
    (GOOGLE_KEY, "generativelanguage.googleapis.com", "/v1/models", D403),
    (GOOGLE_KEY, "cloudcode-pa.googleapis.com", "/v1internal:generateContent", PASS),
    # google oauth: userinfo (exact) and the two cloudcode hosts /v1internal*
    (GOOGLE_OAUTH, "www.googleapis.com", "/oauth2/v2/userinfo", ALLOW),
    (GOOGLE_OAUTH, "www.googleapis.com", "/oauth2/v2/userinfo/x", D403),
    (GOOGLE_OAUTH, "www.googleapis.com", "/drive/v3/files", D403),
    (GOOGLE_OAUTH, "cloudcode-pa.googleapis.com", "/v1internal:loadCodeAssist", ALLOW),
    (
        GOOGLE_OAUTH,
        "daily-cloudcode-pa.googleapis.com",
        "/v1internal:streamGenerateContent",
        ALLOW,
    ),
    (GOOGLE_OAUTH, "cloudcode-pa.googleapis.com", "/v2/x", D403),
    (GOOGLE_OAUTH, "generativelanguage.googleapis.com", "/v1beta/models", PASS),
    # muse: api.meta.ai host-wide
    (MUSE, "api.meta.ai", "/anything/at/all", ALLOW),
    (MUSE, "api.meta.ai", "/", ALLOW),
    (MUSE, "meta.ai", "/", PASS),
    # local: never a credential target
    (LOCAL, "127.0.0.1:11434", "/v1/chat/completions", PASS),
    (LOCAL, "api.anthropic.com", "/v1/messages", PASS),
    # custom: only the leased base_url origin and path prefix, private and LAN included
    (CUSTOM, "llm.internal.example:8443", "/api/v1/chat", ALLOW),
    (CUSTOM, "LLM.internal.example:8443", "/api/v1/chat", ALLOW),
    (CUSTOM, "LLM.internal.example:8443", "/anything", (403, "path_scope_denied")),
    (CUSTOM, "llm.internal.example", "/api/v1/chat", PASS),
    (CUSTOM, "llm.internal.example:8444", "/api/v1/chat", PASS),
    (CUSTOM, "api.openai.com", "/v1/chat/completions", PASS),
    (CUSTOM_LAN, "10.1.2.3:8000", "/v1/chat/completions", ALLOW),
    (CUSTOM_LAN, "10.1.2.3", "/v1/chat/completions", PASS),
    (CUSTOM_LAN, "10.1.2.4:8000", "/v1/chat/completions", PASS),
]


def verdict(decision) -> object:
    if isinstance(decision, Allow):
        return ALLOW
    if isinstance(decision, PassThrough):
        return PASS
    assert isinstance(decision, Deny)
    return (decision.status, decision.code)


@pytest.mark.parametrize(("spec", "host", "path", "want"), SCOPE_ROWS)
def test_scope_table(spec: ScopeSpec, host: str, path: str, want: object) -> None:
    assert verdict(decide(spec, host, "POST", path)) == want


@pytest.mark.parametrize(
    "path",
    [
        "/v1/../admin",
        "/v1/%2e%2e/admin",
        "/v1/%2E%2E/admin",
        "/v1/%252e%252e/admin",  # double-encoded: a `%` survives one decode
        "/v1//messages",
        "/v1/%2f/messages",
        "/v1\\messages",
        "/v1/%5cmessages",
        "/v1/messages%3Fx=1",
        "/v1/messages%23frag",
        "/v1/messages?x=1",
        "/v1/mess%00ages",
        "/v1/mess\nages",
        "/v1/méssages",
        "v1/messages",
        "",
    ],
)
def test_path_rejected_on_credential_hosts(path: str) -> None:
    assert verdict(decide(ANTHROPIC, "api.anthropic.com", "GET", path)) == D400
    assert verdict(decide(CUSTOM, "llm.internal.example:8443", "GET", path)) == D400
    with pytest.raises(PathRejected):
        normalize_path(path)


def test_path_rejected_never_applies_to_other_hosts() -> None:
    assert isinstance(decide(ANTHROPIC, "example.com", "GET", "/a/../b"), PassThrough)


def test_normalize_decodes_once_and_returns_forwardable_path() -> None:
    assert normalize_path("/v1/mess%61ges") == "/v1/messages"
    decision = decide(ANTHROPIC, "api.anthropic.com", "GET", "/v1/mess%61ges")
    assert decision == Allow("api.anthropic.com", "/v1/messages")


def test_encoded_dot_dot_cannot_escape_prefix() -> None:
    # `/v1/%2e%2e/api/oauth` would be `/api/oauth` upstream
    decision = decide(ANTHROPIC, "api.anthropic.com", "GET", "/v1/%2e%2e/api/oauth")
    assert verdict(decision) == D400


GIT_ROWS = [
    # GitHub Git over HTTPS on github.com
    (GITHUB, "github.com", "/Acme/Repo.git/info/refs", ALLOW),
    (GITHUB, "github.com", "/acme/repo/info/refs", ALLOW),  # .git optional, case folds
    (GITHUB, "github.com", "/ACME/REPO.git/git-upload-pack", ALLOW),
    (GITHUB, "github.com", "/acme/repo.git/git-receive-pack", ALLOW),
    (GITHUB, "GitHub.com:443", "/acme/repo.git/info/refs", ALLOW),
    (GITHUB, "github.com", "/acme/other.git/info/refs", D403R),
    (GITHUB, "github.com", "/evil/repo.git/info/refs", D403R),
    (GITHUB, "github.com", "/acme/repo.git.git/info/refs", D403R),  # one .git only
    (GITHUB, "github.com", "/acme/repo-fork.git/info/refs", D403R),
    (GITHUB, "github.com", "/acme/repo.git/info/lfs", D403R),
    (GITHUB, "github.com", "/acme/repo.git", D403R),
    (GITHUB, "github.com", "/acme", D403R),
    (GITHUB, "github.com", "/", D403R),
    (GITHUB, "github.com", "/acme/repo.git/objects/info/packs", D403R),
    # GitHub REST on api.github.com: /repos/<owner>/<repo>[/...]
    (GITHUB, "api.github.com", "/repos/acme/repo", ALLOW),
    (GITHUB, "api.github.com", "/repos/Acme/Repo/pulls", ALLOW),
    (GITHUB, "api.github.com", "/repos/acme/repo/issues/3/comments", ALLOW),
    (GITHUB, "api.github.com", "/repos/acme/other/pulls", D403R),
    (GITHUB, "api.github.com", "/repos/acme", D403R),
    (GITHUB, "api.github.com", "/user", D403R),
    (GITHUB, "api.github.com", "/orgs/acme/repos", D403R),
    (GITHUB, "api.github.com", "/graphql", D403R),
    # smart-HTTP paths are not valid on the API host and vice versa
    (GITHUB, "api.github.com", "/acme/repo.git/info/refs", D403R),
    (GITHUB, "github.com", "/repos/acme/repo/pulls", D403R),
    # LFS and every other host: not a credential target
    (GITHUB, "github-cloud.githubusercontent.com", "/alambic/x", PASS),
    (GITHUB, "lfs.github.com", "/acme/repo.git/info/lfs/objects/batch", PASS),
    (GITHUB, "example.com", "/acme/repo.git/info/refs", PASS),
    # Gitea: one host for Git and `/api/v1`
    (GITEA, "git.example.org", "/Acme/Repo.git/info/refs", ALLOW),
    (GITEA, "git.example.org", "/acme/repo/git-upload-pack", ALLOW),
    (GITEA, "git.example.org", "/api/v1/repos/acme/repo/pulls", ALLOW),
    (GITEA, "git.example.org", "/api/v1/repos/acme/other/pulls", D403R),
    (GITEA, "git.example.org", "/api/v1/user", D403R),
    (GITEA, "git.example.org", "/api/v1/repos/acme", D403R),
    (GITEA, "git.example.org", "/acme/other.git/info/refs", D403R),
    (GITEA, "git.example.org", "/api/v1/orgs/acme", D403R),
    (GITEA, "api.github.com", "/repos/acme/repo", PASS),
    (GITEA, "github.com", "/acme/repo.git/info/refs", PASS),
]


@pytest.mark.parametrize(("spec", "host", "path", "want"), GIT_ROWS)
def test_git_scope_and_normalization(
    spec: ScopeSpec, host: str, path: str, want: object
) -> None:
    assert verdict(decide(spec, host, "GET", path)) == want


@pytest.mark.parametrize(
    ("host", "path"),
    [
        ("github.com", "/acme/repo.git/../other.git/info/refs"),
        ("github.com", "/acme/repo.git/%2e%2e/other.git/info/refs"),
        ("github.com", "/acme/repo.git/%252e%252e/other.git/info/refs"),
        ("github.com", "/acme//repo.git/info/refs"),
        ("github.com", "/acme\\repo.git/info/refs"),
        ("api.github.com", "/repos/acme/repo/../../other/repo"),
        ("api.github.com", "/repos/acme/repo/%2e%2e/other/repo"),
        ("api.github.com", "/repos/acme/repo?x=1"),
    ],
)
def test_git_path_rejected(host: str, path: str) -> None:
    assert verdict(decide(GITHUB, host, "GET", path)) == D400


def test_git_path_rejected_on_gitea_host_only() -> None:
    assert (
        verdict(decide(GITEA, "git.example.org", "GET", "/api/v1/repos/a/../b")) == D400
    )
    assert isinstance(decide(GITEA, "example.com", "GET", "/a/../b"), PassThrough)


def test_git_allow_forwards_normalized_path() -> None:
    decision = decide(GITHUB, "github.com", "GET", "/acme/re%70o.git/info/refs")
    assert decision == Allow("github.com", "/acme/repo.git/info/refs")


def test_git_case_sensitive_forge_target() -> None:
    spec = ScopeSpec(
        "repository",
        "gitea",
        forge=ForgeTarget("gitea", "git.example.org", "Acme", "Repo", fold_case=False),
    )
    assert isinstance(
        decide(spec, "git.example.org", "GET", "/Acme/Repo/info/refs"), Allow
    )
    assert (
        verdict(decide(spec, "git.example.org", "GET", "/acme/repo/info/refs")) == D403R
    )


def test_hosts_for() -> None:
    assert hosts_for(ANTHROPIC) == {"api.anthropic.com"}
    assert hosts_for(OPENAI_KEY) == {"api.openai.com"}
    assert hosts_for(OPENAI_CHATGPT) == {"api.openai.com", "chatgpt.com"}
    assert hosts_for(GOOGLE_OAUTH) == {
        "www.googleapis.com",
        "cloudcode-pa.googleapis.com",
        "daily-cloudcode-pa.googleapis.com",
    }
    assert hosts_for(GITHUB) == {"github.com", "api.github.com"}
    assert hosts_for(GITEA) == {"git.example.org"}
    assert hosts_for(CUSTOM) == {"llm.internal.example:8443"}
    assert hosts_for(LOCAL) == frozenset()


def test_origin_of_defaults_ports() -> None:
    assert origin_of("https://Example.com:443/x") == ("https", "example.com")
    assert origin_of("http://example.com:80") == ("http", "example.com")
    assert origin_of("http://[::1]:8080/v1") == ("http", "[::1]:8080")


def test_expiry_margins() -> None:
    soon = NOW + timedelta(minutes=4)
    later = NOW + timedelta(minutes=6)
    assert not is_fresh("cursor", soon, NOW)
    assert not is_fresh("google", soon, NOW)
    assert is_fresh("cursor", later, NOW)
    assert is_fresh("google", later, NOW)
    assert is_fresh("anthropic", soon, NOW)  # others refuse only when past
    assert not is_fresh("anthropic", NOW - timedelta(seconds=1), NOW)
    assert not is_fresh("openai", NOW, NOW)
    assert is_fresh("anthropic", None, NOW)


# ---------------------------------------------------------------- resolver


def jwt(exp: datetime) -> str:
    def enc(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'none'})}.{enc({'exp': int(exp.timestamp())})}.sig"


@pytest.fixture(autouse=True)
async def agent(db: Database) -> None:
    await insert_agent(db, AGENT)


@pytest.fixture
def store() -> MemorySecretStore:
    return MemorySecretStore()


async def add_account(
    db: Database,
    store: MemorySecretStore,
    name: str,
    provider: str,
    doc: dict,
    *,
    state: str = "available",
    config: dict | None = None,
) -> str:
    await store.put(name, doc)
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO accounts (id, name, provider, kind, secret_ref, priority,"
            " max_leases, state, disabled_reason, exhausted_until, auto_disabled,"
            " labels, created_at, updated_at, token_limits, config)"
            " VALUES (?, ?, ?, 'api_key', ?, 0, NULL, ?, ?, ?, 0, '{}', ?, ?, NULL, ?)",
            (
                f"acct-{name}",
                name,
                provider,
                f"sops:{name}",
                state,
                "test" if state == "disabled" else None,
                ts(tx.now + timedelta(hours=1)) if state == "exhausted" else None,
                ts(tx.now),
                ts(tx.now),
                json.dumps(config) if config else None,
            ),
        )
    return f"acct-{name}"


async def add_lease(
    db: Database,
    account_id: str,
    lease_id: str,
    *,
    role: str = "engine",
    agent: str = AGENT,
    proxy: int = 1,
) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO account_leases"
            " (id, account_id, agent_id, providers, leased_at, role, proxy)"
            " VALUES (?, ?, ?, '[]', ?, ?, ?)",
            (lease_id, account_id, agent, ts(tx.now), role, proxy),
        )


async def release_lease(db: Database, lease_id: str) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE account_leases SET released_at = ?, release_reason = 'done'"
            " WHERE id = ?",
            (ts(tx.now), lease_id),
        )


class Mono:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def mono() -> Mono:
    return Mono()


@pytest.fixture
def resolver(db: Database, store: MemorySecretStore, mono: Mono) -> LeaseResolver:
    return LeaseResolver(db, store, ttl_s=30.0, monotonic=mono)


async def test_active_lease_resolves_to_grant(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    acct = await add_account(db, store, "claude", "anthropic", {"api_key": "sk-real"})
    await add_lease(db, acct, "lease-1")
    grant = await resolver.resolve("lease-1", now=NOW)
    assert (grant.agent_id, grant.account_id, grant.role) == (AGENT, acct, "engine")
    assert grant.provider == "anthropic"
    assert grant.scope == ScopeSpec("engine", "anthropic", "api_key")
    assert grant.credential.kind == "api_key"
    assert grant.credential.value == "sk-real"
    assert grant.hosts == {"api.anthropic.com"}
    assert grant.task_id is None


async def test_grant_carries_the_agents_claimed_task(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    from argus_api.tasks import service as tasks
    from argus_core.tasks import TaskCreate

    async with db.write() as tx:
        await tasks.create_task(
            tx, TaskCreate(project="demo", title="proxy task"), "admin:test"
        )
        task = await tasks.claim(tx, AGENT, [])
    assert task is not None
    acct = await add_account(db, store, "claude", "anthropic", {"api_key": "k"})
    await add_lease(db, acct, "lease-1")
    assert (await resolver.resolve("lease-1", now=NOW)).task_id == task.id


async def test_unknown_released_and_disabled_leases_are_inactive(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    acct = await add_account(db, store, "claude", "anthropic", {"api_key": "k"})
    dead = await add_account(
        db, store, "dead", "anthropic", {"api_key": "k"}, state="disabled"
    )
    await add_lease(db, acct, "lease-1")
    await insert_agent(db, "agent-q")
    await add_lease(db, dead, "lease-2", agent="agent-q")
    for lease_id in ("nope", "lease-2"):
        with pytest.raises(ProxyAuthError) as err:
            await resolver.resolve(lease_id, now=NOW)
        assert (err.value.status, err.value.code) == (401, LEASE_INACTIVE)
    await resolver.resolve("lease-1", now=NOW)
    await release_lease(db, "lease-1")
    resolver.evict("lease-1")
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=NOW)
    assert err.value.code == LEASE_INACTIVE


async def test_exhausted_account_still_resolves_until_its_lease_ends(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    # Exhaustion is an event (evicts) and releases the lease; the row decides.
    acct = await add_account(
        db, store, "claude", "anthropic", {"api_key": "k"}, state="exhausted"
    )
    await add_lease(db, acct, "lease-1")
    assert (await resolver.resolve("lease-1", now=NOW)).account_id == acct


async def test_cache_hit_ttl_and_evict(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver, mono: Mono
) -> None:
    acct = await add_account(db, store, "claude", "anthropic", {"api_key": "k"})
    await add_lease(db, acct, "lease-1")
    first = await resolver.resolve("lease-1", now=NOW)
    await release_lease(db, "lease-1")
    assert await resolver.resolve("lease-1", now=NOW) is first  # cached
    assert len(resolver) == 1
    mono.now += 31  # past the TTL: read again
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=NOW)
    assert err.value.code == LEASE_INACTIVE
    assert len(resolver) == 0


async def test_failed_lookups_are_not_cached(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    with pytest.raises(ProxyAuthError):
        await resolver.resolve("lease-1", now=NOW)
    acct = await add_account(db, store, "claude", "anthropic", {"api_key": "k"})
    await add_lease(db, acct, "lease-1")
    assert (await resolver.resolve("lease-1", now=NOW)).lease_id == "lease-1"


def event(kind: str, subject_id: str, **data: object) -> Event:
    return Event(0, NOW, "system", "account", subject_id, kind, dict(data))


async def two_leases(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> str:
    acct = await add_account(db, store, "claude", "anthropic", {"api_key": "k"})
    other = await add_account(db, store, "other", "anthropic", {"api_key": "k2"})
    await insert_agent(db, "agent-q")
    await add_lease(db, acct, "lease-1")
    await add_lease(db, other, "lease-2", agent="agent-q")
    await resolver.resolve("lease-1", now=NOW)
    await resolver.resolve("lease-2", now=NOW)
    assert len(resolver) == 2
    return acct


async def test_release_event_evicts_the_named_lease(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    await two_leases(db, store, resolver)
    await release_lease(db, "lease-1")
    resolver.apply_event(event("account.released", "acct-claude", lease_id="lease-1"))
    assert len(resolver) == 1
    with pytest.raises(ProxyAuthError):
        await resolver.resolve("lease-1", now=NOW)
    assert (await resolver.resolve("lease-2", now=NOW)).lease_id == "lease-2"


@pytest.mark.parametrize(
    "kind",
    [
        "account.exhausted",
        "account.auth_rejected",
        "account.auth_expired",
        "account.disabled",
        "account.deleted",
        "account.credential_rotated",
        "account.credential_renewed",
    ],
)
async def test_account_events_evict_that_accounts_leases(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver, kind: str
) -> None:
    acct = await two_leases(db, store, resolver)
    resolver.apply_event(event(kind, acct))
    assert len(resolver) == 1  # lease-2 is another account's


@pytest.mark.parametrize(
    "kind",
    ["task.run_ended", "task.worker_run_ended", "task.released", "task.archived"],
)
async def test_task_events_evict_leases_of_that_task(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver, kind: str
) -> None:
    from argus_api.tasks import service as tasks
    from argus_core.tasks import TaskCreate

    async with db.write() as tx:
        await tasks.create_task(
            tx, TaskCreate(project="demo", title="proxy task"), "admin:test"
        )
        task = await tasks.claim(tx, AGENT, [])
    assert task is not None
    await two_leases(db, store, resolver)
    resolver.apply_event(Event(0, NOW, "system", "task", task.id, kind, {}))
    assert len(resolver) == 1


async def test_unrelated_events_leave_the_cache_alone(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    acct = await two_leases(db, store, resolver)
    resolver.apply_event(event("account.created", acct))
    resolver.apply_event(event("account.usage_reported", acct))
    assert len(resolver) == 2


@contextlib.asynccontextmanager
async def watching(
    resolver: LeaseResolver, monkeypatch: pytest.MonkeyPatch, bus: EventBus | None
) -> AsyncIterator[asyncio.Queue[str]]:
    """Run `resolver.watch`; the queue gets one item per applied event and one
    "overflow" when the watcher clears its cache."""
    steps: asyncio.Queue[str] = asyncio.Queue()
    real = resolver.apply_event

    def applied(evt: Event) -> None:
        real(evt)
        steps.put_nowait(evt.kind)

    monkeypatch.setattr(resolver, "apply_event", applied)
    monkeypatch.setattr(
        resolver_mod.log, "warning", lambda *a, **k: steps.put_nowait("overflow")
    )
    watcher = asyncio.create_task(resolver.watch(bus))
    await asyncio.sleep(0)  # yield once: the watcher subscribes before its first await
    try:
        yield steps
    finally:
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher


async def test_watch_applies_bus_events_and_clears_on_overflow(
    db: Database,
    store: MemorySecretStore,
    resolver: LeaseResolver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acct = await two_leases(db, store, resolver)
    bus = EventBus()
    async with watching(resolver, monkeypatch, bus) as steps:
        bus.publish(event("account.disabled", acct))
        assert await steps.get() == "account.disabled"
        assert len(resolver) == 1
        for i in range(1100):  # a subscriber 1000 events behind overflows
            bus.publish(event("account.created", f"x{i}"))
        while await steps.get() != "overflow":
            pass
        assert len(resolver) == 0


async def test_watch_sees_events_committed_through_the_database(
    db: Database,
    store: MemorySecretStore,
    resolver: LeaseResolver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.events import record

    acct = await two_leases(db, store, resolver)
    async with watching(resolver, monkeypatch, None) as steps:
        async with db.write() as tx:
            await record(tx, "system", "account", acct, "account.disabled", {})
        assert await steps.get() == "account.disabled"
        assert len(resolver) == 1


@pytest.mark.parametrize(
    ("provider", "doc", "expires"),
    [
        (
            "anthropic",
            {
                "claudeAiOauth": {
                    "accessToken": "at",
                    "refreshToken": "rt",
                    "expiresAt": int((NOW - timedelta(minutes=1)).timestamp() * 1000),
                }
            },
            None,
        ),
        ("openai", {"tokens": {"access_token": jwt(NOW - timedelta(hours=1))}}, None),
        ("cursor", {"accessToken": jwt(NOW + timedelta(minutes=3))}, None),
        (
            "google",
            {
                "access_token": "ya29.x",
                "expiry": (NOW + timedelta(minutes=2)).isoformat(),
            },
            None,
        ),
    ],
)
async def test_expired_material_fails_closed(
    db: Database,
    store: MemorySecretStore,
    resolver: LeaseResolver,
    provider: str,
    doc: dict,
    expires: None,
) -> None:
    acct = await add_account(db, store, "cred", provider, doc)
    await add_lease(db, acct, "lease-1")
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=NOW)
    assert (err.value.status, err.value.code) == (401, CREDENTIAL_EXPIRED)
    assert len(resolver) == 0


async def test_cached_grant_is_rechecked_for_expiry(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    doc = {"accessToken": jwt(NOW + timedelta(minutes=10))}
    acct = await add_account(db, store, "cur", "cursor", doc)
    await add_lease(db, acct, "lease-1")
    await resolver.resolve("lease-1", now=NOW)
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=NOW + timedelta(minutes=6))
    assert err.value.code == CREDENTIAL_EXPIRED


async def test_fresh_oauth_material_resolves_as_bearer(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    doc = {"access_token": "ya29.x", "expiry": (NOW + timedelta(hours=1)).isoformat()}
    acct = await add_account(db, store, "g", "google", doc)
    await add_lease(db, acct, "lease-1")
    grant = await resolver.resolve("lease-1", now=NOW)
    assert grant.credential.kind == "bearer"
    assert grant.scope.auth_mode == "oauth"
    assert grant.hosts == hosts_for(GOOGLE_OAUTH)


@pytest.mark.parametrize(
    ("provider", "doc"),
    [
        ("anthropic", {"unrelated": "x"}),
        ("anthropic", {"api_key": "   "}),
        ("openai", {"auth_mode": "chatgpt", "tokens": {"refresh_token": "r"}}),
    ],
)
async def test_unusable_material_is_unavailable(
    db: Database,
    store: MemorySecretStore,
    resolver: LeaseResolver,
    provider: str,
    doc: dict,
) -> None:
    acct = await add_account(db, store, "cred", provider, doc)
    await add_lease(db, acct, "lease-1")
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=NOW)
    assert err.value.code == CREDENTIAL_UNAVAILABLE


async def test_missing_secret_is_unavailable(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    acct = await add_account(db, store, "cred", "anthropic", {"api_key": "k"})
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE accounts SET secret_ref = 'sops:gone' WHERE id = ?", (acct,)
        )
    await add_lease(db, acct, "lease-1")
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=NOW)
    assert err.value.code == CREDENTIAL_UNAVAILABLE


async def test_legacy_repository_account_lease_stays_unavailable(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    acct = await add_account(db, store, "forge", "github", {"token": "ghp_x"})
    await add_lease(db, acct, "lease-1", role="repository")
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=NOW)
    assert err.value.code == CREDENTIAL_UNAVAILABLE


async def test_repository_lease_resolves_from_forge_integration_and_ends_with_claim(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver, tmp_path: Path
) -> None:
    from argus_api.integrations import delivery as int_delivery
    from argus_api.integrations import service as int_service
    from argus_api.integrations.delivery import DeliveryRequest
    from argus_api.proxy.tokens import TokenMinter
    from argus_api.tasks import service as tasks
    from argus_core.tasks import TaskCreate

    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO projects (slug, name, description, repository_url, created_at, updated_at)"
            " VALUES ('forge-proj', 'Forge', '', 'https://github.com/Acme/Widget.git', ?, ?)",
            (ts(NOW), ts(NOW)),
        )
    integ = await int_service.create(
        db,
        store,
        "forge-proj",
        int_service.IntegrationCreate(
            kind="forge",
            name="forge",
            access="read_write",
            config={"host": "github.com"},
            secret=int_service.SecretIn(token="ghp_real_forge_secret"),
        ),
        "admin:test",
    )
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE agents SET capabilities = '[\"repository:write\"]' WHERE id = ?",
            (AGENT,),
        )
        await tasks.create_task(
            tx,
            TaskCreate(
                project="forge-proj",
                title="repo task",
                required_capabilities=["repository:write"],
            ),
            "admin:test",
        )
        task = await tasks.claim(tx, AGENT, ["repository:write"])
    assert task is not None
    minter = TokenMinter(tmp_path / "proxy-ca")
    async with db.write() as tx:
        leased = await int_delivery.repository_proxy_lease(
            tx,
            task.id,
            DeliveryRequest(attempt=task.attempt),
            AGENT,
            f"agent:{AGENT}",
            store,
            minter=minter,
            proxy_base="127.0.0.1:10256",
            store_available=True,
        )
    assert leased.kind == "forge_proxy"
    assert leased.provider == "github"
    assert "ghp_real_forge_secret" not in repr(leased)
    assert await resolver.active_lease_ids(AGENT) == [leased.lease_id]
    grant = await resolver.resolve(leased.lease_id, now=NOW)
    assert grant.provider == "github"
    assert grant.role == "repository"
    assert grant.account_id == integ.id
    assert grant.task_id == task.id
    assert grant.credential.value == "ghp_real_forge_secret"
    assert grant.scope.forge == ForgeTarget("github", "github.com", "acme", "widget")
    assert isinstance(
        decide(grant.scope, "github.com", "GET", "/Acme/Widget.git/info/refs"), Allow
    )
    assert decide(
        grant.scope, "github.com", "GET", "/other/repo.git/info/refs"
    ) == Deny(403, "repo_scope_denied")

    # Another project lands on the same repository: its base is guarded at once.
    merge = ("api.github.com", "PUT", "/repos/acme/widget/pulls/7/merge")
    assert isinstance(decide(grant.scope, *merge), Allow)
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO projects (slug, name, description, repository_url, created_at, updated_at)"
            " VALUES ('twin', 'Twin', '', 'https://github.com/acme/widget', ?, ?)",
            (ts(NOW), ts(NOW)),
        )
        await tx.conn.execute(
            "INSERT INTO settings (scope, key, value, updated_at, updated_by)"
            " VALUES ('twin', 'delivery.merge_queue', ?, ?, 'x')",
            ('{"mode": "land", "base": "main"}', ts(NOW)),
        )
    resolver.apply_event(
        event("settings.changed", "twin:x", scope="twin", key="delivery.merge_queue")
    )
    guarded = await resolver.resolve(leased.lease_id, now=NOW)
    assert guarded.scope.forge is not None
    assert guarded.scope.forge.guarded == {"main"}
    assert decide(guarded.scope, *merge) == Deny(403, "merge_queue_only")
    # Nor does the worker get the token itself, which would go around the proxy.
    async with db.write() as tx:
        with pytest.raises(ConflictError) as raw:
            await int_delivery.repository_credential(
                tx,
                task.id,
                DeliveryRequest(attempt=task.attempt),
                AGENT,
                f"agent:{AGENT}",
                store,
                store_available=True,
            )
    assert raw.value.code == "merge_queue_only"

    # Ending the claim releases the repository lease and stops the proxy grant.
    async with db.write() as tx:
        await tasks.fail(
            tx, AGENT, task.id, task.attempt, "boom", "runtime_switch_failed"
        )
    assert await resolver.active_lease_ids(AGENT) == []
    resolver.evict(leased.lease_id)
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve(leased.lease_id, now=NOW)
    assert err.value.code == LEASE_INACTIVE


async def test_custom_lease_scope_is_its_base_url(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    config = {"base_url": "https://llm.example.com/v1", "label": "x"}
    acct = await add_account(
        db, store, "cust", "custom", {"api_key": "ck"}, config=config
    )
    await add_lease(db, acct, "lease-1")
    grant = await resolver.resolve("lease-1", now=NOW)
    assert grant.scope.base_url == "https://llm.example.com/v1"
    assert grant.hosts == {"llm.example.com"}
    assert isinstance(decide(grant.scope, "llm.example.com", "POST", "/v1/x"), Allow)


async def test_no_network_call_and_no_raw_secret_in_logs(
    db: Database,
    store: MemorySecretStore,
    resolver: LeaseResolver,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-ant-VERY-SECRET-value"
    acct = await add_account(db, store, "claude", "anthropic", {"api_key": secret})
    await add_lease(db, acct, "lease-1")

    def no_network(*args, **kwargs):
        raise AssertionError("the resolver made a network call")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    caplog.set_level(logging.DEBUG)
    grant = await resolver.resolve("lease-1", now=NOW)
    await resolver.resolve("lease-1", now=NOW)
    with pytest.raises(ProxyAuthError):
        await resolver.resolve("lease-9", now=NOW)
    resolver.apply_event(event("account.disabled", acct))
    assert secret not in caplog.text
    assert secret not in repr(grant)
    assert secret not in repr(grant.credential)
    assert secret not in str(ProxyAuthError("x"))


def test_extract_never_reads_refresh_tokens() -> None:
    doc = {
        "claudeAiOauth": {"accessToken": "at", "refreshToken": "RT-SECRET"},
    }
    found = extract("anthropic", doc)
    assert found is not None
    assert "RT-SECRET" not in repr(found)
    assert extract("anthropic", {"claudeAiOauth": {"refreshToken": "RT"}}) is None
    assert extract("unknown", {"api_key": "k"}) is None


@pytest.mark.parametrize(
    ("provider", "doc", "kind", "mode_"),
    [
        ("anthropic", {"oauth_token": "o"}, "bearer", "oauth_token"),
        ("openai", {"auth_mode": "apikey", "OPENAI_API_KEY": "k"}, "api_key", "apikey"),
        ("google", {"api_key": "AIza"}, "api_key", "api_key"),
        ("muse", {"api_key": "m"}, "api_key", "api_key"),
        (
            "muse",
            {"providers": {"meta": {"access_token": "t"}}},
            "bearer",
            "oauth_token",
        ),
        ("custom", {"api_key": "c"}, "bearer", "api_key"),
    ],
)
def test_extract_shapes(provider: str, doc: dict, kind: str, mode_: str) -> None:
    found = extract(provider, doc)
    assert found is not None
    assert (found[0].kind, found[1]) == (kind, mode_)


def test_resolver_module_has_no_http_client() -> None:
    source = Path(resolver_mod.__file__).read_text()
    for name in ("httpx", "aiohttp", "urllib.request", "requests", "socket"):
        assert f"import {name}" not in source


# ---------------------------------------------------------------- listener


def request_head(line: str, *headers: str) -> bytes:
    return ("\r\n".join([line, *headers]) + "\r\n\r\n").encode()


async def exchange(port: int, raw: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw)
    await writer.drain()
    writer.write_eof()
    data = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return data


@pytest.fixture
async def server() -> AsyncIterator[ProxyServer]:
    srv = ProxyServer("127.0.0.1", 0)
    await srv.start()
    yield srv
    await srv.stop()


async def test_both_handlers_answer_501(server: ProxyServer) -> None:
    port = server.bound_port
    assert port
    reverse = await exchange(
        port, request_head("POST /v1/messages HTTP/1.1", "Host: api.anthropic.com")
    )
    assert reverse.startswith(b"HTTP/1.1 501 ")
    assert b'"not_implemented"' in reverse
    connect = await exchange(
        port,
        request_head("CONNECT github.com:443 HTTP/1.1", "Host: github.com:443"),
    )
    assert connect.startswith(b"HTTP/1.1 501 ")


async def test_connect_and_reverse_dispatch_to_their_handlers() -> None:
    seen: list[tuple[str, str, str]] = []

    def make(mode_: str):
        async def handler(request: Request, reader, writer) -> Observation:
            seen.append((mode_, request.method, request.target))
            assert request.header("authorization") == "Bearer secret-header"
            await respond(writer, 200, "OK", mode_)
            return Observation("lease-1", "anthropic", mode_, "h", 200, 1)

        return handler

    stats = ProxyStats()
    srv = ProxyServer(
        "127.0.0.1", 0, reverse=make("reverse"), connect=make("connect"), stats=stats
    )
    await srv.start()
    try:
        assert srv.bound_port
        auth = "Authorization: Bearer secret-header"
        await exchange(srv.bound_port, request_head("GET /v1/x HTTP/1.1", auth))
        await exchange(srv.bound_port, request_head("CONNECT h:443 HTTP/1.1", auth))
        # Python up to 3.11 (urllib, pip, requests) sends CONNECT as HTTP/1.0.
        await exchange(srv.bound_port, request_head("CONNECT h:443 HTTP/1.0", auth))
    finally:
        await srv.stop()
    assert seen == [
        ("reverse", "GET", "/v1/x"),
        ("connect", "CONNECT", "h:443"),
        ("connect", "CONNECT", "h:443"),
    ]


@pytest.mark.parametrize(
    "raw",
    [
        b"GARBAGE\r\n\r\n",
        b"get /x HTTP/1.1\r\n\r\n",
        b"GET /x HTTP/1.0\r\n\r\n",
        b"GET /x HTTP/1.1\r\nBad Header : v\r\n\r\n",
        b"GET /x HTTP/1.1\r\nnocolon\r\n\r\n",
        b"GET /x HTTP/1.1\r\n" + b"X: " + b"a" * 70000 + b"\r\n\r\n",
        b"GET /x HTTP/1.1\r\n",  # never finished
    ],
)
async def test_malformed_heads_get_400(server: ProxyServer, raw: bytes) -> None:
    assert server.bound_port
    data = await exchange(server.bound_port, raw)
    assert data == b"" or data.startswith(b"HTTP/1.1 400 ")


async def test_stop_closes_the_socket() -> None:
    srv = ProxyServer("127.0.0.1", 0)
    await srv.start()
    port = srv.bound_port
    assert port
    await srv.stop()
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


async def test_observations_log_no_secrets(caplog: pytest.LogCaptureFixture) -> None:
    from argus_core.logging import TextFormatter

    caplog.set_level(logging.INFO)
    stats = ProxyStats()
    stats.observe(Observation("lease-1", "anthropic", "reverse", "api.x", 429, 12))
    stats.observe(Observation("lease-1", "anthropic", "reverse", "api.x", 200, 3))
    proxy_records = [r for r in caplog.records if r.name == "argus_api.proxy.server"]
    rendered = "\n".join(TextFormatter().format(r) for r in proxy_records)
    assert "lease_id=lease-1" in rendered
    assert "status_code=429" in rendered
    assert [r.levelname for r in proxy_records] == ["WARNING", "INFO"]
    assert TOKEN_PREFIX not in rendered
    assert stats.requests[("lease-1", "anthropic", "reverse", "api.x", 429)] == 1
    assert stats.upstream_rejections[("lease-1", 429)] == 1
    assert sum(stats.upstream_rejections.values()) == 1


def test_request_repr_hides_headers() -> None:
    req = Request("GET", "/", "HTTP/1.1", (("Authorization", "Bearer hunter2"),))
    assert "hunter2" not in repr(req)
    assert req.header("AUTHORIZATION") == "Bearer hunter2"


async def test_serve_records_and_releases_on_cancel() -> None:
    srv = ProxyServer("127.0.0.1", 0)
    stats = LoopStats("credential_proxy", 60.0, event_driven=True)
    task = asyncio.create_task(srv.serve(stats))
    await srv.started.wait()
    assert srv.bound_port
    port = srv.bound_port
    assert stats.passes_total == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


# ---------------------------------------------------------------- lifespan


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def test_bind_unset_opens_nothing_and_writes_no_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", "t" * 32)
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_BIND", raising=False)
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
    with TestClient(app) as client:
        assert "credential_proxy" not in client.app.state.supervised
        assert not hasattr(client.app.state, "credential_proxy")
    assert not (tmp_path / "proxy-ca").exists()


def test_bind_set_starts_under_supervision_and_stops_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = free_port()
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", "t" * 32)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
    with TestClient(app) as client:
        client.portal.call(app.state.credential_proxy.server.started.wait)
        assert listening(port)
        assert "credential_proxy" in client.app.state.supervised
        assert mode(tmp_path / "proxy-ca" / KEY_FILE) == 0o600
    assert not listening(port)


# ---------------------------------------------------------------- reverse proxy

SECRET = "sk-REAL-upstream-secret"
CLIENT_KEY = "sk-client-own-key"


class Upstream:
    """A fake upstream. Records each request head and body; the test chooses the
    response with `reply`."""

    def __init__(self) -> None:
        self.requests: list[tuple[list[str], bytes]] = []
        self.connects: list[tuple[str, str, int]] = []
        self.reply: Callable[[asyncio.StreamWriter], Awaitable[None]] = self.ok
        self.server: asyncio.Server | None = None

    @staticmethod
    async def ok(writer: asyncio.StreamWriter) -> None:
        body = b'{"ok":true}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
        )

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)

    @property
    def port(self) -> int:
        assert self.server
        return self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self.server
        self.server.close()
        await self.server.wait_closed()

    async def connector(
        self, scheme: str, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        self.connects.append((scheme, host, port))
        return await asyncio.open_connection("127.0.0.1", self.port)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raw = await reader.readuntil(b"\r\n\r\n")
        lines = raw[:-4].decode("latin-1").split("\r\n")
        heads = {
            k.lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])
        }
        body = b""
        if "content-length" in heads:
            body = await reader.readexactly(int(heads["content-length"]))
        elif heads.get("transfer-encoding") == "chunked":
            while True:
                size = int((await reader.readuntil(b"\r\n")).strip(), 16)
                chunk = await reader.readexactly(size + 2)
                if size == 0:
                    break
                body += chunk[:-2]
        self.requests.append((lines, body))
        try:
            await self.reply(writer)
            await writer.drain()
        finally:
            writer.close()

    def header(self, name: str, index: int = -1) -> str | None:
        lines, _ = self.requests[index]
        for line in lines[1:]:
            key, _, value = line.partition(":")
            if key.lower() == name.lower():
                return value.strip()
        return None

    def raw(self, index: int = -1) -> str:
        return "\r\n".join(self.requests[index][0])


@dataclass
class Rig:
    port: int
    upstream: Upstream
    minter: TokenMinter
    stats: ProxyStats
    resolver: LeaseResolver
    server: ProxyServer | None = None

    def token(self, lease_id: str = "lease-1") -> str:
        return self.minter.mint(lease_id)

    async def call(
        self,
        target: str,
        *,
        token: str | None = None,
        method: str = "POST",
        body: bytes = b"{}",
        headers: tuple[str, ...] = (),
        auth: str = "x-api-key",
    ) -> bytes:
        head = [f"{method} {target} HTTP/1.1", "Host: 127.0.0.1"]
        if token is not None:
            head.append(
                f"x-api-key: {token}" if auth == "x-api-key" else f"{auth}: {token}"
            )
        head += [f"Content-Length: {len(body)}", *headers]
        res = await exchange(self.port, request_head(*head) + body)
        if self.server is not None:  # the observation lands as the connection ends
            await asyncio.gather(*self.server._connections)
        return res


@pytest.fixture
async def rig(tmp_path: Path, resolver: LeaseResolver) -> AsyncIterator[Rig]:
    upstream = Upstream()
    await upstream.start()
    minter = TokenMinter(tmp_path / "ca")
    proxy = ReverseProxy(minter, resolver, connector=upstream.connector)
    server = ProxyServer("127.0.0.1", 0, reverse=proxy.handle)
    await server.start()
    assert server.bound_port
    yield Rig(server.bound_port, upstream, minter, server.stats, resolver, server)
    await server.stop()
    await upstream.stop()


def status_of(response: bytes) -> int:
    return int(response.split(b" ", 2)[1])


def error_of(response: bytes) -> str:
    return json.loads(response.split(b"\r\n\r\n", 1)[1])["error"]


async def anthropic_lease(
    db: Database, store: MemorySecretStore, doc: dict | None = None
) -> str:
    acct = await add_account(
        db, store, "claude", "anthropic", doc or {"api_key": SECRET}
    )
    await add_lease(db, acct, "lease-1")
    return acct


async def test_anthropic_route_injects_the_leased_key_not_the_clients(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)
    res = await rig.call(
        "/proxy/anthropic/v1/messages?beta=true",
        token=rig.token(),
        headers=(
            f"Authorization: Bearer {CLIENT_KEY}",
            f"Cookie: s={CLIENT_KEY}",
            "Proxy-Authorization: Basic eDp5",
            "Connection: keep-alive",
            "anthropic-version: 2023-06-01",
        ),
        body=b'{"model":"x"}',
    )
    assert status_of(res) == 200
    assert rig.upstream.connects == [("https", "api.anthropic.com", 443)]
    lines, body = rig.upstream.requests[0]
    assert lines[0] == "POST /v1/messages?beta=true HTTP/1.1"
    assert body == b'{"model":"x"}'
    assert rig.upstream.header("x-api-key") == SECRET
    assert rig.upstream.header("host") == "api.anthropic.com"
    assert rig.upstream.header("anthropic-version") == "2023-06-01"
    assert rig.upstream.header("authorization") is None
    assert rig.upstream.header("cookie") is None
    assert rig.upstream.header("proxy-authorization") is None
    assert rig.upstream.header("connection") == "close"
    assert CLIENT_KEY not in rig.upstream.raw()
    assert TOKEN_PREFIX not in rig.upstream.raw()


async def test_anthropic_oauth_material_goes_out_as_a_bearer(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store, {"oauth_token": "oat-secret"})
    res = await rig.call(
        "/proxy/anthropic/v1/messages", token=rig.token(), auth="Authorization"
    )
    assert status_of(res) == 401  # a bare token with no scheme is not a Bearer
    res = await rig.call(
        "/proxy/anthropic/v1/messages",
        token=f"Bearer {rig.token()}",
        auth="Authorization",
    )
    assert status_of(res) == 200
    assert rig.upstream.header("authorization") == "Bearer oat-secret"
    assert rig.upstream.header("x-api-key") is None


async def test_openai_route_injects_a_bearer(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    acct = await add_account(
        db, store, "oa", "openai", {"auth_mode": "apikey", "OPENAI_API_KEY": SECRET}
    )
    await add_lease(db, acct, "lease-1")
    res = await rig.call(
        "/proxy/openai/v1/chat/completions",
        token=f"Bearer {rig.token()}",
        auth="Authorization",
    )
    assert status_of(res) == 200
    assert rig.upstream.connects == [("https", "api.openai.com", 443)]
    assert rig.upstream.header("authorization") == f"Bearer {SECRET}"
    assert rig.upstream.requests[0][0][0] == "POST /v1/chat/completions HTTP/1.1"


async def test_custom_route_reaches_only_the_accounts_origin(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    config = {"base_url": "http://llm.internal:8080/v1", "label": "x"}
    acct = await add_account(
        db, store, "cust", "custom", {"api_key": SECRET}, config=config
    )
    await add_lease(db, acct, "lease-1")
    res = await rig.call(
        "/proxy/custom/lease-1/v1/chat/completions",
        token=f"Bearer {rig.token()}",
        auth="Authorization",
        headers=("Host: evil.example",),
    )
    assert status_of(res) == 200
    assert rig.upstream.connects == [("http", "llm.internal", 8080)]
    assert rig.upstream.header("host") == "llm.internal:8080"
    assert rig.upstream.header("authorization") == f"Bearer {SECRET}"


async def test_custom_route_for_another_lease_gets_no_credential(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    config = {"base_url": "https://llm.example.com/v1", "label": "x"}
    acct = await add_account(
        db, store, "cust", "custom", {"api_key": SECRET}, config=config
    )
    await add_lease(db, acct, "lease-1")
    await insert_agent(db, "agent-q")
    await add_lease(db, acct, "lease-2", agent="agent-q")
    res = await rig.call(
        "/proxy/custom/lease-2/v1/x",
        token=f"Bearer {rig.token('lease-1')}",
        auth="Authorization",
    )
    assert (status_of(res), error_of(res)) == (401, "proxy_lease_inactive")
    assert not rig.upstream.requests


async def test_forge_route_injects_basic_auth_over_plain_http(
    tmp_path: Path, rig: Rig
) -> None:
    target = ForgeTarget("gitea", "gitea.lan:3000", "Acme", "App")

    class Forge:
        async def resolve(self, lease_id: str, **kw):
            from argus_api.proxy.resolver import LeaseGrant, UpstreamCredential

            return LeaseGrant(
                AGENT,
                None,
                lease_id,
                "acct",
                "repository",
                "gitea",
                ScopeSpec("repository", "gitea", forge=target),
                UpstreamCredential("bearer", SECRET),
            )

    proxy = ReverseProxy(rig.minter, Forge(), connector=rig.upstream.connector)  # type: ignore[arg-type]  # a stub resolver  # a stub resolver
    server = ProxyServer("127.0.0.1", 0, reverse=proxy.handle)
    await server.start()
    try:
        assert server.bound_port
        forge = Rig(
            server.bound_port, rig.upstream, rig.minter, server.stats, rig.resolver
        )
        basic = base64.b64encode(f"x:{rig.token()}".encode()).decode()
        res = await forge.call(
            "/proxy/forge/lease-1/acme/app.git/info/refs?service=git-upload-pack",
            method="GET",
            body=b"",
            token=f"Basic {basic}",
            auth="Authorization",
        )
        assert status_of(res) == 200
        assert rig.upstream.connects == [("http", "gitea.lan", 3000)]
        expected = base64.b64encode(f"argus:{SECRET}".encode()).decode()
        assert rig.upstream.header("authorization") == f"Basic {expected}"
        assert rig.upstream.requests[0][0][0] == (
            "GET /acme/app.git/info/refs?service=git-upload-pack HTTP/1.1"
        )
        # Another repository on the same forge: refused, nothing goes upstream.
        other = await forge.call(
            "/proxy/forge/lease-1/acme/other.git/info/refs",
            method="GET",
            body=b"",
            token=f"Basic {basic}",
            auth="Authorization",
        )
        assert (status_of(other), error_of(other)) == (403, "repo_scope_denied")
        assert len(rig.upstream.requests) == 1
    finally:
        await server.stop()


@pytest.mark.parametrize(
    "mangle",
    [
        lambda t: t[:-1] + ("A" if t[-1] != "A" else "B"),
        lambda t: t + "x",
        lambda t: "argus-lease-lease-1.deadbeef",
        lambda t: "sk-ant-client-key",
    ],
)
async def test_tampered_tokens_get_no_credential(
    db: Database, store: MemorySecretStore, rig: Rig, mangle
) -> None:
    await anthropic_lease(db, store)
    res = await rig.call("/proxy/anthropic/v1/messages", token=mangle(rig.token()))
    assert (status_of(res), error_of(res)) == (401, "proxy_lease_inactive")
    assert not rig.upstream.requests
    res = await rig.call("/proxy/anthropic/v1/messages")  # no token at all
    assert status_of(res) == 401
    # Git sends its URL credentials only after a challenge names a scheme.
    assert b'\r\nWWW-Authenticate: Basic realm="argus"\r\n' in res
    assert not rig.upstream.requests


async def test_revoked_lease_token_stops_working(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)
    assert status_of(await rig.call("/proxy/anthropic/v1/m", token=rig.token())) == 200
    await release_lease(db, "lease-1")
    rig.resolver.evict("lease-1")  # what the release event does
    res = await rig.call("/proxy/anthropic/v1/m", token=rig.token())
    assert (status_of(res), error_of(res)) == (401, "proxy_lease_inactive")
    assert len(rig.upstream.requests) == 1


async def test_expired_credential_material_is_refused_not_refreshed(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    expired = 1000  # epoch + 1 s, in milliseconds
    doc = {
        "claudeAiOauth": {
            "accessToken": "at",
            "refreshToken": "rt",
            "expiresAt": expired,
        }
    }
    await anthropic_lease(db, store, doc)
    res = await rig.call(
        "/proxy/anthropic/v1/m", token=f"Bearer {rig.token()}", auth="Authorization"
    )
    assert (status_of(res), error_of(res)) == (401, "proxy_credential_expired")
    assert not rig.upstream.connects


async def test_wrong_provider_route_gets_no_credential(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)
    res = await rig.call("/proxy/openai/v1/chat/completions", token=rig.token())
    assert (status_of(res), error_of(res)) == (401, "proxy_lease_inactive")
    assert not rig.upstream.connects


@pytest.mark.parametrize(
    ("target", "status", "code"),
    [
        ("/proxy/anthropic/v1/../admin", 400, "path_rejected"),
        ("/proxy/anthropic/v1/%2e%2e/admin", 400, "path_rejected"),
        ("/proxy/anthropic/v1/%252e/x", 400, "path_rejected"),
        ("/proxy/anthropic//v1/x", 400, "path_rejected"),
        ("/proxy/anthropic/admin/keys", 403, "path_scope_denied"),
        ("/proxy/anthropic", 400, "path_rejected"),
        ("/proxy/nope/v1/x", 404, "proxy_route_not_found"),
        ("/v1/messages", 404, "proxy_route_not_found"),
        ("/proxy/anthropicx/v1/x", 404, "proxy_route_not_found"),
    ],
)
async def test_bad_paths_never_reach_the_upstream(
    db: Database,
    store: MemorySecretStore,
    rig: Rig,
    target: str,
    status: int,
    code: str,
) -> None:
    await anthropic_lease(db, store)
    res = await rig.call(target, token=rig.token())
    assert (status_of(res), error_of(res)) == (status, code)
    assert not rig.upstream.connects


async def test_ambiguous_request_framing_is_refused(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)
    res = await rig.call(
        "/proxy/anthropic/v1/m",
        token=rig.token(),
        headers=("Transfer-Encoding: chunked",),
    )
    assert (status_of(res), error_of(res)) == (400, "bad_request")
    assert not rig.upstream.connects


@pytest.mark.parametrize("status", [401, 403, 429])
async def test_upstream_rejections_pass_through_and_are_counted(
    db: Database, store: MemorySecretStore, rig: Rig, status: int
) -> None:
    await anthropic_lease(db, store)

    async def reject(writer: asyncio.StreamWriter) -> None:
        writer.write(
            b"HTTP/1.1 %d X\r\nRetry-After: 7\r\nContent-Length: 2\r\n\r\n{}" % status
        )

    rig.upstream.reply = reject
    res = await rig.call("/proxy/anthropic/v1/m", token=rig.token())
    assert status_of(res) == status
    assert b"Retry-After: 7" in res
    key = ("lease-1", "anthropic", "reverse", "api.anthropic.com", status)
    assert rig.stats.requests[key] == 1
    assert rig.stats.upstream_rejections[("lease-1", status)] == 1


async def test_proxy_refusals_are_not_counted_as_upstream_rejections(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)
    await rig.call("/proxy/anthropic/admin", token=rig.token())
    assert sum(rig.stats.requests.values()) == 1
    assert not rig.stats.upstream_rejections


async def test_sse_events_arrive_before_the_upstream_finishes(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)
    first_sent = asyncio.Event()
    release = asyncio.Event()

    async def stream(writer: asyncio.StreamWriter) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
        )
        event = b"data: one\n\n"
        writer.write(b"%x\r\n%s\r\n" % (len(event), event))
        await writer.drain()
        first_sent.set()
        await release.wait()
        writer.write(b"0\r\n\r\n")

    rig.upstream.reply = stream
    reader, writer = await asyncio.open_connection("127.0.0.1", rig.port)
    writer.write(
        request_head(
            "POST /proxy/anthropic/v1/messages HTTP/1.1",
            "Host: x",
            f"x-api-key: {rig.token()}",
            "Content-Length: 2",
        )
        + b"{}"
    )
    await writer.drain()
    seen = b""
    while b"data: one" not in seen:  # the upstream is still open: not buffered
        seen += await asyncio.wait_for(reader.read(4096), 5)
    assert not release.is_set()
    release.set()
    rest = await asyncio.wait_for(reader.read(), 5)
    assert rest.endswith(b"0\r\n\r\n")
    writer.close()


async def test_large_bodies_stream_in_bounded_pieces(
    db: Database, store: MemorySecretStore, rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus_api.proxy import reverse

    await anthropic_lease(db, store)
    size = 6 * 1024 * 1024
    peak = 0
    real = reverse._copy_exact

    async def watched(reader, writer, length):
        nonlocal peak
        transport = writer.transport
        orig = writer.write

        def write(data: bytes) -> None:
            nonlocal peak
            peak = max(peak, len(data))
            orig(data)

        writer.write = write  # type: ignore[method-assign]  # watch the sizes written
        del transport
        await real(reader, writer, length)

    monkeypatch.setattr(reverse, "_copy_exact", watched)

    async def echo_size(writer: asyncio.StreamWriter) -> None:
        body = b"x" * size
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % size)
        writer.write(body)

    rig.upstream.reply = echo_size
    res = await rig.call("/proxy/anthropic/v1/m", token=rig.token(), body=b"y" * size)
    assert status_of(res) == 200
    assert len(res.split(b"\r\n\r\n", 1)[1]) == size
    assert len(rig.upstream.requests[0][1]) == size
    assert 0 < peak <= reverse.CHUNK


async def test_chunked_request_bodies_are_relayed_as_chunked(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)
    raw = (
        request_head(
            "POST /proxy/anthropic/v1/messages HTTP/1.1",
            "Host: x",
            f"x-api-key: {rig.token()}",
            "Transfer-Encoding: chunked",
        )
        + b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
    )
    res = await exchange(rig.port, raw)
    assert status_of(res) == 200
    assert rig.upstream.requests[0][1] == b"hello world"
    assert rig.upstream.header("transfer-encoding") == "chunked"


async def test_unreachable_upstream_is_a_502_without_secrets(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)

    async def refuse(scheme: str, host: str, port: int):
        raise ConnectionRefusedError(SECRET)

    proxy = ReverseProxy(rig.minter, rig.resolver, connector=refuse)
    server = ProxyServer("127.0.0.1", 0, reverse=proxy.handle)
    await server.start()
    try:
        assert server.bound_port
        down = Rig(
            server.bound_port, rig.upstream, rig.minter, server.stats, rig.resolver
        )
        res = await down.call("/proxy/anthropic/v1/m", token=rig.token())
        assert (status_of(res), error_of(res)) == (502, "upstream_unavailable")
        assert SECRET.encode() not in res
    finally:
        await server.stop()


async def test_logs_and_metrics_carry_no_secret(
    db: Database,
    store: MemorySecretStore,
    rig: Rig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from argus_api.ops import render_metrics, snapshot

    caplog.set_level(logging.DEBUG)
    await anthropic_lease(db, store)
    token = rig.token()
    await rig.call("/proxy/anthropic/v1/m?key=" + CLIENT_KEY, token=token)
    tampered = token[:-1] + ("1" if token.endswith("0") else "0")
    await rig.call("/proxy/anthropic/v1/m", token=tampered)
    snap = await snapshot(db, tmp_path / "argus.db", tmp_path)
    metrics = render_metrics(snap, {}, uptime_s=1.0, secrets_ok=True, proxy=rig.stats)
    for blob in (caplog.text, metrics):
        assert SECRET not in blob
        assert CLIENT_KEY not in blob
        assert token not in blob
        assert TOKEN_PREFIX not in blob
    assert (
        'argus_proxy_requests_total{lease_id="lease-1",provider="anthropic",'
        'mode="reverse",upstream_host="api.anthropic.com",status_code="200"} 1'
    ) in metrics
    assert "argus_proxy_request_latency_ms_count" in metrics


# ---------------------------------------------------------------- hardening regressions


@pytest.mark.parametrize(
    "raw",
    [
        b"GET /proxy/anthropic/v1/m?a=1\nX-Injected: 1 HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /proxy/anthropic/v1/m HTTP/1.1\r\nHost: x\r\nBad Header: v\r\n\r\n",
        b"GET /proxy/anthropic/v1/m HTTP/1.1\r\nHost: x\r\nX-Foo: a\nb\r\n\r\n",
    ],
)
async def test_read_request_rejects_smuggling_and_bad_headers(raw: bytes) -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    reader.feed_eof()
    with pytest.raises(MalformedRequest):
        await read_request(reader)


@pytest.mark.parametrize(
    "bad_path",
    ["/v1/%20messages", "/v1/%E2%98%83", "/v1/%C3%A9"],
)
def test_normalize_path_rejects_spaces_and_decoded_non_ascii(bad_path: str) -> None:
    with pytest.raises(PathRejected):
        normalize_path(bad_path)


@pytest.mark.parametrize("bad_chunk", [b"-1\r\n", b"-3\r\n", b"+5\r\n", b"0x5\r\n"])
async def test_reverse_proxy_rejects_signed_or_prefixed_chunk_sizes(
    db: Database, store: MemorySecretStore, rig: Rig, bad_chunk: bytes
) -> None:
    await anthropic_lease(db, store)
    raw = (
        request_head(
            "POST /proxy/anthropic/v1/messages HTTP/1.1",
            "Host: x",
            f"x-api-key: {rig.token()}",
            "Transfer-Encoding: chunked",
        )
        + bad_chunk
        + b"hello\r\n0\r\n\r\n"
    )
    res = await exchange(rig.port, raw)
    assert status_of(res) == 502


async def test_reverse_proxy_strips_connection_nominated_headers(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    await anthropic_lease(db, store)
    res = await rig.call(
        "/proxy/anthropic/v1/m",
        token=rig.token(),
        headers=("Connection: X-Strip-Me, Keep-Alive", "X-Strip-Me: drop"),
    )
    assert status_of(res) == 200
    assert rig.upstream.header("x-strip-me") is None


async def test_reverse_proxy_enforces_custom_base_url_prefix(
    db: Database, store: MemorySecretStore, rig: Rig
) -> None:
    config = {"base_url": "http://llm.internal:8080/v1beta/openai", "label": "x"}
    acct = await add_account(
        db, store, "cust", "custom", {"api_key": SECRET}, config=config
    )
    await add_lease(db, acct, "lease-1")
    ok = await rig.call(
        "/proxy/custom/lease-1/v1beta/openai/chat/completions",
        token=f"Bearer {rig.token()}",
        auth="Authorization",
    )
    assert status_of(ok) == 200
    denied = await rig.call(
        "/proxy/custom/lease-1/admin/secret",
        token=f"Bearer {rig.token()}",
        auth="Authorization",
    )
    assert (status_of(denied), error_of(denied)) == (403, "path_scope_denied")


async def test_resolver_rejects_non_proxy_and_auth_rejected_leases(
    db: Database, store: MemorySecretStore
) -> None:
    acct = await add_account(db, store, "ant", "anthropic", {"api_key": SECRET})
    await add_lease(db, acct, "lease-inline", role="executor", proxy=0)
    await add_lease(db, acct, "lease-proxy", role="engine", proxy=1)
    resolver = LeaseResolver(db, store)
    with pytest.raises(ProxyAuthError, match=LEASE_INACTIVE):
        await resolver.resolve("lease-inline", now=NOW)
    assert await resolver.active_lease_ids(AGENT) == ["lease-proxy"]
    # Recording account.auth_rejected blocks the account even without releasing the lease.
    async with db.write() as tx:
        await record(
            tx,
            "system",
            "account",
            acct,
            "account.auth_rejected",
            {"role": "engine", "reason": "401"},
        )
    resolver.evict("lease-proxy")
    with pytest.raises(ProxyAuthError, match=LEASE_INACTIVE):
        await resolver.resolve("lease-proxy", now=NOW)


def test_oauth_expiry_fails_closed_when_missing() -> None:
    assert is_fresh("cursor", None, NOW, auth_mode="oauth") is False
    assert is_fresh("google", None, NOW, auth_mode="oauth") is False
    assert is_fresh("google", None, NOW, auth_mode="api_key") is True
    assert is_fresh("anthropic", None, NOW, auth_mode="api_key") is True


async def test_proxy_server_stop_does_not_hang_with_open_client() -> None:
    connected = asyncio.Event()
    gate = asyncio.Event()

    async def hold(_req, _reader, _writer):
        connected.set()
        await gate.wait()
        return None

    server = ProxyServer("127.0.0.1", 0, reverse=hold)
    await server.start()
    assert server.bound_port is not None
    _r, client_w = await asyncio.open_connection("127.0.0.1", server.bound_port)
    client_w.write(b"GET /hold HTTP/1.1\r\nHost: x\r\n\r\n")
    await client_w.drain()
    await connected.wait()
    await server.stop()
    client_w.close()


def test_claim_proxy_delivery_and_ca_endpoint_and_advertise_addr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = free_port()
    admin_tok = "t" * 32
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", admin_tok)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{port}")
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_ADVERTISE", f"172.17.0.1:{port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
    with TestClient(app) as client:
        mem_secrets = MemorySecretStore()
        app.state.secrets = mem_secrets
        app.state.credential_proxy.resolver._secrets = mem_secrets
        adm = {"Authorization": f"Bearer {admin_tok}"}
        # CA PEM endpoint serves the public CA certificate.
        ca_res = client.get("/api/proxy/ca.pem", headers=adm)
        assert ca_res.status_code == 200
        assert ca_res.text.startswith("-----BEGIN CERTIFICATE-----")
        # Create an Anthropic API key account and a worker agent.
        api_key = "sk-ant-api03-" + "a" * 40
        acc = client.post(
            "/api/accounts",
            headers=adm,
            json={
                "name": "ant-proxy",
                "provider": "anthropic",
                "kind": "api_key",
                "credential": {"api_key": api_key},
            },
        )
        assert acc.status_code == 201, acc.text
        tok = client.post(
            "/api/agents/bootstrap-tokens",
            headers=adm,
            json={"role": "worker", "capabilities": ["repository:write"]},
        )
        assert tok.status_code == 201, tok.text
        reg = client.post(
            "/api/agents/register",
            json={
                "bootstrap_token": tok.json()["token"],
                "name": "native-1",
                "capabilities": ["repository:write"],
            },
        )
        assert reg.status_code == 201, reg.text
        agent_id = reg.json()["agent"]["id"]
        w_hdr = {"Authorization": f"Bearer {reg.json()['token']}"}
        # Worker can also fetch the CA PEM.
        assert client.get("/api/proxy/ca.pem", headers=w_hdr).status_code == 200
        # Create and claim a task with credential_delivery="proxy".
        t_res = client.post(
            "/api/tasks",
            headers=adm,
            json={"project": "demo", "title": "proxy claim", "spec": "do it"},
        )
        assert t_res.status_code == 201, t_res.text
        claim = client.post(
            "/api/tasks/claim",
            headers=w_hdr,
            json={
                "capabilities": ["repository:write"],
                "runtime_providers": ["anthropic"],
                "credential_delivery": "proxy",
            },
        )
        assert claim.status_code == 200, claim.text
        claimed = claim.json()
        lease = claimed["engine_lease"]
        assert lease is not None
        assert lease["credential"] == {}
        assert api_key not in claim.text
        assert lease["proxy"]["token"].startswith(TOKEN_PREFIX)
        assert lease["proxy"]["base_url"] == f"http://172.17.0.1:{port}/proxy/anthropic"
        assert lease["proxy"]["connect_password"]
        assert lease["proxy"]["connect_url"] == (
            f"http://{agent_id}:{lease['proxy']['connect_password']}@172.17.0.1:{port}"
        )


def test_claim_proxy_delivery_carries_codex_workspace_id_on_engine_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = free_port()
    admin_tok = "t" * 32
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", admin_tok)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{port}")
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_ADVERTISE", f"172.17.0.1:{port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
    workspace = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    secret_access = "access-token-MUST-NOT-LEAK"
    with TestClient(app) as client:
        mem_secrets = MemorySecretStore()
        app.state.secrets = mem_secrets
        app.state.credential_proxy.resolver._secrets = mem_secrets
        adm = {"Authorization": f"Bearer {admin_tok}"}
        acc = client.post(
            "/api/accounts",
            headers=adm,
            json={
                "name": "codex-claim",
                "provider": "openai",
                "credential": {
                    "auth_mode": "chatgpt",
                    "tokens": {
                        "id_token": "id-token-TEST-FIXTURE-0",
                        "access_token": secret_access,
                        "refresh_token": "refresh-token-MUST-NOT-LEAK",
                        "account_id": workspace,
                    },
                },
            },
        )
        assert acc.status_code == 201, acc.text
        tok = client.post(
            "/api/agents/bootstrap-tokens",
            headers=adm,
            json={"role": "worker", "capabilities": ["repository:write"]},
        )
        assert tok.status_code == 201, tok.text
        reg = client.post(
            "/api/agents/register",
            json={
                "bootstrap_token": tok.json()["token"],
                "name": "native-codex",
                "capabilities": ["repository:write"],
            },
        )
        assert reg.status_code == 201, reg.text
        w_hdr = {"Authorization": f"Bearer {reg.json()['token']}"}
        t_res = client.post(
            "/api/tasks",
            headers=adm,
            json={"project": "demo", "title": "codex proxy claim", "spec": "do it"},
        )
        assert t_res.status_code == 201, t_res.text
        claim = client.post(
            "/api/tasks/claim",
            headers=w_hdr,
            json={
                "capabilities": ["repository:write"],
                "runtime_providers": ["openai"],
                "credential_delivery": "proxy",
            },
        )
        assert claim.status_code == 200, claim.text
        engine = claim.json()["engine_lease"]
        assert engine is not None
        assert secret_access not in claim.text
        assert engine["credential"] == {"chatgpt_workspace_id": workspace}
        assert engine["proxy"]["connect_url"].startswith(
            f"http://{reg.json()['agent']['id']}:"
        )


# ------------------------------------------------- Cursor api_key exchange

CURSOR_KEY = "key_cursor_exchange_secret"


class FakeExchange:
    """A fake `/auth/exchange_user_api_key` endpoint behind a mock transport."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: list[Callable[[], httpx.Response]] = []
        self.clock = NOW
        self.gate: asyncio.Event | None = None

    def ok(self, ttl: timedelta = timedelta(hours=1)) -> None:
        token = jwt(self.clock + ttl)
        self.answers.append(
            lambda: httpx.Response(
                200, json={"accessToken": token, "refreshToken": "refresh-secret"}
            )
        )

    def status(self, code: int) -> None:
        self.answers.append(lambda: httpx.Response(code, text="upstream says no"))

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.gate is not None:
            await self.gate.wait()
        if not self.answers:
            raise httpx.ConnectTimeout("timed out", request=request)
        return self.answers.pop(0)()


@pytest.fixture
def fake_exchange() -> FakeExchange:
    return FakeExchange()


@pytest.fixture
def cursor_resolver(
    db: Database, store: MemorySecretStore, mono: Mono, fake_exchange: FakeExchange
) -> LeaseResolver:
    exchanger = CursorExchanger(
        transport=httpx.MockTransport(fake_exchange),
        now=lambda: fake_exchange.clock,
        retry_delay_s=0,
    )
    # A zero TTL makes every resolve reload, so the exchange cache is what is tested.
    return LeaseResolver(db, store, ttl_s=0.0, monotonic=mono, exchanger=exchanger)


async def cursor_lease(db: Database, store: MemorySecretStore, key: str = CURSOR_KEY):
    acct = await add_account(db, store, "cur-key", "cursor", {"api_key": key})
    await add_lease(db, acct, "lease-1")
    return acct


async def test_cursor_api_key_resolves_to_exchanged_bearer(
    db: Database,
    store: MemorySecretStore,
    cursor_resolver: LeaseResolver,
    fake_exchange: FakeExchange,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await cursor_lease(db, store)
    fake_exchange.ok()
    grant = await cursor_resolver.resolve("lease-1", now=NOW)
    assert grant.credential.kind == "bearer"
    assert grant.credential.value == jwt(NOW + timedelta(hours=1))
    assert grant.credential.expires_at == NOW + timedelta(hours=1)
    assert grant.scope.auth_mode == "oauth"
    assert grant.hosts == hosts_for(grant.scope)
    (req,) = fake_exchange.requests
    assert (req.method, str(req.url)) == ("POST", EXCHANGE_URL)
    assert req.headers["authorization"] == f"Bearer {CURSOR_KEY}"
    assert req.content == b"{}"
    assert CURSOR_KEY not in repr(grant) + caplog.text
    assert "refresh-secret" not in repr(grant) + caplog.text


async def test_cursor_exchange_is_cached_until_the_margin(
    db: Database,
    store: MemorySecretStore,
    cursor_resolver: LeaseResolver,
    fake_exchange: FakeExchange,
) -> None:
    await cursor_lease(db, store)
    fake_exchange.ok(timedelta(minutes=20))
    first = await cursor_resolver.resolve("lease-1", now=NOW)
    again = await cursor_resolver.resolve("lease-1", now=NOW + timedelta(minutes=14))
    assert again.credential.value == first.credential.value
    assert len(fake_exchange.requests) == 1
    # Inside the 5-minute margin the next resolve exchanges again.
    fake_exchange.clock = NOW + timedelta(minutes=16)
    fake_exchange.ok()
    renewed = await cursor_resolver.resolve("lease-1", now=fake_exchange.clock)
    assert renewed.credential.value != first.credential.value
    assert len(fake_exchange.requests) == 2


async def test_cached_lease_grant_refreshes_near_expiry(
    db: Database,
    store: MemorySecretStore,
    mono: Mono,
    fake_exchange: FakeExchange,
) -> None:
    exchanger = CursorExchanger(
        transport=httpx.MockTransport(fake_exchange),
        now=lambda: fake_exchange.clock,
    )
    resolver = LeaseResolver(
        db, store, ttl_s=3600.0, monotonic=mono, exchanger=exchanger
    )
    await cursor_lease(db, store)
    fake_exchange.ok(timedelta(minutes=10))
    await resolver.resolve("lease-1", now=NOW)
    fake_exchange.clock = NOW + timedelta(minutes=6)
    fake_exchange.ok()
    grant = await resolver.resolve("lease-1", now=fake_exchange.clock)
    assert grant.credential.expires_at == fake_exchange.clock + timedelta(hours=1)
    assert len(fake_exchange.requests) == 2


@pytest.mark.parametrize("code", [401, 403, 400])
async def test_cursor_rejected_key_is_unavailable_without_retry(
    db: Database,
    store: MemorySecretStore,
    cursor_resolver: LeaseResolver,
    fake_exchange: FakeExchange,
    caplog: pytest.LogCaptureFixture,
    code: int,
) -> None:
    await cursor_lease(db, store)
    fake_exchange.status(code)
    with pytest.raises(ProxyAuthError) as err:
        await cursor_resolver.resolve("lease-1", now=NOW)
    assert (err.value.status, err.value.code) == (401, CREDENTIAL_UNAVAILABLE)
    assert len(fake_exchange.requests) == 1
    assert CURSOR_KEY not in caplog.text
    assert "upstream says no" not in caplog.text
    assert len(cursor_resolver) == 0


async def test_cursor_timeout_retries_once_then_refuses(
    db: Database,
    store: MemorySecretStore,
    cursor_resolver: LeaseResolver,
    fake_exchange: FakeExchange,
) -> None:
    await cursor_lease(db, store)
    with pytest.raises(ProxyAuthError) as err:  # the fake times out when empty
        await cursor_resolver.resolve("lease-1", now=NOW)
    assert err.value.code == CREDENTIAL_UNAVAILABLE
    assert len(fake_exchange.requests) == 2
    # A transient 503 then a good answer succeeds on the retry.
    fake_exchange.status(503)
    fake_exchange.ok()
    grant = await cursor_resolver.resolve("lease-1", now=NOW)
    assert grant.credential.kind == "bearer"
    assert len(fake_exchange.requests) == 4


@pytest.mark.parametrize(
    "answer",
    [
        lambda: httpx.Response(200, text="not json"),
        lambda: httpx.Response(200, json={"accessToken": "not-a-jwt"}),
        lambda: httpx.Response(200, json={"refreshToken": "r"}),
        lambda: httpx.Response(
            200, json={"accessToken": jwt(NOW + timedelta(minutes=1))}
        ),
    ],
)
async def test_cursor_answer_without_usable_token_is_unavailable(
    db: Database,
    store: MemorySecretStore,
    cursor_resolver: LeaseResolver,
    fake_exchange: FakeExchange,
    answer: Callable[[], httpx.Response],
) -> None:
    await cursor_lease(db, store)
    fake_exchange.answers.append(answer)
    with pytest.raises(ProxyAuthError) as err:
        await cursor_resolver.resolve("lease-1", now=NOW)
    assert err.value.code == CREDENTIAL_UNAVAILABLE


async def test_concurrent_cursor_leases_exchange_once(
    db: Database,
    store: MemorySecretStore,
    cursor_resolver: LeaseResolver,
    fake_exchange: FakeExchange,
) -> None:
    acct = await cursor_lease(db, store)
    await add_lease(db, acct, "lease-2", role="executor")
    fake_exchange.gate = asyncio.Event()
    fake_exchange.ok()
    tasks = [
        asyncio.create_task(cursor_resolver.resolve(lease, now=NOW))
        for lease in ("lease-1", "lease-2", "lease-1")
    ]
    while not fake_exchange.requests:
        await asyncio.sleep(0)
    fake_exchange.gate.set()
    grants = await asyncio.gather(*tasks)
    assert len(fake_exchange.requests) == 1
    assert len({g.credential.value for g in grants}) == 1


async def test_rotated_cursor_key_is_exchanged_on_the_next_lease(
    db: Database,
    store: MemorySecretStore,
    cursor_resolver: LeaseResolver,
    fake_exchange: FakeExchange,
) -> None:
    await cursor_lease(db, store)
    fake_exchange.ok()
    await cursor_resolver.resolve("lease-1", now=NOW)
    await store.put("cur-key", {"api_key": "key_rotated"})
    fake_exchange.ok(timedelta(hours=2))
    grant = await cursor_resolver.resolve("lease-1", now=NOW)
    assert grant.credential.expires_at == NOW + timedelta(hours=2)
    assert fake_exchange.requests[-1].headers["authorization"] == "Bearer key_rotated"


async def test_injected_header_is_the_exchanged_token_and_never_the_key(
    db: Database,
    store: MemorySecretStore,
    cursor_resolver: LeaseResolver,
    fake_exchange: FakeExchange,
) -> None:
    from argus_api.proxy.connect import injection

    await cursor_lease(db, store)
    fake_exchange.ok()
    grant = await cursor_resolver.resolve("lease-1", now=NOW)
    header, value = injection(grant, "api2.cursor.sh", "/agent.v1.Run")
    assert (header, value) == (
        "Authorization",
        f"Bearer {jwt(NOW + timedelta(hours=1))}",
    )
    assert CURSOR_KEY not in value + repr(grant)
