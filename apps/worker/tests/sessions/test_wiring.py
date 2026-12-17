"""Credential-proxy wiring tests across every engine and executor (spec 3.4 & 5)."""

import base64
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest
from argus_core.accounts import AccountKind, AccountLease, LeaseRole, ProxyDelivery
from argus_core.custom_accounts import LeaseSettings
from argus_worker.runner import SpecError, check_env
from argus_worker.sessions import wiring
from argus_worker.sessions.wiring import ProxySettings, Wiring, WiringError

ROOT = Path(__file__).resolve().parents[4]

FORBIDDEN_VALUES = ("sk-real-provider-secret", "argus-agent-secret", "bootstrap-secret")


def _lease(
    provider: str,
    kind: AccountKind = AccountKind.API_KEY,
    *,
    role: LeaseRole = "engine",
    base_url: str | None = None,
    token: str = "pt-opaque-lease-token",
    credential: dict | None = None,
    settings: LeaseSettings | None = None,
    with_proxy: bool = True,
) -> AccountLease:
    return AccountLease(
        lease_id="lease-1",
        account_id="acct-1",
        name="main",
        provider=provider,
        kind=kind,
        role=role,
        credential=credential or {},
        settings=settings,
        proxy=ProxyDelivery(token=token, base_url=base_url) if with_proxy else None,
    )


def _assert_safe_wiring(w: Wiring) -> None:
    check_env(w.env, FORBIDDEN_VALUES, w.opaque)
    for f in w.files:
        for secret in FORBIDDEN_VALUES:
            assert secret not in f.content
    for val in w.env.values():
        if val in w.opaque:
            continue
        assert not re.match(
            r"^(?:sk-ant-api\d+|sk-proj-|AIza[0-9A-Za-z_-]{25}|ya29\.[0-9A-Za-z_-]{30})",
            val,
        )


def test_sentinels_match_proxy_harness() -> None:
    """Native worker sentinel values stay identical to 2d's proxy_harness."""
    spec = importlib.util.spec_from_file_location(
        "proxy_harness",
        ROOT / "packages" / "worker-tools" / "security" / "proxy_harness.py",
    )
    assert spec and spec.loader
    proxy_harness = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = proxy_harness
    try:
        spec.loader.exec_module(proxy_harness)
    finally:
        sys.modules.pop(spec.name, None)
    assert wiring.CLAUDE_SENTINEL == proxy_harness.CLAUDE_SENTINEL
    assert wiring.CODEX_SENTINEL_ACCESS == proxy_harness.CODEX_SENTINEL_ACCESS
    assert wiring.AGY_SENTINEL_API_KEY == proxy_harness.AGY_SENTINEL_API_KEY
    assert wiring.AGY_SENTINEL_ACCESS == proxy_harness.AGY_SENTINEL_ACCESS
    assert wiring.MUSE_SENTINEL == proxy_harness.MUSE_SENTINEL
    assert wiring.CURSOR_SENTINEL_ACCESS == proxy_harness.CURSOR_SENTINEL_ACCESS
    assert wiring.REFRESH_SENTINEL == proxy_harness.CURSOR_SENTINEL_REFRESH


def test_claude_mode_a_api_key_and_oauth() -> None:
    proxy = ProxySettings()
    w_key = wiring.claude(
        _lease(
            "anthropic",
            AccountKind.API_KEY,
            base_url="http://127.0.0.1:10256/proxy/anthropic",
        ),
        proxy,
    )
    _assert_safe_wiring(w_key)
    assert w_key.env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:10256/proxy/anthropic"
    assert w_key.env["ANTHROPIC_API_KEY"] == "pt-opaque-lease-token"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in w_key.env

    w_oauth = wiring.claude(
        _lease(
            "anthropic",
            AccountKind.SUBSCRIPTION,
            base_url="http://127.0.0.1:10256/proxy/anthropic",
        ),
        proxy,
    )
    _assert_safe_wiring(w_oauth)
    assert w_oauth.env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:10256/proxy/anthropic"
    assert w_oauth.env["CLAUDE_CODE_OAUTH_TOKEN"] == "pt-opaque-lease-token"
    assert "ANTHROPIC_API_KEY" not in w_oauth.env


def test_claude_mode_b_connect_uses_sentinel_and_requires_connect_proxy() -> None:
    lease = _lease("anthropic", AccountKind.SUBSCRIPTION, base_url=None)
    with pytest.raises(WiringError, match="scoped CONNECT proxy"):
        wiring.claude(lease, ProxySettings())

    proxy = ProxySettings(
        connect_url="http://agent-1:pw@172.17.0.1:10256",
        ca_file="/etc/argus/proxy-ca.pem",
    )
    w = wiring.claude(lease, proxy)
    _assert_safe_wiring(w)
    assert "ANTHROPIC_BASE_URL" not in w.env
    assert w.env["CLAUDE_CODE_OAUTH_TOKEN"] == wiring.CLAUDE_SENTINEL
    assert w.env["HTTPS_PROXY"] == proxy.connect_url
    assert w.env["SSL_CERT_FILE"] == proxy.ca_file
    assert w.env["NODE_EXTRA_CA_CERTS"] == proxy.ca_file
    assert w.env["GIT_SSL_CAINFO"] == proxy.ca_file
    assert w.env["NODE_USE_ENV_PROXY"] == "1"
    assert w.env["GIT_HTTP_PROXY_AUTHMETHOD"] == "basic"


def test_proxy_ca_keeps_public_roots_and_verification() -> None:
    """uv reads SSL_CERT_FILE as its whole trust store, so the proxy CA alone breaks
    every opaquely tunnelled host; SSL_CERT_DIR keeps the public roots. Nothing
    turns verification off."""
    on = wiring.base_env(
        ProxySettings(connect_url="http://a:b@h:1", ca_file="/etc/argus/proxy-ca.pem")
    )
    assert on["SSL_CERT_FILE"] == "/etc/argus/proxy-ca.pem"
    assert on["SSL_CERT_DIR"] == wiring.SYSTEM_CERT_DIR == "/etc/ssl/certs"
    off = wiring.base_env(ProxySettings())
    assert "SSL_CERT_DIR" not in off and "SSL_CERT_FILE" not in off
    for env in (on, off):
        assert not {
            "UV_INSECURE_HOST",
            "UV_NATIVE_TLS",
            "SSL_NO_VERIFY",
            "NODE_TLS_REJECT_UNAUTHORIZED",
            "PYTHONHTTPSVERIFY",
            "GIT_SSL_NO_VERIFY",
            "CURL_CA_BUNDLE",
            "REQUESTS_CA_BUNDLE",
        } & set(env)


def test_codex_api_key_writes_config_toml_and_chatgpt_uses_sentinel_auth_json() -> None:
    proxy = ProxySettings(
        connect_url="http://agent-1:pw@172.17.0.1:10256",
        ca_file="/etc/argus/proxy-ca.pem",
    )
    w_key = wiring.codex(
        _lease(
            "openai",
            AccountKind.API_KEY,
            base_url="http://127.0.0.1:10256/proxy/openai",
        ),
        proxy,
    )
    _assert_safe_wiring(w_key)
    assert "OPENAI_BASE_URL" not in w_key.env
    assert w_key.env["OPENAI_API_KEY"] == "pt-opaque-lease-token"
    assert w_key.env["CODEX_API_KEY"] == "pt-opaque-lease-token"
    toml = next(f for f in w_key.files if f.path.endswith("/.codex/config.toml"))
    assert toml.content == 'openai_base_url = "http://127.0.0.1:10256/proxy/openai"\n'

    with pytest.raises(WiringError, match="chatgpt_workspace_id"):
        wiring.codex(_lease("openai", AccountKind.SUBSCRIPTION), proxy)

    workspace = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    mirrored = wiring.codex(
        _lease(
            "openai",
            AccountKind.SUBSCRIPTION,
            credential={"chatgpt_workspace_id": workspace},
        ),
        proxy,
    )
    _assert_safe_wiring(mirrored)
    assert "OPENAI_API_KEY" not in mirrored.env
    auth_file = next(f for f in mirrored.files if f.path.endswith("/.codex/auth.json"))
    doc = json.loads(auth_file.content)
    assert doc["auth_mode"] == "chatgpt"
    assert doc["tokens"]["access_token"] == wiring.CODEX_SENTINEL_ACCESS
    assert doc["tokens"]["refresh_token"] == wiring.REFRESH_SENTINEL
    assert doc["tokens"]["account_id"] == workspace
    id_payload = json.loads(
        base64.urlsafe_b64decode(
            doc["tokens"]["id_token"].split(".")[1] + "=="
        ).decode()
    )
    assert id_payload["https://api.openai.com/auth"]["chatgpt_account_id"] == workspace

    with pytest.raises(WiringError, match="sentinel placeholder"):
        wiring.codex(
            _lease(
                "openai",
                AccountKind.SUBSCRIPTION,
                credential={"chatgpt_workspace_id": "argus-sentinel-account"},
            ),
            proxy,
        )

    with pytest.raises(WiringError, match="no proxy delivery"):
        wiring.codex(
            _lease("openai", AccountKind.SUBSCRIPTION, with_proxy=False), proxy
        )


def test_cursor_wiring_writes_sentinel_and_http1_without_api_key() -> None:
    proxy = ProxySettings(
        connect_url="http://agent-1:pw@172.17.0.1:10256",
        ca_file="/etc/argus/proxy-ca.pem",
    )
    w = wiring.cursor(_lease("cursor", AccountKind.SUBSCRIPTION), proxy)
    _assert_safe_wiring(w)
    assert "CURSOR_API_KEY" not in w.env
    by_path = {f.path: json.loads(f.content) for f in w.files}
    auth = by_path[f"{wiring.HOME}/.config/cursor/auth.json"]
    assert auth["accessToken"] == wiring.CURSOR_SENTINEL_ACCESS
    assert auth["refreshToken"] == wiring.REFRESH_SENTINEL
    assert (
        by_path[f"{wiring.HOME}/.cursor/cli-config.json"]["network"]["useHttp1ForAgent"]
        is True
    )
    assert (
        by_path[f"{wiring.HOME}/.config/cursor/cli-config.json"]["network"][
            "useHttp1ForAgent"
        ]
        is True
    )


def test_agy_api_key_and_oauth_wiring() -> None:
    proxy = ProxySettings(
        connect_url="http://agent-1:pw@172.17.0.1:10256",
        ca_file="/etc/argus/proxy-ca.pem",
    )
    w_key = wiring.agy(_lease("google", AccountKind.API_KEY), proxy)
    _assert_safe_wiring(w_key)
    assert w_key.env["GEMINI_API_KEY"] == wiring.AGY_SENTINEL_API_KEY
    assert w_key.env["NO_BROWSER"] == "1"
    assert w_key.files == []

    w_oauth = wiring.agy(_lease("google", AccountKind.SUBSCRIPTION), proxy)
    _assert_safe_wiring(w_oauth)
    assert "GEMINI_API_KEY" not in w_oauth.env
    assert w_oauth.env["NO_BROWSER"] == "1"
    stub_path = f"{wiring.HOME}/.gemini/antigravity-cli/antigravity-oauth-token"
    assert w_oauth.env["ARGUS_AGY_OAUTH_STUB"] == stub_path
    stub = json.loads(next(f.content for f in w_oauth.files if f.path == stub_path))
    assert stub["token"]["access_token"] == wiring.AGY_SENTINEL_ACCESS
    assert stub["token"]["refresh_token"] == wiring.AGY_SENTINEL_REFRESH


def test_muse_wiring_uses_meta_sentinel() -> None:
    proxy = ProxySettings(
        connect_url="http://agent-1:pw@172.17.0.1:10256",
        ca_file="/etc/argus/proxy-ca.pem",
    )
    w = wiring.muse(_lease("muse", AccountKind.API_KEY), proxy)
    _assert_safe_wiring(w)
    assert w.env["META_API_KEY"] == wiring.MUSE_SENTINEL


def test_opencode_supports_custom_and_local_leases() -> None:
    settings = LeaseSettings(
        base_url="http://127.0.0.1:10256/proxy/custom/lease-1/v1",
        label="openrouter",
        model="qwen/qwen3-coder",
        provider={"order": ["novita"]},
    )
    w_custom = wiring.opencode(
        _lease(
            "custom",
            base_url="http://127.0.0.1:10256/proxy/custom/lease-1/v1",
            settings=settings,
        ),
        ProxySettings(),
    )
    _assert_safe_wiring(w_custom)
    assert w_custom.env["ARGUS_ACCOUNT_API_KEY"] == "pt-opaque-lease-token"
    cfg = json.loads(w_custom.env["OPENCODE_CONFIG_CONTENT"])
    argus_provider = cfg["provider"]["argus"]
    assert argus_provider["options"]["baseURL"] == settings.base_url
    assert argus_provider["options"]["apiKey"] == "{env:ARGUS_ACCOUNT_API_KEY}"
    assert argus_provider["models"]["qwen/qwen3-coder"]["options"]["provider"] == {
        "order": ["novita"]
    }

    w_local = wiring.opencode(
        _lease(
            "local",
            with_proxy=False,
            credential={
                "base_url": "http://host.docker.internal:11434/v1",
                "model": "qwen3:32b",
            },
        ),
        ProxySettings(),
    )
    _assert_safe_wiring(w_local)
    assert w_local.env["ARGUS_ACCOUNT_API_KEY"] == wiring.LOCAL_PLACEHOLDER
    cfg_local = json.loads(w_local.env["OPENCODE_CONFIG_CONTENT"])
    assert (
        cfg_local["provider"]["argus"]["options"]["baseURL"]
        == "http://host.docker.internal:11434/v1"
    )
    assert "host.docker.internal" in w_local.env["NO_PROXY"]


def test_dsh_requires_enabled_flag_and_custom_or_local_provider() -> None:
    settings = LeaseSettings(
        base_url="http://127.0.0.1:10256/proxy/custom/lease-1/v1",
        label="openrouter",
        model="deepseek/deepseek-v3",
        provider=None,
    )
    lease = _lease(
        "custom",
        base_url="http://127.0.0.1:10256/proxy/custom/lease-1/v1",
        settings=settings,
    )
    with pytest.raises(WiringError, match="dsh_disabled") as exc_info:
        wiring.dsh(lease, ProxySettings(dsh_enabled=False))
    assert exc_info.value.reason == "runtime_switch_failed"

    w = wiring.dsh(lease, ProxySettings(dsh_enabled=True))
    _assert_safe_wiring(w)
    assert w.env["ARGUS_DSH_ENABLED"] == "true"
    assert w.env["ARGUS_ACCOUNT_API_KEY"] == "pt-opaque-lease-token"

    with pytest.raises(WiringError, match="dsh_unsupported_provider"):
        wiring.dsh(
            _lease("anthropic", base_url="http://proxy/anthropic"),
            ProxySettings(dsh_enabled=True),
        )


def test_local_refuses_secret_like_auth_token_and_non_proxy_cloud_lease_refuses() -> (
    None
):
    with pytest.raises(WiringError, match="placeholder"):
        wiring.local(
            _lease(
                "local",
                with_proxy=False,
                credential={
                    "base_url": "http://127.0.0.1:11434",
                    "auth_token": "sk-real-key",
                },
            ),
            ProxySettings(),
        )
    for provider in ("anthropic", "openai", "custom", "cursor", "google", "muse"):
        with pytest.raises(WiringError, match="no proxy delivery"):
            fn = {
                "anthropic": wiring.claude,
                "openai": wiring.codex,
                "custom": wiring.custom_account_env,
                "cursor": wiring.cursor,
                "google": wiring.agy,
                "muse": wiring.muse,
            }[provider]
            fn(
                _lease(provider, with_proxy=False),
                ProxySettings(connect_url="http://proxy:10256"),
            )


def test_check_env_rejects_non_opaque_credential_var_and_forbidden_values() -> None:
    with pytest.raises(SpecError):
        check_env({"ANTHROPIC_API_KEY": "sk-ant-real"}, (), {"pt-1"})
    with pytest.raises(SpecError):
        check_env({"SOME_VAR": "argus-agent-secret"}, FORBIDDEN_VALUES, {"pt-1"})
    with pytest.raises(SpecError):
        check_env({"ARGUS_AGENT_TOKEN": "pt-1"}, (), {"pt-1"})


def test_codex_auth_json_last_refresh_is_fresh_and_cursor_api_key_wires_sentinels() -> (
    None
):
    from datetime import UTC, datetime

    ws = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    fixed = datetime(2026, 12, 9, 18, 30, 0, tzinfo=UTC)
    auth = json.loads(wiring.codex_auth_json(now=fixed, chatgpt_workspace_id=ws))
    assert auth["last_refresh"] == fixed.isoformat()
    default_auth = json.loads(wiring.codex_auth_json(chatgpt_workspace_id=ws))
    parsed = datetime.fromisoformat(default_auth["last_refresh"])
    assert parsed >= fixed and parsed.tzinfo is not None

    proxy = ProxySettings(
        connect_url="http://agent-1:pw@172.17.0.1:10256",
        ca_file="/etc/argus/proxy-ca.pem",
    )
    keyed = wiring.cursor(_lease("cursor", AccountKind.API_KEY), proxy)
    login = wiring.cursor(_lease("cursor", AccountKind.SUBSCRIPTION), proxy)
    assert keyed == login
    assert "CURSOR_API_KEY" not in keyed.env


def test_uv_keeps_its_cache_in_the_task_home_and_never_downloads() -> None:
    """The image pins UV_PYTHON_INSTALL_DIR to its read-only root; a uv call that
    reached an install there failed with EROFS. Reproduced on v0.42.0:
    `uv python install 3.12` -> "Could not create temporary file ... Read-only file
    system" at /home/node/.local/share/uv/python."""
    env = wiring.base_env(ProxySettings(None, None, False))
    assert env["UV_CACHE_DIR"] == f"{wiring.HOME}/.cache/uv"
    assert env["UV_PYTHON_DOWNLOADS"] == "never"
    assert "UV_PYTHON_INSTALL_DIR" not in env  # the image's offline discovery stays
