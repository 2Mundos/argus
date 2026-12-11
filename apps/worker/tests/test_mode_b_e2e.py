"""Mode B end to end, offline: the worker's real wiring (`sessions/wiring.py`) for each
CONNECT engine, driven through the real in-process credential proxy and fake TLS
upstreams (`packages/worker-tools/security/proxy_harness.py`).

Each case reads the sentinel and the CONNECT settings from the wiring a container
would get, sends a request the way the engine's HTTP stack does (CONNECT with the
proxy password, TLS to the mounted CA, sentinel in the engine's auth header), and
checks what the fake upstream received. The real engine CLIs against the same proxy
are measured by the harness itself (`make credential-isolation`) and in the worker
agent image (docs/specs/credential-proxy.spec.md section 4).

The parametrized cases hand-build their lease. The Anthropic test at the end takes the
lease from a real task claim on the in-process API instead, so it covers which mode
`delivered()` selects. All credentials are offline fixtures; no provider is called."""

import asyncio
import base64
import importlib.util
import json
import ssl
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_api.proxy import connect as connect_module
from argus_api.secrets import MemorySecretStore
from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_worker.runner import check_env
from argus_worker.sessions import wiring
from argus_worker.sessions.wiring import ProxySettings, Wiring
from worker_support import free_port

ROOT = Path(__file__).resolve().parents[3]
AGENT = "agent-e2e"


@pytest.fixture(scope="module")
def harness_module() -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location(
        "proxy_harness_e2e",
        ROOT / "packages" / "worker-tools" / "security" / "proxy_harness.py",
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    original = connect_module.decide
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        connect_module.decide = original
        sys.modules.pop(spec.name, None)


def _sentinel_in(w: Wiring, name: str) -> str:
    """The credential stand-in the container holds: an env value or a JSON file field."""
    if name in w.env:
        return w.env[name]
    path, _, field = name.partition("#")
    for f in w.files:
        if f.path.endswith(path):
            doc = json.loads(f.content)
            for part in field.split("."):
                doc = doc[part]
            return str(doc)
    raise AssertionError(f"no {name} in the wiring")


@dataclass
class Case:
    engine: str
    lease_kind: str  # proxy_harness LEASE_KINDS key
    account_kind: AccountKind
    provider: str
    wire: Callable[[AccountLease, ProxySettings], Wiring]
    sentinel: str  # env name, or `file-suffix#json.path`
    host: str
    allowed: str
    denied: str | None  # a path outside the scope, None when the scope is "/"
    header: str = "Authorization"
    scheme: str = "Bearer "


CASES = [
    Case(
        "cursor",
        "cursor",
        AccountKind.SUBSCRIPTION,
        "cursor",
        wiring.cursor,
        "config/cursor/auth.json#accessToken",
        "api2.cursor.sh",
        "/agent.v1.AgentService/Run",
        "/auth/exchange_user_api_key",
    ),
    Case(
        "agy-oauth",
        "google-oauth",
        AccountKind.SUBSCRIPTION,
        "google",
        wiring.agy,
        "antigravity-oauth-token#token.access_token",
        "cloudcode-pa.googleapis.com",
        "/v1internal:streamGenerateContent",
        "/v1/projects",
    ),
    Case(
        "agy-api-key",
        "google-api-key",
        AccountKind.API_KEY,
        "google",
        wiring.agy,
        "GEMINI_API_KEY",
        "generativelanguage.googleapis.com",
        "/v1beta/models/gemini-3.1-pro:generateContent",
        "/v1/files",
        header="x-goog-api-key",
        scheme="",
    ),
    Case(
        "muse",
        "muse",
        AccountKind.API_KEY,
        "muse",
        wiring.muse,
        "META_API_KEY",
        "api.meta.ai",
        "/v1/chat",
        None,  # the owner keeps scope `/` for now (credential-proxy spec Open items)
    ),
    Case(
        "claude-login",
        "anthropic-oauth",
        AccountKind.SUBSCRIPTION,
        "anthropic",
        wiring.claude,
        "CLAUDE_CODE_OAUTH_TOKEN",
        "api.anthropic.com",
        "/v1/messages",
        "/api/oauth/profile",
    ),
    Case(
        "codex-chatgpt",
        "openai-chatgpt",
        AccountKind.SUBSCRIPTION,
        "openai",
        wiring.codex,
        "codex/auth.json#tokens.access_token",
        "chatgpt.com",
        "/backend-api/codex/responses",
        "/api/accounts",
    ),
]


async def _through_connect(
    proxy_url: str,
    ca_file: str,
    host: str,
    path: str,
    header: str,
    value: str,
) -> tuple[int, str]:
    """CONNECT `host:443` the way the engine's HTTP stack does, then one request."""
    parts = urlsplit(proxy_url)
    assert parts.hostname is not None
    assert parts.port is not None
    reader, writer = await asyncio.open_connection(parts.hostname, parts.port)
    basic = base64.b64encode(f"{parts.username}:{parts.password}".encode()).decode()
    writer.write(
        f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n"
        f"Proxy-Authorization: Basic {basic}\r\n\r\n".encode()
    )
    await writer.drain()
    established = (await reader.readuntil(b"\r\n\r\n")).decode()
    assert " 200 " in established.split("\r\n", 1)[0], established
    ctx = ssl.create_default_context(cafile=ca_file)
    await writer.start_tls(ctx, server_hostname=host)
    writer.write(
        f"POST {path} HTTP/1.1\r\nHost: {host}\r\n{header}: {value}\r\n"
        "Content-Length: 2\r\nConnection: close\r\n\r\n{}".encode()
    )
    await writer.drain()
    raw = await reader.read()
    writer.close()
    head, _, body = raw.decode("latin-1").partition("\r\n\r\n")
    return int(head.split(" ", 2)[1]), body


def _lease(case: Case, token: str) -> AccountLease:
    credential: dict[str, str] = {}
    if case.engine == "codex-chatgpt":
        credential["chatgpt_workspace_id"] = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    return AccountLease(
        lease_id="lease-e2e",
        account_id="acct-e2e",
        name="main",
        provider=case.provider,
        kind=case.account_kind,
        role="engine",
        credential=credential,
        proxy=ProxyDelivery(token=token),
    )


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.engine)
async def test_engine_attempt_wiring_through_the_real_proxy(
    case: Case, harness_module: ModuleType, tmp_path: Path
) -> None:
    async with harness_module.Harness(tmp_path) as h:
        lease = h.lease(AGENT, case.lease_kind)
        w = case.wire(
            _lease(case, lease.token),
            ProxySettings(connect_url=h.proxy_url(AGENT), ca_file=str(h.trust)),
        )
        # The container holds sentinels only: no stand-in secret, no lease token.
        check_env(w.env, [lease.secret], w.opaque)
        everything = json.dumps(w.env) + "".join(f.content for f in w.files)
        assert lease.secret not in everything
        assert lease.token not in everything
        assert w.env["NODE_USE_ENV_PROXY"] == "1"
        assert w.env["GIT_HTTP_PROXY_AUTHMETHOD"] == "basic"
        for name in ("SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "GIT_SSL_CAINFO"):
            assert w.env[name] == str(h.trust)
        proxy_url = w.env["HTTPS_PROXY"]
        sentinel = _sentinel_in(w, case.sentinel)
        assert lease.secret != sentinel

        # Allowed host and path: the real credential, never the sentinel.
        status, _ = await _through_connect(
            proxy_url,
            str(h.trust),
            case.host,
            case.allowed,
            case.header,
            case.scheme + sentinel,
        )
        assert status == 200
        hit = h.upstream.hits[-1]
        assert (hit.host, hit.path) == (case.host, case.allowed)
        assert hit.markers == [f"secret:{case.lease_kind}"]

        # A path outside the scope: refused in the tunnel, nothing injected or sent.
        seen = len(h.upstream.hits)
        if case.denied is not None:
            status, body = await _through_connect(
                proxy_url,
                str(h.trust),
                case.host,
                case.denied,
                case.header,
                case.scheme + sentinel,
            )
            assert status == 403
            assert "path_scope_denied" in body
            assert len(h.upstream.hits) == seen
            assert lease.secret not in body

        # Any other host is an opaque tunnel: the sentinel passes unchanged.
        status, _ = await _through_connect(
            proxy_url,
            str(h.trust),
            "telemetry.example.test",
            "/collect",
            case.header,
            case.scheme + sentinel,
        )
        assert status == 200
        other = h.upstream.hits[-1]
        assert other.host == "telemetry.example.test"
        assert other.markers == ["sentinel"]
        assert len(h.upstream.hits) == seen + 1

        for secret in (lease.secret, h.tokens.connect_password(AGENT)):
            assert secret not in json.dumps(h.stats.observed, default=str)


ADMIN_TOKEN = "mode-b-admin-" + "m" * 32
# Offline fixtures in the three stored `anthropic` credential shapes.
OAUTH_TOKEN = "sk-ant-oat01-offline-fixture-setup-token"
LOGIN_TOKEN = "sk-ant-oat01-offline-fixture-login-token"
API_KEY = "sk-ant-api03-offline-fixture-api-key"


@pytest.mark.parametrize(
    ("credential", "secret", "kind"),
    [
        ({"oauth_token": OAUTH_TOKEN}, OAUTH_TOKEN, AccountKind.SUBSCRIPTION),
        (
            {
                "claudeAiOauth": {
                    "accessToken": LOGIN_TOKEN,
                    "refreshToken": "offline-fixture-refresh-token",
                    "expiresAt": 4102444800000,
                }
            },
            LOGIN_TOKEN,
            AccountKind.SUBSCRIPTION,
        ),
        ({"api_key": API_KEY}, API_KEY, AccountKind.API_KEY),
    ],
    ids=["setup-token", "claude-login", "api-key"],
)
async def test_claim_issued_anthropic_lease_selects_the_mode_by_account_kind(
    credential: dict[str, Any],
    secret: str,
    kind: AccountKind,
    harness_module: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy_addr = f"127.0.0.1:{free_port()}"
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", proxy_addr)
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)

    async with (
        harness_module.Harness(tmp_path / "fake") as h,
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://argus.test"
        ) as api,
    ):
        store = MemorySecretStore()
        app.state.secrets = store
        app.state.secrets_ok = True
        proxy_svc = app.state.credential_proxy
        proxy_svc.resolver._secrets = store
        proxy_svc.server.connect._open_upstream = h._open_verified
        await proxy_svc.server.started.wait()
        h.markers.add(secret, "real-credential")

        async def post(path: str, token: str, body: dict[str, Any]) -> Any:
            res = await api.post(
                f"/api{path}",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            assert res.is_success, res.text
            return res.json() if res.content else None

        await post(
            "/accounts",
            ADMIN_TOKEN,
            {"name": "claude", "provider": "anthropic", "credential": credential},
        )
        boot = await post("/agents/bootstrap-tokens", ADMIN_TOKEN, {})
        worker = await post(
            "/agents/register",
            ADMIN_TOKEN,
            {"bootstrap_token": boot["token"], "name": "native-1"},
        )
        res = await api.put(
            "/api/projects/demo",
            json={"name": "Demo"},
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        assert res.is_success, res.text
        await post("/tasks", ADMIN_TOKEN, {"project": "demo", "title": "t"})
        claimed = await post(
            "/tasks/claim",
            worker["token"],
            {"runtime_providers": ["anthropic"], "credential_delivery": "proxy"},
        )
        lease = AccountLease.model_validate(claimed["engine_lease"])
        assert lease.kind == kind
        assert lease.credential == {}
        assert secret not in json.dumps(claimed)
        assert lease.proxy is not None
        assert lease.proxy.connect_url is not None

        ca_file = tmp_path / "proxy-ca.pem"
        ca_file.write_bytes(proxy_svc.ca.cert_pem)
        w = wiring.claude(
            lease,
            ProxySettings(connect_url=lease.proxy.connect_url, ca_file=str(ca_file)),
        )
        check_env(w.env, [secret], w.opaque)
        assert secret not in json.dumps(w.env)
        assert w.env["HTTPS_PROXY"] == lease.proxy.connect_url
        assert w.env["NODE_EXTRA_CA_CERTS"] == str(ca_file)

        if kind == AccountKind.API_KEY:
            reverse = f"http://{proxy_addr}/proxy/anthropic"
            assert lease.proxy.base_url == reverse
            assert w.env["ANTHROPIC_BASE_URL"] == reverse
            assert w.env["ANTHROPIC_API_KEY"] == lease.proxy.token
            assert "CLAUDE_CODE_OAUTH_TOKEN" not in w.env
            return

        assert lease.proxy.base_url is None
        assert "ANTHROPIC_BASE_URL" not in w.env
        assert "ANTHROPIC_API_KEY" not in w.env
        assert w.env["CLAUDE_CODE_OAUTH_TOKEN"] == wiring.CLAUDE_SENTINEL
        assert lease.proxy.token not in json.dumps(w.env)

        async def send(path: str) -> tuple[int, str]:
            return await _through_connect(
                w.env["HTTPS_PROXY"],
                str(ca_file),
                "api.anthropic.com",
                path,
                "Authorization",
                f"Bearer {w.env['CLAUDE_CODE_OAUTH_TOKEN']}",
            )

        status, _ = await send("/v1/messages?beta=true")
        assert status == 200
        hit = h.upstream.hits[-1]
        assert (hit.host, hit.path.partition("?")[0]) == (
            "api.anthropic.com",
            "/v1/messages",
        )
        assert hit.markers == ["real-credential"]

        status, body = await send("/api/oauth/profile")
        assert status == 403
        assert "path_scope_denied" in body
        assert len(h.upstream.hits) == 1

        # A released lease closes the route: the CONNECT credential alone is nothing.
        await api.post(
            "/api/accounts/release",
            headers={"Authorization": f"Bearer {worker['token']}"},
        )
        with pytest.raises(AssertionError, match="407"):
            await send("/v1/messages")
        assert len(h.upstream.hits) == 1
