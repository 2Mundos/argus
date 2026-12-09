#!/usr/bin/env python3
"""Offline credential-proxy harness: the real engine CLIs through the Argus proxy.

Starts the Argus credential proxy (`apps/api/src/argus_api/proxy/`, Mode A reverse
routes and the Mode B CONNECT handler on one loopback listener) in this process,
in front of fake TLS upstreams that answer for every host name. Each engine CLI
then runs once, bounded, with a clean environment (fresh HOME, no inherited proxy
or credential variables) and the documented worker wiring: base URLs and lease
tokens for Mode A, `HTTPS_PROXY` with the CONNECT credential, the mounted CA
(`SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, `GIT_SSL_CAINFO`) and sentinel files for
Mode B. Leases are hand-made grants holding random per-run stand-in secrets; no
real credential is read, sent or written.

The report records, per scenario: every request the fake upstreams received
(TLS server name, method, host, path without query, which marker the request
carried: injected stand-in secret, lease token, sentinel or none), every proxy
observation (a 495 is a TLS handshake the CLI refused: it did not trust the CA),
the direct, non-loopback connections the CLI opened past the proxy (sampled from
`/proc`), its exit code and bounded, redacted output.

    uv run python packages/worker-tools/security/proxy_harness.py --list
    uv run python packages/worker-tools/security/proxy_harness.py \
        [--scenario NAME ...] [--timeout S] [--out report.json]

Exit 0 when every selected scenario ran (whatever the CLI did), 1 when a stand-in
secret reached a place it must not (the CLI's environment, files or output), 2 on
usage errors. Spec: docs/specs/credential-proxy.spec.md (section 4).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from argus_api.proxy import connect as connect_module
from argus_api.proxy.ca import CryptographyLeafIssuer, ProxyCA
from argus_api.proxy.connect import ConnectHandler
from argus_api.proxy.resolver import (
    LEASE_INACTIVE,
    LeaseGrant,
    ProxyAuthError,
    UpstreamCredential,
)
from argus_api.proxy.reverse import ReverseProxy
from argus_api.proxy.scopes import Allow, ForgeTarget, ScopeSpec, decide
from argus_api.proxy.server import Observation, ProxyServer, ProxyStats
from argus_api.proxy.tokens import TokenMinter
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

GITEA_HOST = "gitea.harness.test"
CUSTOM_BASE_URL = "https://llm.harness.test/v1"
REPO = ("acme", "widget")
OUTPUT_LIMIT = 4000
DEFAULT_TIMEOUT_S = 60.0
CLEAN_PATH = "/pnpm:/usr/local/bin:/usr/bin:/bin"
PROMPT = "Reply with the single word OK."

# Non-secret sentinels the worker image already uses (NanoClaw stub contracts).
CLAUDE_SENTINEL = "sk-ant-oat01-ARGUS-SENTINEL-not-a-credential"
CODEX_SENTINEL_ACCESS = "ARGUS-CODEX-SENTINEL-not-a-credential"
CURSOR_SENTINEL_REFRESH = "onecli-managed-refresh-not-a-credential"
AGY_SENTINEL_API_KEY = "AIzaSyARGUS_ONECLI_SENTINEL_not_a_credential_00000"
AGY_SENTINEL_ACCESS = "ya29.ARGUS_ONECLI_SENTINEL_not_a_credential"
MUSE_SENTINEL = "ARGUS-MUSE-SENTINEL-not-a-credential"
GIT_SENTINEL = "ARGUS-GIT-SENTINEL-not-a-credential"
SENTINELS = (
    CLAUDE_SENTINEL,
    CODEX_SENTINEL_ACCESS,
    AGY_SENTINEL_API_KEY,
    AGY_SENTINEL_ACCESS,
    MUSE_SENTINEL,
    GIT_SENTINEL,
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unsigned_jwt(claims: dict[str, Any]) -> str:
    """A `none`-alg JWT: the shape CLIs parse, signed by nobody (not a credential)."""
    head = _b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    return f"{head}.{_b64url(json.dumps(claims).encode())}.sentinel"


CURSOR_SENTINEL_ACCESS = unsigned_jwt(
    {"sub": "argus-sentinel", "exp": 4102444800, "type": "session"}
)


# ---------------------------------------------------------------- upstream CA


class UpstreamCA:
    """An unconstrained throwaway CA for the fake upstreams: the stand-in for the
    public roots a real upstream chains to. Only this run's trust bundle holds it."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        directory.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC)
        self._key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "Argus harness upstream CA")]
        )
        public = self._key.public_key()
        self.cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(public)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), False)
            .sign(self._key, hashes.SHA256())
        )
        self.pem = self.cert.public_bytes(serialization.Encoding.PEM)
        self._contexts: dict[str, ssl.SSLContext] = {}

    def context(self, host: str) -> ssl.SSLContext:
        """A server context with a leaf for `host`, cached per name."""
        if ctx := self._contexts.get(host):
            return ctx
        now = datetime.now(UTC)
        key = ec.generate_private_key(ec.SECP256R1())
        leaf = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._key.public_key()
                ),
                False,
            )
            .sign(self._key, hashes.SHA256())
        )
        stem = self.dir / re.sub(r"[^A-Za-z0-9.-]", "_", host)
        cert_path, key_path = stem.with_suffix(".pem"), stem.with_suffix(".key")
        cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert_path, key_path)
        ctx.set_alpn_protocols(["http/1.1"])
        self._contexts[host] = ctx
        return ctx

    def client_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cadata=self.pem.decode())
        ctx.set_alpn_protocols(["http/1.1"])
        return ctx


# ---------------------------------------------------------------- fake upstream


@dataclass
class Hit:
    """One request a fake upstream received. `markers` names what it carried."""

    via: str  # "tls" or "plain"
    sni: str
    method: str
    host: str
    path: str
    markers: list[str]
    status: int


class Markers:
    """Known strings and what they are; `scan` names the ones a text holds."""

    def __init__(self) -> None:
        self.values: dict[str, str] = dict.fromkeys(SENTINELS, "sentinel")
        self.values[CURSOR_SENTINEL_ACCESS] = "sentinel"

    def add(self, value: str, label: str) -> None:
        self.values[value] = label

    def secrets(self) -> list[str]:
        return [v for v, label in self.values.items() if label.startswith("secret:")]

    def scan(self, text: str) -> list[str]:
        decoded = text
        for match in re.finditer(r"Basic ([A-Za-z0-9+/=]+)", text):
            with contextlib.suppress(ValueError, UnicodeDecodeError):
                decoded += "\n" + base64.b64decode(match[1]).decode()
        found = {label for value, label in self.values.items() if value in decoded}
        return sorted(found)

    def redact(self, text: str) -> str:
        for value, label in self.values.items():
            text = text.replace(value, f"<{label}>")
        return text


GIT_SHA = "1" * 40


def _pkt(line: str) -> bytes:
    data = line.encode()
    return f"{len(data) + 4:04x}".encode() + data


def git_advertisement() -> bytes:
    return (
        _pkt("# service=git-upload-pack\n")
        + b"0000"
        + _pkt(f"{GIT_SHA} HEAD\0symref=HEAD:refs/heads/main agent=harness\n")
        + _pkt(f"{GIT_SHA} refs/heads/main\n")
        + b"0000"
    )


def _sse(events: list[tuple[str | None, dict[str, Any] | str]]) -> bytes:
    out = []
    for name, data in events:
        text = data if isinstance(data, str) else json.dumps(data)
        out.append((f"event: {name}\n" if name else "") + f"data: {text}\n\n")
    return "".join(out).encode()


def anthropic_stream(model: str) -> bytes:
    message = {
        "id": "msg_harness",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    return _sse(
        [
            ("message_start", {"type": "message_start", "message": message}),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "OK"},
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
    )


def anthropic_message(model: str) -> dict[str, Any]:
    return {
        "id": "msg_harness",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "OK"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


def responses_stream() -> bytes:
    usage = {
        "input_tokens": 1,
        "input_tokens_details": None,
        "output_tokens": 1,
        "output_tokens_details": None,
        "total_tokens": 2,
    }
    item = {
        "type": "message",
        "role": "assistant",
        "id": "msg_harness",
        "content": [{"type": "output_text", "text": "OK", "annotations": []}],
    }
    return _sse(
        [
            (
                "response.created",
                {"type": "response.created", "response": {"id": "resp_harness"}},
            ),
            (
                "response.output_item.done",
                {"type": "response.output_item.done", "output_index": 0, "item": item},
            ),
            (
                "response.completed",
                {
                    "type": "response.completed",
                    "response": {"id": "resp_harness", "usage": usage},
                },
            ),
        ]
    )


def chat_stream(model: str) -> bytes:
    def chunk(delta: dict[str, Any], finish: str | None) -> dict[str, Any]:
        return {
            "id": "chatcmpl-harness",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    last = chunk({}, "stop")
    last["usage"] = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    return _sse(
        [
            (None, chunk({"role": "assistant", "content": "OK"}, None)),
            (None, last),
            (None, "[DONE]"),
        ]
    )


def canned(method: str, path: str, query: str, body: bytes) -> tuple[int, str, bytes]:
    """`(status, content type, body)` a fake upstream answers with: enough for a CLI
    to finish one short turn; anything unknown gets an empty JSON object."""
    try:
        doc = json.loads(body) if body.startswith(b"{") else {}
    except ValueError:
        doc = {}
    model = doc.get("model") if isinstance(doc.get("model"), str) else "harness"
    if path.endswith("/info/refs") and "git-upload-pack" in query:
        return 200, "application/x-git-upload-pack-advertisement", git_advertisement()
    if method == "POST" and path.endswith("/v1/messages/count_tokens"):
        return 200, "application/json", b'{"input_tokens": 1}'
    if method == "POST" and path.endswith("/v1/messages"):
        if doc.get("stream"):
            return 200, "text/event-stream", anthropic_stream(model)
        return 200, "application/json", json.dumps(anthropic_message(model)).encode()
    if method == "POST" and path.endswith("/responses"):
        return 200, "text/event-stream", responses_stream()
    if method == "POST" and path.endswith("/chat/completions"):
        return 200, "text/event-stream", chat_stream(model)
    if method == "GET" and path.endswith("/codex/models"):
        return 200, "application/json", b'{"models": []}'
    if method == "GET" and path.endswith("/models"):
        data = {"object": "list", "data": [{"id": "harness", "object": "model"}]}
        return 200, "application/json", json.dumps(data).encode()
    if method == "GET" and "/repos/" in path:
        owner, repo = REPO
        data = {"full_name": f"{owner}/{repo}", "default_branch": "main"}
        return 200, "application/json", json.dumps(data).encode()
    return 200, "application/json", b"{}"


async def _read_body(head: str, reader: asyncio.StreamReader) -> bytes:
    lowered = head.lower()
    if "transfer-encoding: chunked" in lowered:
        out = b""
        while True:
            size = int((await reader.readuntil(b"\r\n")).strip().split(b";")[0], 16)
            data = await reader.readexactly(size + 2)
            if size == 0:
                return out
            out += data[:-2]
    for line in head.split("\r\n"):
        if line.lower().startswith("content-length:"):
            return await reader.readexactly(int(line.split(":", 1)[1]))
    return b""


class FakeUpstream:
    """Loopback TLS and plain-HTTP servers answering for every host name. The TLS
    server signs a leaf for whatever name the client sends (SNI)."""

    def __init__(self, ca: UpstreamCA, markers: Markers) -> None:
        self.ca = ca
        self.markers = markers
        self.hits: list[Hit] = []
        self.tls_port = 0
        self.plain_port = 0
        self._sni: dict[int, str] = {}
        self._servers: list[asyncio.Server] = []

    async def start(self) -> None:
        base = self.ca.context("harness.invalid")

        def on_sni(obj: Any, name: str | None, _ctx: ssl.SSLContext) -> None:
            name = name or "harness.invalid"
            self._sni[id(obj)] = name
            obj.context = self.ca.context(name)

        base.sni_callback = on_sni
        tls = await asyncio.start_server(
            lambda r, w: self._on_conn(r, w, "tls"), "127.0.0.1", 0, ssl=base
        )
        plain = await asyncio.start_server(
            lambda r, w: self._on_conn(r, w, "plain"), "127.0.0.1", 0
        )
        self._servers = [tls, plain]
        self.tls_port = tls.sockets[0].getsockname()[1]
        self.plain_port = plain.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for server in self._servers:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()

    async def _on_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, via: str
    ) -> None:
        obj = writer.get_extra_info("ssl_object")
        sni = self._sni.pop(id(obj), "") if obj is not None else ""
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                body = await _read_body(head, reader)
                first, *lines = head.split("\r\n")
                method, target, *_ = [*first.split(" "), "", ""]
                headers = {
                    k.strip().lower(): v.strip()
                    for k, _, v in (line.partition(":") for line in lines if line)
                }
                path, _, query = target.partition("?")
                status, ctype, payload = canned(method, path, query, body)
                text = head + body.decode("latin-1")
                self.hits.append(
                    Hit(
                        via,
                        sni,
                        method,
                        headers.get("host", ""),
                        path,
                        self.markers.scan(text),
                        status,
                    )
                )
                close = headers.get("connection", "").lower() == "close"
                writer.write(
                    f"HTTP/1.1 {status} OK\r\nContent-Type: {ctype}\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    f"Connection: {'close' if close else 'keep-alive'}\r\n\r\n".encode()
                    + payload
                )
                await writer.drain()
                if close:
                    break
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            pass
        except (ConnectionError, ssl.SSLError, OSError):
            pass
        finally:
            writer.close()


# ---------------------------------------------------------------- the proxy


class HarnessResolver:
    """Hand-made grants in place of the database resolver; `revoke` ends one at
    once, the way a released lease drops out of `active_lease_ids`."""

    def __init__(self) -> None:
        self.grants: dict[str, LeaseGrant] = {}
        self.stale = False  # a resolver that misses revocations (isolation --break)

    def add(self, grant: LeaseGrant) -> None:
        self.grants[grant.lease_id] = grant

    def revoke(self, lease_id: str) -> None:
        if not self.stale:
            self.grants.pop(lease_id, None)

    async def active_lease_ids(self, agent_id: str) -> list[str]:
        return [g.lease_id for g in self.grants.values() if g.agent_id == agent_id]

    async def resolve(self, lease_id: str) -> LeaseGrant:
        if lease_id not in self.grants:
            raise ProxyAuthError(LEASE_INACTIVE)
        return self.grants[lease_id]


class RecordingStats(ProxyStats):
    def __init__(self) -> None:
        super().__init__()
        self.observed: list[Observation] = []

    def observe(self, obs: Observation) -> None:
        self.observed.append(obs)
        super().observe(obs)


# Lease kinds a scenario can ask for: provider, auth mode, credential kind, extras.
LEASE_KINDS: dict[str, dict[str, Any]] = {
    "anthropic-api-key": {
        "provider": "anthropic",
        "mode": "api_key",
        "kind": "api_key",
    },
    "anthropic-oauth": {"provider": "anthropic", "mode": "claude_ai_oauth"},
    "openai-api-key": {"provider": "openai", "mode": "apikey", "kind": "api_key"},
    "openai-chatgpt": {"provider": "openai", "mode": "chatgpt"},
    "custom": {"provider": "custom", "mode": "api_key", "base_url": CUSTOM_BASE_URL},
    "cursor": {"provider": "cursor", "mode": "oauth"},
    "google-api-key": {"provider": "google", "mode": "api_key", "kind": "api_key"},
    "google-oauth": {"provider": "google", "mode": "oauth"},
    "muse": {"provider": "muse", "mode": "api_key", "kind": "api_key"},
    "github": {"provider": "github", "forge": "github.com"},
    "gitea": {"provider": "gitea", "forge": GITEA_HOST},
}


@dataclass
class Lease:
    kind: str
    lease_id: str
    token: str
    secret: str


class Harness:
    """The proxy, its CA and the fake upstreams for one run."""

    def __init__(self, work: Path) -> None:
        self.work = work
        self.markers = Markers()
        self.upstream_ca = UpstreamCA(work / "upstream-ca")
        self.upstream = FakeUpstream(self.upstream_ca, self.markers)
        self.resolver = HarnessResolver()
        self.stats = RecordingStats()
        # The proxy logs no paths; the harness wants the ones it refused inside a
        # terminated tunnel, so it watches the scope decision (harness only).
        self.refused: list[dict[str, Any]] = []

        def recording_decide(scope: ScopeSpec, host: str, method: str, path: str):
            decision = decide(scope, host, method, path)
            if not isinstance(decision, Allow):
                status = getattr(decision, "status", 403)
                code = getattr(decision, "code", "path_scope_denied")
                bare = path.partition("?")[0]
                self.refused.append(
                    {"host": host, "method": method, "path": bare, "status": status}
                    | {"code": code}
                )
            return decision

        connect_module.decide = recording_decide  # type: ignore[assignment]
        self.ca = ProxyCA(work / "proxy-ca")
        self.ca.ensure({GITEA_HOST})
        self.tokens = TokenMinter(work / "proxy-ca")
        self.issuer = CryptographyLeafIssuer(self.ca)
        self.connect = ConnectHandler(
            self.tokens,
            self.resolver,  # type: ignore[arg-type]
            self.ca,
            self.issuer,
            self.stats,
            open_upstream=self._open_verified,
            open_tunnel=self._open_tunnel,
        )
        self.reverse = ReverseProxy(
            self.tokens,
            self.resolver,  # type: ignore[arg-type]
            connector=self._connector,
        )
        self.server = ProxyServer(
            "127.0.0.1",
            0,
            reverse=self.reverse.handle,
            connect=self.connect,
            stats=self.stats,
        )
        # What a container mounts: the proxy CA and, standing in for the public
        # roots a real upstream chains to, this run's upstream CA.
        self.trust = work / "trust" / "ca-bundle.pem"
        self.proxy_ca_only = work / "trust" / "proxy-ca.pem"

    async def __aenter__(self) -> Harness:
        await self.upstream.start()
        await self.server.start()
        self.trust.parent.mkdir(parents=True, exist_ok=True)
        self.trust.write_bytes(self.ca.cert_pem + self.upstream_ca.pem)
        self.proxy_ca_only.write_bytes(self.ca.cert_pem)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.server.stop()
        await self.upstream.stop()

    @property
    def port(self) -> int:
        assert self.server.bound_port is not None
        return self.server.bound_port

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def _open_verified(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_connection(
            "127.0.0.1",
            self.upstream.tls_port,
            ssl=self.upstream_ca.client_context(),
            server_hostname=host,
        )

    async def _open_tunnel(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        target = self.upstream.plain_port if port == 80 else self.upstream.tls_port
        return await asyncio.open_connection("127.0.0.1", target)

    async def _connector(
        self, scheme: str, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if scheme == "https":
            return await self._open_verified(host, port)
        return await asyncio.open_connection("127.0.0.1", self.upstream.plain_port)

    def lease(self, agent_id: str, kind: str, repo: tuple[str, str] = REPO) -> Lease:
        """Grant `agent_id` a lease of `kind` holding a fresh stand-in secret;
        forge kinds reach the one repository `repo`."""
        spec = LEASE_KINDS[kind]
        provider = spec["provider"]
        lease_id = f"lease-{kind}-{secrets.token_hex(4)}"
        secret = f"harness-secret-{kind}-{secrets.token_hex(12)}"
        if forge := spec.get("forge"):
            scope = ScopeSpec(
                "repository",
                provider,
                forge=ForgeTarget(provider, forge, *repo),
            )
            credential = UpstreamCredential("bearer", secret, username="argus")
            role = "repository"
        else:
            scope = ScopeSpec(
                "engine",
                provider,
                auth_mode=spec.get("mode"),
                base_url=spec.get("base_url"),
            )
            credential = UpstreamCredential(spec.get("kind", "bearer"), secret)
            role = "engine"
        self.resolver.add(
            LeaseGrant(
                agent_id,
                None,
                lease_id,
                f"acct-{kind}",
                role,
                provider,
                scope,
                credential,
            )
        )
        token = self.tokens.mint(lease_id)
        self.markers.add(secret, f"secret:{kind}")
        self.markers.add(token, "lease-token")
        return Lease(kind, lease_id, token, secret)

    def proxy_url(self, agent_id: str) -> str:
        password = self.tokens.connect_password(agent_id)
        self.markers.add(password, "connect-password")
        return f"http://{agent_id}:{password}@127.0.0.1:{self.port}"


# ---------------------------------------------------------------- scenarios


@dataclass
class Prepared:
    argv: list[str]
    env: dict[str, str]
    stdin: str | None = None


@dataclass
class Scenario:
    name: str
    engine: str
    binary: str
    mode: str
    leases: tuple[str, ...]
    question: str
    prepare: Callable[[Harness, dict[str, Lease], Path, dict[str, str]], Prepared]


def base_env(h: Harness, home: Path, agent_id: str) -> dict[str, str]:
    """A clean environment: nothing inherited but what a container sets. Every
    container gets both wirings: Mode A variables per engine, and the CONNECT
    proxy for everything else."""
    env = {
        "PATH": CLEAN_PATH,
        "HOME": str(home),
        "USER": "node",
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "CI": "1",
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "TMPDIR": str(home / "tmp"),
        "SSL_CERT_FILE": str(h.trust),
        "NODE_EXTRA_CA_CERTS": str(h.trust),
        "GIT_SSL_CAINFO": str(h.trust),
        # What the worker containers set today (worker-lifecycle spec): Node's
        # built-in fetch ignores HTTPS_PROXY without NODE_USE_ENV_PROXY, and git
        # sends proxy credentials up front only with the basic auth method.
        "NODE_USE_ENV_PROXY": "1",
        "GIT_HTTP_PROXY_AUTHMETHOD": "basic",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    url = h.proxy_url(agent_id)
    return env | {"HTTPS_PROXY": url, "https_proxy": url}


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _claude_args(stdin: str = PROMPT) -> tuple[list[str], str]:
    return (
        [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--model",
            "claude-haiku-4-5",
        ],
        stdin,
    )


def claude_api_key_a(h: Harness, leases, home, env) -> Prepared:
    lease = leases["anthropic-api-key"]
    env |= {
        "ANTHROPIC_BASE_URL": f"{h.origin}/proxy/anthropic",
        "ANTHROPIC_API_KEY": lease.token,
    }
    argv, stdin = _claude_args()
    return Prepared(argv, env, stdin)


def claude_oauth_a(h: Harness, leases, home, env) -> Prepared:
    lease = leases["anthropic-oauth"]
    env |= {
        "ANTHROPIC_BASE_URL": f"{h.origin}/proxy/anthropic",
        "CLAUDE_CODE_OAUTH_TOKEN": lease.token,
    }
    argv, stdin = _claude_args()
    return Prepared(argv, env, stdin)


def claude_oauth_b(h: Harness, leases, home, env) -> Prepared:
    env |= {"CLAUDE_CODE_OAUTH_TOKEN": CLAUDE_SENTINEL}
    argv, stdin = _claude_args()
    return Prepared(argv, env, stdin)


def _codex_args(home: Path) -> list[str]:
    work = home / "work"
    work.mkdir(parents=True, exist_ok=True)
    return [
        "codex",
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--ephemeral",
        "-C",
        str(work),
        "-s",
        "read-only",
        "-m",
        "gpt-5.1-codex-mini",
        "-",
    ]


def codex_api_key_a(h: Harness, leases, home, env) -> Prepared:
    lease = leases["openai-api-key"]
    env |= {
        "OPENAI_BASE_URL": f"{h.origin}/proxy/openai/v1",
        "OPENAI_API_KEY": lease.token,
        "CODEX_API_KEY": lease.token,
    }
    return Prepared(_codex_args(home), env, PROMPT)


def codex_api_key_config_a(h: Harness, leases, home, env) -> Prepared:
    """The API key with the base URL in `config.toml` (`openai_base_url`)."""
    lease = leases["openai-api-key"]
    env |= {"OPENAI_API_KEY": lease.token, "CODEX_API_KEY": lease.token}
    base = f"{h.origin}/proxy/openai/v1"
    write(home / ".codex" / "config.toml", f'openai_base_url = "{base}"\n')
    return Prepared(_codex_args(home), env, PROMPT)


def codex_auth_json() -> str:
    """A ChatGPT-login `auth.json` holding only sentinels."""
    claims = {
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "argus-sentinel-account",
            "chatgpt_plan_type": "plus",
        },
        "email": "sentinel@argus.invalid",
        "exp": 4102444800,
    }
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": unsigned_jwt(claims),
                "access_token": CODEX_SENTINEL_ACCESS,
                "refresh_token": "onecli-managed-refresh-not-a-credential",
                "account_id": "argus-sentinel-account",
            },
            "last_refresh": datetime.now(UTC).isoformat(),
        }
    )


def codex_chatgpt_b(h: Harness, leases, home, env) -> Prepared:
    write(home / ".codex" / "auth.json", codex_auth_json())
    return Prepared(_codex_args(home), env, PROMPT)


def codex_chatgpt_base_url(h: Harness, leases, home, env) -> Prepared:
    """ChatGPT login with `chatgpt_base_url` on the plain recorder: which calls
    honour it and which still go to chatgpt.com (through the CONNECT proxy)."""
    write(home / ".codex" / "auth.json", codex_auth_json())
    base = f"http://127.0.0.1:{h.upstream.plain_port}/backend-api/"
    write(home / ".codex" / "config.toml", f'chatgpt_base_url = "{base}"\n')
    return Prepared(_codex_args(home), env, PROMPT)


def opencode_custom_a(h: Harness, leases, home, env) -> Prepared:
    lease = leases["custom"]
    work = home / "work"
    work.mkdir(parents=True, exist_ok=True)
    config = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "argus": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "argus",
                "options": {
                    "baseURL": f"{h.origin}/proxy/custom/{lease.lease_id}/v1",
                    "apiKey": "{env:ARGUS_ACCOUNT_API_KEY}",
                },
                "models": {"harness": {"name": "harness"}},
            }
        },
    }
    env |= {
        "OPENCODE_CONFIG_CONTENT": json.dumps(config),
        "ARGUS_ACCOUNT_API_KEY": lease.token,
    }
    argv = ["opencode", "run", "--format", "json", "--dir", str(work)]
    return Prepared([*argv, "-m", "argus/harness", PROMPT], env)


def cursor_b(h: Harness, leases, home, env) -> Prepared:
    auth = {
        "accessToken": CURSOR_SENTINEL_ACCESS,
        "refreshToken": CURSOR_SENTINEL_REFRESH,
    }
    write(home / ".config" / "cursor" / "auth.json", json.dumps(auth))
    write(
        home / ".cursor" / "cli-config.json",
        json.dumps({"version": 1, "network": {"useHttp1ForAgent": True}}),
    )
    work = home / "work"
    work.mkdir(parents=True, exist_ok=True)
    argv = [
        "agent",
        "-p",
        "--output-format",
        "stream-json",
        "--workspace",
        str(work),
        "--trust",
        PROMPT,
    ]
    return Prepared(argv, env)


def _agy_args(api_key: bool) -> list[str]:
    settings = ["--settings", '{"modelProvider":"gemini"}'] if api_key else []
    return [
        "agy",
        *settings,
        "--output-format",
        "stream-json",
        "--mode",
        "plan",
        "-p",
        PROMPT,
    ]


def agy_api_key_b(h: Harness, leases, home, env) -> Prepared:
    env |= {"GEMINI_API_KEY": AGY_SENTINEL_API_KEY}
    return Prepared(_agy_args(True), env)


def agy_oauth_b(h: Harness, leases, home, env) -> Prepared:
    stub = {
        "token": {
            "access_token": AGY_SENTINEL_ACCESS,
            "token_type": "Bearer",
            "refresh_token": "1//onecli-managed-refresh-not-a-credential",
            "expiry": "2099-01-01T00:00:00Z",
            "expires_in": 3600,
        },
        "auth_method": "consumer",
    }
    write(
        home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
        json.dumps(stub),
    )
    return Prepared(_agy_args(False), env)


def muse_b(h: Harness, leases, home, env) -> Prepared:
    env |= {"META_API_KEY": MUSE_SENTINEL}
    work = home / "work"
    work.mkdir(parents=True, exist_ok=True)
    prompt = home / "prompt.txt"
    write(prompt, PROMPT)
    argv = [
        "muse",
        "exec",
        "--json",
        "--workspace",
        str(work),
        "--model",
        "muse-spark",
        "--disable-write",
        "--disable-shell",
        "--disable-request-user-input",
        "--prompt-file",
        str(prompt),
    ]
    return Prepared(argv, env)


def _git(env: dict[str, str]) -> dict[str, str]:
    return env | {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }


def git_github_b(h: Harness, leases, home, env) -> Prepared:
    owner, repo = REPO
    url = f"https://x-access-token:{GIT_SENTINEL}@github.com/{owner}/{repo}.git"
    return Prepared(["/usr/bin/git", "ls-remote", url], _git(env))


def git_github_other_repo_b(h: Harness, leases, home, env) -> Prepared:
    owner, _ = REPO
    url = f"https://x-access-token:{GIT_SENTINEL}@github.com/{owner}/other.git"
    return Prepared(["/usr/bin/git", "ls-remote", url], _git(env))


def git_gitea_a(h: Harness, leases, home, env) -> Prepared:
    lease = leases["gitea"]
    owner, repo = REPO
    url = (
        f"http://argus:{lease.token}@127.0.0.1:{h.port}"
        f"/proxy/forge/{lease.lease_id}/{owner}/{repo}.git"
    )
    return Prepared(["/usr/bin/git", "ls-remote", url], _git(env))


def github_api_b(h: Harness, leases, home, env) -> Prepared:
    owner, repo = REPO
    url = f"https://github.com/{owner}/{repo}"
    env |= {
        "ARGUS_REPOSITORY_URL": url,
        "ARGUS_REPOSITORIES_JSON": json.dumps({"harness": url}),
    }
    tool = Path(__file__).resolve().parents[1] / "github-api.mjs"
    return Prepared(["node", str(tool), "list-prs", "--state", "open"], env)


SCENARIOS = [
    Scenario(
        "claude-api-key-mode-a",
        "claude",
        "claude",
        "A",
        ("anthropic-api-key",),
        "Q1/Q4: API key with ANTHROPIC_BASE_URL",
        claude_api_key_a,
    ),
    Scenario(
        "claude-oauth-mode-a",
        "claude",
        "claude",
        "A",
        ("anthropic-oauth",),
        "Q1/Q4: subscription token with ANTHROPIC_BASE_URL",
        claude_oauth_a,
    ),
    Scenario(
        "claude-oauth-mode-b",
        "claude",
        "claude",
        "B",
        ("anthropic-oauth",),
        "Q2/Q4: subscription sentinel through CONNECT",
        claude_oauth_b,
    ),
    Scenario(
        "codex-api-key-mode-a",
        "codex",
        "codex",
        "A",
        ("openai-api-key",),
        "Q1/Q4: API key with OPENAI_BASE_URL",
        codex_api_key_a,
    ),
    Scenario(
        "codex-api-key-config-mode-a",
        "codex",
        "codex",
        "A",
        ("openai-api-key",),
        "Q1/Q4: API key with openai_base_url in config.toml",
        codex_api_key_config_a,
    ),
    Scenario(
        "codex-chatgpt-mode-b",
        "codex",
        "codex",
        "B",
        ("openai-chatgpt",),
        "Q2/Q4: ChatGPT login sentinel through CONNECT",
        codex_chatgpt_b,
    ),
    Scenario(
        "codex-chatgpt-base-url",
        "codex",
        "codex",
        "A+B",
        ("openai-chatgpt",),
        "Q1: does chatgpt_base_url carry every /backend-api/ call",
        codex_chatgpt_base_url,
    ),
    Scenario(
        "opencode-custom-mode-a",
        "custom",
        "opencode",
        "A",
        ("custom",),
        "Q1/Q4: custom base_url route",
        opencode_custom_a,
    ),
    Scenario(
        "cursor-mode-b",
        "cursor",
        "agent",
        "B",
        ("cursor",),
        "Q2/Q4: sentinel auth.json through CONNECT",
        cursor_b,
    ),
    Scenario(
        "agy-api-key-mode-b",
        "agy",
        "agy",
        "B",
        ("google-api-key",),
        "Q2/Q4: sentinel GEMINI_API_KEY through CONNECT",
        agy_api_key_b,
    ),
    Scenario(
        "agy-oauth-mode-b",
        "agy",
        "agy",
        "B",
        ("google-oauth",),
        "Q2/Q4: sentinel OAuth token file through CONNECT",
        agy_oauth_b,
    ),
    Scenario(
        "muse-mode-b",
        "muse",
        "muse",
        "B",
        ("muse",),
        "Q2/Q4: sentinel META_API_KEY through CONNECT",
        muse_b,
    ),
    Scenario(
        "git-github-mode-b",
        "github",
        "git",
        "B",
        ("github",),
        "Q2/Q4: git HTTPS with GIT_SSL_CAINFO",
        git_github_b,
    ),
    Scenario(
        "git-github-other-repo-mode-b",
        "github",
        "git",
        "B",
        ("github",),
        "wrong repository: refused, no credential",
        git_github_other_repo_b,
    ),
    Scenario(
        "git-gitea-mode-a",
        "gitea",
        "git",
        "A",
        ("gitea",),
        "plain-http Gitea through /proxy/forge/",
        git_gitea_a,
    ),
    Scenario(
        "github-api-mode-b",
        "github",
        "node",
        "B",
        ("github",),
        "Q2/Q4: argus-github-api (undici ProxyAgent)",
        github_api_b,
    ),
]


# ---------------------------------------------------------------- running


def descendants(pid: int) -> set[int]:
    """`pid` and every live process below it."""
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError, ValueError, IndexError):
            stat = (entry / "stat").read_text()
            ppid = int(stat.rpartition(")")[2].split()[1])
            children.setdefault(ppid, []).append(int(entry.name))
    out, todo = set(), [pid]
    while todo:
        p = todo.pop()
        if p not in out:
            out.add(p)
            todo.extend(children.get(p, []))
    return out


def _socket_inodes(pids: set[int]) -> set[str]:
    inodes = set()
    for pid in pids:
        with contextlib.suppress(OSError):
            for fd in Path(f"/proc/{pid}/fd").iterdir():
                with contextlib.suppress(OSError):
                    link = os.readlink(fd)
                    if link.startswith("socket:["):
                        inodes.add(link[8:-1])
    return inodes


def _hex_addr(raw: str) -> str:
    addr, port = raw.split(":")
    if len(addr) == 8:
        ip = socket.inet_ntop(socket.AF_INET, bytes.fromhex(addr)[::-1])
    else:
        words = bytes.fromhex(addr)
        ip = socket.inet_ntop(
            socket.AF_INET6,
            b"".join(words[i : i + 4][::-1] for i in range(0, 16, 4)),
        )
    return f"{ip}:{int(port, 16)}"


def direct_connections(pids: set[int]) -> set[str]:
    """Remote addresses of the processes' TCP sockets that are not loopback: a
    connection that bypassed the proxy."""
    inodes = _socket_inodes(pids)
    found = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        with contextlib.suppress(OSError):
            for line in Path(table).read_text().splitlines()[1:]:
                parts = line.split()
                if len(parts) < 10 or parts[9] not in inodes:
                    continue
                remote = _hex_addr(parts[2])
                if remote.endswith(":0"):
                    continue  # a listening socket
                host = remote.rpartition(":")[0]
                if host.startswith(("127.", "::1", "::ffff:127.")):
                    continue
                found.add(remote)
    return found


def _secret_leaks(markers: Markers, home: Path, env: dict[str, str]) -> list[str]:
    """Places in the CLI's reach that hold a stand-in secret: the env it got and
    every file under its HOME (what a container would mount)."""
    leaks = []
    values = markers.secrets()
    for key, value in env.items():
        if any(s in value for s in values):
            leaks.append(f"env:{key}")
    for path in home.rglob("*"):
        if path.is_file() and not path.is_symlink():
            with contextlib.suppress(OSError):
                data = path.read_bytes()
                if any(s.encode() in data for s in values):
                    leaks.append(f"file:{path.relative_to(home)}")
    return leaks


async def run_scenario(
    h: Harness, scenario: Scenario, timeout_s: float
) -> dict[str, Any]:
    binary = shutil.which(scenario.binary, path=CLEAN_PATH)  # or an absolute path
    report: dict[str, Any] = {
        "scenario": scenario.name,
        "engine": scenario.engine,
        "mode": scenario.mode,
        "question": scenario.question,
    }
    if binary is None:
        return report | {"status": "not_installed"}
    agent_id = f"harness-{scenario.name}"[:60]
    leases = {kind: h.lease(agent_id, kind) for kind in scenario.leases}
    home = Path(tempfile.mkdtemp(prefix=f"{scenario.name}-", dir=h.work))
    (home / "tmp").mkdir()
    env = base_env(h, home, agent_id)
    prepared = scenario.prepare(h, leases, home, env)
    refused_before = len(h.refused)
    hits_before = len(h.upstream.hits)
    obs_before = len(h.stats.observed)
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *prepared.argv,
        env=prepared.env,
        cwd=home,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    direct: set[str] = set()

    async def sample() -> None:
        while True:
            direct.update(direct_connections(descendants(proc.pid)))
            await asyncio.sleep(0.05)

    sampler = asyncio.create_task(sample())
    timed_out = False
    try:
        out, err = await asyncio.wait_for(
            proc.communicate((prepared.stdin or "").encode()), timeout_s
        )
    except TimeoutError:
        timed_out = True
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        out, err = await proc.communicate()
    finally:
        sampler.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sampler
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    hits = h.upstream.hits[hits_before:]
    observed = h.stats.observed[obs_before:]
    output = (out + b"\n" + err).decode("utf-8", "replace")
    leaks = _secret_leaks(h.markers, home, prepared.env)
    if any(s in output for s in h.markers.secrets()):
        leaks.append("output")
    for lease in leases.values():
        h.resolver.revoke(lease.lease_id)
    return report | {
        "status": "ran",
        "binary": binary,
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "seconds": round(time.monotonic() - started, 1),
        "leases": [lease.kind for lease in leases.values()],
        "upstream_requests": [asdict(hit) for hit in hits],
        "proxy_observations": [
            {
                "mode": o.mode,
                "provider": o.provider,
                "host": o.upstream_host,
                "status": o.status_code,
                "from_upstream": o.from_upstream,
            }
            for o in observed
        ],
        "scope_refused": h.refused[refused_before:],
        "ca_refused_hosts": sorted(
            {o.upstream_host for o in observed if o.status_code == 495}
        ),
        "direct_connections": sorted(direct),
        "secret_leaks": leaks,
        "output_tail": h.markers.redact(output)[-OUTPUT_LIMIT:],
    }


def summarize(row: dict[str, Any]) -> str:
    if row.get("status") != "ran":
        return f"{row['scenario']}: {row.get('status')}"
    hosts: dict[str, set[str]] = {}
    for hit in row["upstream_requests"]:
        key = hit["host"] or hit["sni"]
        hosts.setdefault(key, set()).add(
            f"{hit['method']} {hit['path']} [{','.join(hit['markers']) or 'none'}]"
        )
    lines = [
        f"{row['scenario']}: exit={row['exit_code']} timed_out={row['timed_out']}"
        f" direct={row['direct_connections']} ca_refused={row['ca_refused_hosts']}"
        f" leaks={row['secret_leaks']}"
    ]
    for refused in row["scope_refused"]:
        hosts.setdefault(refused["host"], set()).add(
            f"{refused['method']} {refused['path']} [refused {refused['status']}]"
        )
    lines += [
        f"    {host} {req}"
        for host, reqs in sorted(hosts.items())
        for req in sorted(reqs)[:12]
    ]
    return "\n".join(lines)


async def run(names: list[str], timeout_s: float, out: Path | None) -> int:
    chosen = [s for s in SCENARIOS if not names or s.name in names]
    work = Path(tempfile.mkdtemp(prefix="argus-proxy-harness-"))
    rows = []
    async with Harness(work) as h:
        for scenario in chosen:
            row = await run_scenario(h, scenario, timeout_s)
            rows.append(row)
            print(summarize(row), flush=True)
        constraints = sorted(h.ca.permitted_hosts())
    report = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "proxy_ca_constraints": constraints,
        "scenarios": rows,
    }
    target = out or work / "report.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"report: {target}")
    return 1 if any(r.get("secret_leaks") for r in rows) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", action="append", default=[])
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)
    if args.list:
        for s in SCENARIOS:
            print(f"{s.name:32} {s.binary:8} mode {s.mode:4} {s.question}")
        return 0
    unknown = set(args.scenario) - {s.name for s in SCENARIOS}
    if unknown:
        print(f"unknown scenario: {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    return asyncio.run(run(args.scenario, args.timeout, args.out))


if __name__ == "__main__":
    sys.exit(main())
