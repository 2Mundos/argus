"""Credential proxy phase 2a: tokens, scopes, config, resolver, listener."""

import asyncio
import base64
import contextlib
import json
import logging
import socket
import stat
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from api_support import insert_agent
from argus_api.config import Settings, parse_proxy_bind
from argus_api.db import Database, ts
from argus_api.events import Event, EventBus
from argus_api.main import app
from argus_api.ops import LoopStats
from argus_api.proxy import resolver as resolver_mod
from argus_api.proxy.resolver import (
    CREDENTIAL_EXPIRED,
    CREDENTIAL_UNAVAILABLE,
    LEASE_INACTIVE,
    LeaseResolver,
    ProxyAuthError,
    extract,
)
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
    Observation,
    ProxyServer,
    ProxyStats,
    Request,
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
    # custom: only the leased base_url origin, private and LAN included
    (CUSTOM, "llm.internal.example:8443", "/api/v1/chat", ALLOW),
    (CUSTOM, "LLM.internal.example:8443", "/anything", ALLOW),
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
) -> None:
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO account_leases"
            " (id, account_id, agent_id, providers, leased_at, role)"
            " VALUES (?, ?, ?, '[]', ?, ?)",
            (lease_id, account_id, agent, ts(tx.now), role),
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
        ("cursor", {"api_key": "needs-an-exchange"}),  # a network call: not here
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


async def test_repository_lease_is_unavailable_for_now(
    db: Database, store: MemorySecretStore, resolver: LeaseResolver
) -> None:
    acct = await add_account(db, store, "forge", "github", {"token": "ghp_x"})
    await add_lease(db, acct, "lease-1", role="repository")
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=NOW)
    assert err.value.code == CREDENTIAL_UNAVAILABLE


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
    finally:
        await srv.stop()
    assert seen == [("reverse", "GET", "/v1/x"), ("connect", "CONNECT", "h:443")]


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
    caplog.set_level(logging.INFO)
    stats = ProxyStats()
    stats.observe(Observation("lease-1", "anthropic", "reverse", "api.x", 429, 12))
    stats.observe(Observation("lease-1", "anthropic", "reverse", "api.x", 200, 3))
    assert "lease=lease-1" in caplog.text
    assert "status=429" in caplog.text
    assert TOKEN_PREFIX not in caplog.text
    assert stats.requests[("anthropic", "reverse", 429)] == 1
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
