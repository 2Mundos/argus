"""What each engine gets in its exec env and home: the opaque proxy token and the
sentinels the Credential Proxy design (2d) recorded, never a raw credential.

Mode A points the engine at a proxy base URL and gives it the lease token where
the key would go. Mode B gives it a sentinel credential and sends its HTTPS
through the scoped CONNECT proxy, which swaps the real value on the wire. The
values are mirrored from `packages/worker-tools/security/proxy_harness.py`
(a test compares them to it).
"""

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import cast

from argus_core.accounts import AccountKind, AccountLease
from argus_core.codex_auth import (
    CodexAuthError,
    patch_id_token_workspace,
    validate_chatgpt_workspace_id,
)

# Where the worker mounts the credential proxy's public CA inside every task container.
CA_CONTAINER_PATH = "/etc/argus/proxy-ca.pem"
# The image's shim for the harness's command shells (agent-resource-hygiene spec 3.3).
SHELL_SHIM = "/usr/local/lib/argus/argus-oom-priority.sh"
# The image's hashed public roots. `SSL_CERT_FILE` holds only the proxy CA, and uv
# (rustls) treats that file as its whole trust store, so a host the proxy tunnels
# opaquely (a package index) fails with `UnknownIssuer`. This directory is read in
# addition to the file; OpenSSL clients already read it by default.
SYSTEM_CERT_DIR = "/etc/ssl/certs"
HOME = "/tmp/argus-home"  # noqa: S108 - a container tmpfs path
# Where the attempt's disk-backed scratch is mounted. Below /tmp, so an engine sandbox
# that lets a command write /tmp (Codex `workspace-write`) covers it unchanged.
SCRATCH = "/tmp/argus-scratch"  # noqa: S108 - a container path
SCRATCH_ENV = {
    "TMPDIR": f"{SCRATCH}/tmp",  # noqa: S108 - a container path
    "XDG_CACHE_HOME": f"{SCRATCH}/cache",
    "UV_CACHE_DIR": f"{SCRATCH}/cache/uv",
    "npm_config_cache": f"{SCRATCH}/cache/npm",
    # pnpm keeps its packages under XDG_DATA_HOME by default, so in HOME.
    "npm_config_store_dir": f"{SCRATCH}/cache/pnpm-store",
}

CLAUDE_SENTINEL = "sk-ant-oat01-ARGUS-SENTINEL-not-a-credential"
CODEX_SENTINEL_ACCESS = "ARGUS-CODEX-SENTINEL-not-a-credential"
REFRESH_SENTINEL = "onecli-managed-refresh-not-a-credential"
AGY_SENTINEL_API_KEY = "AIzaSyARGUS_ONECLI_SENTINEL_not_a_credential_00000"
AGY_SENTINEL_ACCESS = "ya29.ARGUS_ONECLI_SENTINEL_not_a_credential"
AGY_SENTINEL_REFRESH = "1//onecli-managed-refresh-not-a-credential"
MUSE_SENTINEL = "ARGUS-MUSE-SENTINEL-not-a-credential"
GIT_SENTINEL = "ARGUS-GIT-SENTINEL-not-a-credential"
LOCAL_PLACEHOLDER = "argus-local-harness"
CUSTOM_PLACEHOLDER = "argus-custom-harness"


class WiringError(ValueError):
    """The lease cannot be delivered to this engine; the attempt fails with this text
    and `reason` (`worker_env` by default, `runtime_switch_failed` for a route the
    worker does not serve)."""

    def __init__(self, text: str, reason: str = "worker_env") -> None:
        super().__init__(text)
        self.reason = reason


@dataclass(frozen=True)
class ProxySettings:
    """Per-attempt proxy facts: the agent's CONNECT URL (`lease.proxy.connect_url`, which
    carries its CONNECT password and never reaches a log) and the in-container path
    of the mounted CA."""

    connect_url: str | None = None
    ca_file: str | None = None
    dsh_enabled: bool = False
    # Where this attempt's temporary files and package caches live, when not in HOME.
    storage_env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class File:
    path: str
    content: str
    mode: str = "600"


@dataclass
class Wiring:
    env: dict[str, str] = field(default_factory=dict)
    files: list[File] = field(default_factory=list)
    # Values a credential-named variable may carry: the lease token and sentinels.
    opaque: set[str] = field(default_factory=set)

    def merge(self, other: "Wiring") -> None:
        self.env |= other.env
        self.files += other.files
        self.opaque |= other.opaque


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unsigned_jwt(claims: dict[str, object]) -> str:
    """A `none`-alg JWT: the shape CLIs parse, signed by nobody."""
    head = _b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    return f"{head}.{_b64url(json.dumps(claims).encode())}.sentinel"


CURSOR_SENTINEL_ACCESS = unsigned_jwt(
    {"sub": "argus-sentinel", "exp": 4102444800, "type": "session"}
)


def base_env(proxy: ProxySettings, home: str = HOME) -> dict[str, str]:
    env = {
        "HOME": home,
        "USER": "node",
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "CI": "1",
        "XDG_CONFIG_HOME": f"{home}/.config",
        "XDG_CACHE_HOME": f"{home}/.cache",
        "XDG_DATA_HOME": f"{home}/.local/share",
        "XDG_STATE_HOME": f"{home}/.local/state",
        "TMPDIR": f"{home}/tmp",  # noqa: S108 - container tmpfs
        # The image pins UV_PYTHON_INSTALL_DIR to its read-only root so `uv python find`
        # works offline. Any uv call that falls through to an install there fails with
        # EROFS; never download, and keep uv's cache in the task-scoped home.
        "UV_CACHE_DIR": f"{home}/.cache/uv",
        "UV_PYTHON_DOWNLOADS": "never",
        "NODE_USE_ENV_PROXY": "1",
        "GIT_HTTP_PROXY_AUTHMETHOD": "basic",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    if proxy.ca_file:
        env |= {
            "SSL_CERT_FILE": proxy.ca_file,
            "NODE_EXTRA_CA_CERTS": proxy.ca_file,
            "GIT_SSL_CAINFO": proxy.ca_file,
            "SSL_CERT_DIR": SYSTEM_CERT_DIR,
        }
    if proxy.connect_url:
        env |= {"HTTPS_PROXY": proxy.connect_url, "https_proxy": proxy.connect_url}
    return env | dict(proxy.storage_env)


def _delivery(lease: AccountLease) -> tuple[str, str | None]:
    """The proxy token and base URL of a lease, or a refusal: a credential that is
    not behind the proxy never reaches the container."""
    if lease.proxy is None:
        raise WiringError(
            f"the {lease.provider} lease has no proxy delivery; "
            "the native worker never holds a raw credential"
        )
    return lease.proxy.token, lease.proxy.base_url


def _need_connect(proxy: ProxySettings, what: str) -> None:
    if not proxy.connect_url:
        raise WiringError(
            f"{what} needs the scoped CONNECT proxy; the claim delivered no connect_url"
        )


def claude(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    token, base = _delivery(lease)
    w = Wiring(env=base_env(proxy))
    if base:
        name = (
            "ANTHROPIC_API_KEY"
            if lease.kind == AccountKind.API_KEY
            else "CLAUDE_CODE_OAUTH_TOKEN"
        )
        w.env |= {"ANTHROPIC_BASE_URL": base, name: token}
        w.opaque.add(token)
    else:
        _need_connect(proxy, "a Claude login lease")
        w.env["CLAUDE_CODE_OAUTH_TOKEN"] = CLAUDE_SENTINEL
        w.opaque.add(CLAUDE_SENTINEL)
    return w


def codex_auth_json(now: datetime | None = None, *, chatgpt_workspace_id: str) -> str:
    """A ChatGPT-login `auth.json` holding only sentinels for the given workspace.

    The stub id_token claim is patched from a template so `account_id` and
    `chatgpt_account_id` always match (Codex routing discovery)."""
    workspace = validate_chatgpt_workspace_id(chatgpt_workspace_id)
    template_claims = {
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "argus-sentinel-account",
            "chatgpt_plan_type": "plus",
        },
        "email": "sentinel@argus.invalid",
        "exp": 4102444800,
    }
    id_token = patch_id_token_workspace(
        unsigned_jwt(cast(dict[str, object], template_claims)), workspace
    )
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": id_token,
                "access_token": CODEX_SENTINEL_ACCESS,
                "refresh_token": REFRESH_SENTINEL,
                "account_id": workspace,
            },
            "last_refresh": (now or datetime.now(UTC)).isoformat(),
        }
    )


def codex(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    w = Wiring(env=base_env(proxy))
    if lease.kind == AccountKind.SUBSCRIPTION:
        _delivery(lease)
        _need_connect(proxy, "a ChatGPT login lease")
        wid = lease.credential.get("chatgpt_workspace_id") if lease.credential else None
        if not isinstance(wid, str) or not wid.strip():
            raise WiringError(
                "the ChatGPT lease has no chatgpt_workspace_id for Codex routing"
            )
        try:
            workspace = validate_chatgpt_workspace_id(wid)
        except CodexAuthError as exc:
            raise WiringError(str(exc)) from exc
        w.files.append(
            File(
                f"{HOME}/.codex/auth.json",
                codex_auth_json(chatgpt_workspace_id=workspace),
            )
        )
        return w
    token, base = _delivery(lease)
    if not base:
        raise WiringError("the OpenAI lease has no proxy base URL")
    # Codex ignores OPENAI_BASE_URL: the base lives in config.toml.
    w.env |= {"OPENAI_API_KEY": token, "CODEX_API_KEY": token}
    w.files.append(
        File(f"{HOME}/.codex/config.toml", f'openai_base_url = "{_toml(base)}"\n')
    )
    w.opaque.add(token)
    return w


def _toml(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def cursor(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    _need_connect(proxy, "a Cursor lease")
    _delivery(lease)
    # An `api_key` account wires like a login: the proxy exchanges the key.
    auth = {"accessToken": CURSOR_SENTINEL_ACCESS, "refreshToken": REFRESH_SENTINEL}
    cfg = json.dumps({"version": 1, "network": {"useHttp1ForAgent": True}})
    return Wiring(
        env=base_env(proxy),
        files=[
            File(f"{HOME}/.config/cursor/auth.json", json.dumps(auth)),
            File(f"{HOME}/.config/cursor/cli-config.json", cfg),
            File(f"{HOME}/.cursor/cli-config.json", cfg),
        ],
    )


def agy(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    _need_connect(proxy, "a Google lease")
    _delivery(lease)
    w = Wiring(env=base_env(proxy) | {"NO_BROWSER": "1"})
    if lease.kind == AccountKind.API_KEY:
        w.env["GEMINI_API_KEY"] = AGY_SENTINEL_API_KEY
        w.opaque.add(AGY_SENTINEL_API_KEY)
        return w
    stub = {
        "token": {
            "access_token": AGY_SENTINEL_ACCESS,
            "token_type": "Bearer",
            "refresh_token": AGY_SENTINEL_REFRESH,
            "expiry": "2099-01-01T00:00:00Z",
            "expires_in": 3600,
        },
        "auth_method": "consumer",
    }
    stub_path = f"{HOME}/.gemini/antigravity-cli/antigravity-oauth-token"
    w.files.append(File(stub_path, json.dumps(stub)))
    w.env["ARGUS_AGY_OAUTH_STUB"] = stub_path
    w.opaque.add(stub_path)
    return w


def muse(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    _need_connect(proxy, "a Muse lease")
    _delivery(lease)
    w = Wiring(env=base_env(proxy) | {"META_API_KEY": MUSE_SENTINEL})
    w.opaque.add(MUSE_SENTINEL)
    return w


def custom_account_env(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    """A custom account for an OpenAI-compatible executor (opencode, dsh): the
    account's non-secret settings and the lease token in `ARGUS_ACCOUNT_API_KEY`."""
    token, base = _delivery(lease)
    settings = lease.settings
    if settings is None or not base:
        raise WiringError(
            "a custom executor needs its own lease settings and proxy route"
        )
    w = Wiring(env=base_env(proxy))
    w.env["ARGUS_ACCOUNT_API_KEY"] = token
    w.env["ARGUS_ACCOUNT_SETTINGS"] = json.dumps(
        {
            "base_url": base,
            "label": settings.label,
            "model": settings.model,
            "provider": settings.provider,
        }
    )
    w.opaque.add(token)
    return w


def opencode(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    if lease.provider == "local":
        w = local(lease, proxy)
        cred = lease.credential or {}
        base = str(
            cred.get("base_url")
            or (lease.settings.base_url if lease.settings else "")
            or ""
        )
        model = (
            (lease.settings.model if lease.settings else None)
            or (cred.get("model") if isinstance(cred.get("model"), str) else None)
            or "default"
        )
        model_entry: dict[str, object] = {"name": model}
    else:
        w = custom_account_env(lease, proxy)
        base = (lease.proxy.base_url if lease.proxy else None) or ""
        model = (lease.settings.model if lease.settings else None) or "default"
        provider_block = lease.settings.provider if lease.settings else None
        model_entry = (
            {"name": model, "options": {"provider": provider_block}}
            if provider_block
            else {"name": model}
        )
    config = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "argus": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "argus",
                "options": {"baseURL": base, "apiKey": "{env:ARGUS_ACCOUNT_API_KEY}"},
                "models": {model: model_entry},
            }
        },
    }
    w.env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    return w


def dsh(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    if not proxy.dsh_enabled:
        raise WiringError(
            "dsh_disabled: the dsh executor runs only with ARGUS_DSH_ENABLED=true",
            "runtime_switch_failed",
        )
    if lease.provider not in ("custom", "local"):
        raise WiringError(
            f"dsh_unsupported_provider: dsh requires custom or local, not {lease.provider}",
            "runtime_switch_failed",
        )
    w = (
        custom_account_env(lease, proxy)
        if lease.provider == "custom"
        else local(lease, proxy)
    )
    w.env["ARGUS_DSH_ENABLED"] = "true"
    return w


_PLACEHOLDER = re.compile(r"[A-Za-z0-9._-]{1,64}")
_DEFAULT_CONTEXT = 32768


def _local_context_env(tokens: object) -> dict[str, str]:
    """Claude Code's window knobs for a small local model (local-harness spec)."""
    ok = (
        isinstance(tokens, int)
        and not isinstance(tokens, bool)
        and 4096 <= tokens <= 4_000_000
    )
    window = tokens if ok else _DEFAULT_CONTEXT
    assert isinstance(window, int)
    return {
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(window),
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(int(window * 0.7)),
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(min(8192, window // 8)),
        "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS": "4000",
        "BASH_MAX_OUTPUT_LENGTH": "8000",
    }


def local(lease: AccountLease, proxy: ProxySettings) -> Wiring:
    """A local model account: a base URL and a placeholder token, no secret."""
    cred = lease.credential or {}
    base = cred.get("base_url") or (lease.settings.base_url if lease.settings else None)
    if not isinstance(base, str) or not base:
        raise WiringError("a local lease has no base_url")
    token = cred.get("auth_token") if isinstance(cred.get("auth_token"), str) else None
    token = token or LOCAL_PLACEHOLDER
    if not _PLACEHOLDER.fullmatch(token) or token.startswith("sk-"):
        raise WiringError(
            "a local auth_token must be a short placeholder, never a credential"
        )
    model = cred.get("model") or (lease.settings.model if lease.settings else None)
    w = Wiring(env=base_env(proxy) | _local_context_env(cred.get("context_tokens")))
    no_proxy = "127.0.0.1,localhost,::1,host.docker.internal"
    w.env |= {
        "ANTHROPIC_BASE_URL": base,
        "ANTHROPIC_AUTH_TOKEN": token,
        "ARGUS_ALLOWED_ANTHROPIC_BASE_URL": base,
        "ARGUS_ACCOUNT_API_KEY": token,
        "ARGUS_LOCAL_HARNESS": "1",
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
        "ARGUS_ACCOUNT_SETTINGS": json.dumps(
            {
                "base_url": base,
                "label": "local",
                "model": model if isinstance(model, str) else None,
                "provider": None,
            }
        ),
    }
    if isinstance(model, str) and model.strip():
        w.env["ANTHROPIC_MODEL"] = model.strip()
    w.opaque.add(token)
    return w
