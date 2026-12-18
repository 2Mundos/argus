"""Offline Mode A end-to-end integration tests through the real worker loop,
real in-process API + CredentialProxy, and fake TLS model/forge upstreams
(native-worker.spec.md 3.6-3.7, credential-proxy.spec.md 3.3).
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import logging
import os
import shlex
import ssl
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_api.secrets import MemorySecretStore
from argus_api.tasks.delivery import PrChecker
from argus_worker.api_client import ArgusClient
from argus_worker.delivery import FORGE_TOKEN_VARS
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.loop import Worker
from argus_worker.proxy_ca import ProxyCa
from argus_worker.runner import ContainerRunner, ContainerSpec, Mount, SubprocessDocker
from argus_worker.sessions.claude import GUARD_FILES, MANAGED_SETTINGS
from argus_worker.sessions.codex import GUARD_SCRIPT, HOOKS_PATH
from argus_worker.sessions.paired import NativeSessionFactory
from argus_worker.sessions.wiring import CA_CONTAINER_PATH, HOME
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from worker_support import (
    free_port,
    make_settings,
)

SECCOMP_PROFILE = (
    Path(__file__).resolve().parents[3]
    / "packages"
    / "worker-tools"
    / "security"
    / "argus-codex-worker.seccomp.json"
)

ADMIN_TOKEN = "mode-a-admin-" + "m" * 32
REAL_ANTHROPIC_KEY = "sk-ant-api03-real-mode-a-secret-9999"
REAL_OPENAI_KEY = "sk-openai-real-mode-a-secret-8888"
REAL_FORGE_TOKEN = "ghp_realForgeModeASecret7777"
MODEL = "test-model"
CLAUDE_SEL = {
    "adapter": "claude",
    "provider": "anthropic",
    "model": {"source": "explicit", "id": MODEL},
}
REPO_URL = "https://github.com/acme/widget"
OTHER_REPO_URL = "https://github.com/other/secret-repo"

_CERT_START = datetime(2026, 1, 1, tzinfo=UTC)
_CERT_END = datetime(2028, 1, 1, tzinfo=UTC)


class _UpstreamCA:
    """Throwaway ECDSA CA issuing leaf certs for fake TLS upstreams."""

    def __init__(self, work: Path) -> None:
        self.dir = work / "upstream-ca"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "Argus Fake Upstream CA")]
        )
        pub = self._key.public_key()
        self.cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(pub)
            .serial_number(x509.random_serial_number())
            .not_valid_before(_CERT_START)
            .not_valid_after(_CERT_END)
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
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(pub), False)
            .sign(self._key, hashes.SHA256())
        )
        self.pem = self.cert.public_bytes(serialization.Encoding.PEM)
        self._ca_file = self.dir / "upstream-ca.pem"
        self._ca_file.write_bytes(self.pem)
        self._contexts: dict[str, ssl.SSLContext] = {}

    def server_context(self, host: str) -> ssl.SSLContext:
        if ctx := self._contexts.get(host):
            return ctx
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
        leaf = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(_CERT_START)
            .not_valid_after(_CERT_END)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False
            )
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._key.public_key()
                ),
                False,
            )
            .sign(self._key, hashes.SHA256())
        )
        cert_path = self.dir / f"{host}.pem"
        key_path = self.dir / f"{host}.key"
        cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM) + self.pem)
        key_path.write_bytes(
            leaf_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert_path), str(key_path))
        self._contexts[host] = ctx
        return ctx

    def client_context(self) -> ssl.SSLContext:
        return ssl.create_default_context(cafile=str(self._ca_file))


def _pkt_line(payload: str) -> bytes:
    raw = payload.encode()
    return f"{len(raw) + 4:04x}".encode() + raw


def _git_sync(cwd: Path, *args: str, extra_env: dict[str, str] | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if extra_env:
        env |= extra_env
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


class _FakeUpstreams:
    """Fake TLS servers for Anthropic, OpenAI, GitHub git smart-HTTP, and GitHub REST."""

    def __init__(self, work: Path, bare_repo: Path) -> None:
        self.ca = _UpstreamCA(work)
        self.bare_repo = bare_repo
        self.hits: list[dict[str, Any]] = []
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self.pr_created: list[dict[str, Any]] = []
        self.pending_polls_before_green: int = 0
        self.check_run_polls: dict[str, int] = {}
        self.failed_shas: set[str] = set()

    async def start(self) -> None:
        default_ctx = self.ca.server_context("api.anthropic.com")

        def on_sni(
            sock: ssl.SSLSocket, server_name: str | None, _ctx: ssl.SSLContext
        ) -> None:
            if server_name:
                sock.context = self.ca.server_context(server_name)

        default_ctx.sni_callback = on_sni
        self.server = await asyncio.start_server(
            self._handle, "127.0.0.1", 0, ssl=default_ctx
        )
        assert self.server.sockets
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        lines = raw_head[:-4].decode("latin-1").split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers: dict[str, str] = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
        body = b""
        if (
            "transfer-encoding" in headers
            and "chunked" in headers["transfer-encoding"].lower()
        ):
            chunks = []
            while True:
                sz_line = await reader.readuntil(b"\r\n")
                sz = int(sz_line.split(b";", 1)[0].strip(), 16)
                if sz == 0:
                    while await reader.readuntil(b"\r\n") != b"\r\n":
                        pass
                    break
                chunks.append(await reader.readexactly(sz))
                await reader.readexactly(2)
            body = b"".join(chunks)
        elif cl := headers.get("content-length"):
            body = await reader.readexactly(int(cl))
        if headers.get("content-encoding", "").lower() == "gzip":
            body = gzip.decompress(body)

        host = headers.get("host", "").split(":")[0].lower()
        path, _, query = target.partition("?")
        self.hits.append(
            {
                "host": host,
                "method": method,
                "path": path,
                "query": query,
                "headers": dict(headers),
            }
        )
        status, resp_headers, resp_body = await self._dispatch(
            host, method, path, query, headers, body
        )
        reason = {
            200: "OK",
            201: "Created",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
        }.get(status, "OK")
        head_lines = [
            f"HTTP/1.1 {status} {reason}",
            *(f"{k}: {v}" for k, v in resp_headers),
            f"Content-Length: {len(resp_body)}",
            "Connection: close",
            "",
            "",
        ]
        writer.write("\r\n".join(head_lines).encode("latin-1") + resp_body)
        await writer.drain()
        writer.close()

    async def _dispatch(
        self,
        host: str,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        if host == "api.anthropic.com" and path == "/v1/messages":
            if headers.get("x-api-key") != REAL_ANTHROPIC_KEY:
                return (
                    401,
                    [("Content-Type", "application/json")],
                    b'{"error":"bad key"}',
                )
            return (
                200,
                [("Content-Type", "application/json")],
                json.dumps(
                    {
                        "id": "msg_1",
                        "type": "message",
                        "content": [{"type": "text", "text": "ok"}],
                    }
                ).encode(),
            )
        if host == "api.openai.com" and path == "/v1/responses":
            if headers.get("authorization") != f"Bearer {REAL_OPENAI_KEY}":
                return (
                    401,
                    [("Content-Type", "application/json")],
                    b'{"error":"bad key"}',
                )
            return (
                200,
                [("Content-Type", "application/json")],
                json.dumps({"id": "resp_1", "output_text": "ok"}).encode(),
            )
        if host == "github.com":
            auth = headers.get("authorization", "")
            expected_basic = base64.b64encode(
                f"x-access-token:{REAL_FORGE_TOKEN}".encode()
            ).decode()
            if auth != f"Basic {expected_basic}":
                return (
                    401,
                    [("WWW-Authenticate", 'Basic realm="GitHub"')],
                    b"unauthorized",
                )
            if not path.startswith(("/acme/widget.git/", "/acme/widget/")):
                return 404, [("Content-Type", "text/plain")], b"not found"
            suffix = path.split("/", 3)[-1]
            if suffix == "info/refs":
                service = query.split("service=")[-1]
                if service not in ("git-upload-pack", "git-receive-pack"):
                    return 403, [], b"unsupported service"
                sub = service.removeprefix("git-")
                proc = await asyncio.create_subprocess_exec(
                    "git",
                    sub,
                    "--stateless-rpc",
                    "--advertise-refs",
                    str(self.bare_repo),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                out, _ = await proc.communicate()
                payload = _pkt_line(f"# service={service}\n") + b"0000" + out
                return (
                    200,
                    [("Content-Type", f"application/x-{service}-advertisement")],
                    payload,
                )
            if suffix in ("git-upload-pack", "git-receive-pack"):
                sub = suffix.removeprefix("git-")
                proc = await asyncio.create_subprocess_exec(
                    "git",
                    sub,
                    "--stateless-rpc",
                    str(self.bare_repo),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                out, _ = await proc.communicate(body)
                return (
                    200,
                    [("Content-Type", f"application/x-{suffix}-result")],
                    out,
                )
        if host == "api.github.com":
            return self._github_api(method, path, headers, body)
        return 404, [("Content-Type", "text/plain")], b"not found"

    def _github_api(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        if headers.get("authorization") != f"Bearer {REAL_FORGE_TOKEN}":
            return 401, [("Content-Type", "application/json")], b'{"message":"bad"}'
        if path == "/repos/acme/widget" and method == "GET":
            return (
                200,
                [("Content-Type", "application/json")],
                json.dumps(
                    {"default_branch": "main", "full_name": "acme/widget"}
                ).encode(),
            )
        if path == "/repos/acme/widget/pulls" and method == "GET":
            # `create` probes for an existing PR on the head branch first.
            return 200, [("Content-Type", "application/json")], b"[]"
        if path == "/repos/acme/widget/pulls" and method == "POST":
            req = json.loads(body or b"{}")
            self.pr_created.append(req)
            return (
                201,
                [("Content-Type", "application/json")],
                json.dumps(
                    {
                        "number": 7,
                        "html_url": "https://github.com/acme/widget/pull/7",
                        "state": "open",
                        "head": {
                            "sha": _git_sync(
                                self.bare_repo,
                                "rev-parse",
                                f"refs/heads/{req['head']}",
                            )
                        },
                        "base": {"ref": req.get("base", "main")},
                    }
                ).encode(),
            )
        if path == "/repos/acme/widget/pulls/7" and method == "GET":
            head = self._argus_branch_head()
            pull: dict[str, Any] = {
                "number": 7,
                "html_url": "https://github.com/acme/widget/pull/7",
                "state": "open",
                "merged": False,
                "mergeable": True,
                "mergeable_state": "clean",
            }
            if head is not None:
                branch, sha = head
                pull |= {
                    "head": {"sha": sha, "ref": branch},
                    "base": {"ref": "main"},
                }
            return (
                200,
                [("Content-Type", "application/json")],
                json.dumps(pull).encode(),
            )
        if (
            path
            in (
                "/repos/acme/widget/pulls/7/reviews",
                "/repos/acme/widget/issues/7/comments",
            )
            and method == "GET"
        ):
            return 200, [("Content-Type", "application/json")], b"[]"
        if path == "/repos/acme/widget/actions/runs" and method == "GET":
            runs = [
                {"id": 900, "head_sha": s, "conclusion": "failure"}
                for s in sorted(self.failed_shas)
            ]
            return (
                200,
                [("Content-Type", "application/json")],
                json.dumps({"workflow_runs": runs}).encode(),
            )
        if path == "/repos/acme/widget/actions/runs/900/jobs" and method == "GET":
            return (
                200,
                [("Content-Type", "application/json")],
                json.dumps(
                    {
                        "jobs": [
                            {
                                "id": 901,
                                "name": "pytest",
                                "conclusion": "failure",
                                "steps": [
                                    {"name": "run tests", "conclusion": "failure"}
                                ],
                            }
                        ]
                    }
                ).encode(),
            )
        if path == "/repos/acme/widget/actions/jobs/901/logs" and method == "GET":
            return (
                200,
                [("Content-Type", "text/plain")],
                b"2026-12-13T15:00:00Z FAILED tests/test_demo.py::test_fail - AssertionError: controlled failure\n",
            )
        prefix = "/repos/acme/widget/commits/"
        if path.startswith(prefix) and method == "GET":
            if path.endswith("/status"):
                sha = path[len(prefix) : -len("/status")]
                if self.pending_polls_before_green > 0 or sha in self.failed_shas:
                    return (
                        200,
                        [("Content-Type", "application/json")],
                        json.dumps({"state": "pending", "statuses": []}).encode(),
                    )
                return (
                    200,
                    [("Content-Type", "application/json")],
                    json.dumps(
                        {
                            "state": "success",
                            "statuses": [
                                {
                                    "context": "ci",
                                    "state": "success",
                                    "sha": sha,
                                }
                            ],
                        }
                    ).encode(),
                )
            if path.endswith("/check-runs"):
                sha = path[len(prefix) : -len("/check-runs")]
                if sha in self.failed_shas:
                    return (
                        200,
                        [("Content-Type", "application/json")],
                        json.dumps(
                            {
                                "total_count": 1,
                                "check_runs": [
                                    {
                                        "id": 901,
                                        "name": "quality",
                                        "status": "completed",
                                        "conclusion": "failure",
                                        "html_url": "https://github.com/acme/widget/actions/runs/900/job/901",
                                    }
                                ],
                            }
                        ).encode(),
                    )
                if self.pending_polls_before_green > 0:
                    count = self.check_run_polls.get(sha, 0) + 1
                    self.check_run_polls[sha] = count
                    done = count > self.pending_polls_before_green
                    return (
                        200,
                        [("Content-Type", "application/json")],
                        json.dumps(
                            {
                                "total_count": 1,
                                "check_runs": [
                                    {
                                        "id": 701,
                                        "name": "quality",
                                        "status": "completed"
                                        if done
                                        else "in_progress",
                                        "conclusion": "success" if done else None,
                                    }
                                ],
                            }
                        ).encode(),
                    )
                return (
                    200,
                    [("Content-Type", "application/json")],
                    json.dumps({"check_runs": [], "total_count": 0}).encode(),
                )
        return 404, [("Content-Type", "text/plain")], b"not found"

    def github_api_mock(self, request: httpx.Request) -> httpx.Response:
        """Route the in-process API PrChecker through the same fake forge as the proxy."""
        if request.url.host != "api.github.com":
            return httpx.Response(404)
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        status, resp_headers, resp_body = self._github_api(
            request.method,
            request.url.path,
            hdrs,
            request.content,
        )
        return httpx.Response(
            status,
            headers=dict(resp_headers),
            content=resp_body,
        )

    def _argus_branch_head(self) -> tuple[str, str] | None:
        out = _git_sync(
            self.bare_repo,
            "for-each-ref",
            "--format=%(refname) %(objectname)",
            "refs/heads/argus/",
        )
        for line in out.splitlines():
            ref, sha = line.split()
            return ref.removeprefix("refs/heads/"), sha
        return None


def _install_container_rootfs(
    root: Path, ca_pem_host: Path, shim_bin: Path, engine_mode: str
) -> None:
    """Populate simulated container paths and `claude`/`codex` shims."""
    (root / "home").mkdir(parents=True, exist_ok=True)
    (root / "home" / "tmp").mkdir(parents=True, exist_ok=True)
    (root / "etc" / "claude-code").mkdir(parents=True, exist_ok=True)
    (root / "etc" / "argus").mkdir(parents=True, exist_ok=True)
    (root / "usr" / "local" / "lib" / "argus").mkdir(parents=True, exist_ok=True)
    (root / "etc" / "argus" / "proxy-ca.pem").write_bytes(ca_pem_host.read_bytes())
    (root / "etc" / "claude-code" / "managed-settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": f"python3 {GUARD_SCRIPT}",
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )
    for gf in GUARD_FILES:
        (root / "usr" / "local" / "lib" / "argus" / gf).write_text("# guard\n")

    shim_bin.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parent.parent.parent.parent
    github_api_mjs = repo_root / "packages" / "worker-tools" / "github-api.mjs"

    common = f"""#!{sys.executable}
import json, os, ssl, subprocess, sys, urllib.error, urllib.request
from pathlib import Path

mode = sys.argv[0].rsplit("/", 1)[-1]
if mode == "codex" and sys.argv[1:2] == ["app-server"]:
    home = Path(os.environ["HOME"])
    state_file = home / ".codex" / "trust_state.json"
    for line in sys.stdin:
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        if method == "hooks/list":
            trusted = state_file.exists()
            res = {{
                "data": [{{
                    "cwd": msg["params"]["cwds"][0],
                    "hooks": [{{
                        "eventName": "preToolUse",
                        "command": "python3 {GUARD_SCRIPT}",
                        "matcher": "Bash",
                        "source": "user",
                        "sourcePath": {HOOKS_PATH!r},
                        "enabled": True,
                        "key": "guard-key",
                        "trustStatus": "trusted" if trusted else "untrusted",
                        "currentHash": "sha256:" + "a" * 64,
                    }}],
                }}]
            }}
            print(json.dumps({{"id": mid, "result": res}}), flush=True)
        elif method == "initialize":
            print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
        elif method == "config/batchWrite":
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text("trusted")
            print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
    sys.exit(0)

# 1. Verify Mode A proxy wiring and send one model request through Mode A.
if mode == "claude":
    base_url = os.environ["ANTHROPIC_BASE_URL"]
    token = os.environ["ANTHROPIC_API_KEY"]
    assert "/proxy/anthropic" in base_url, base_url
    req = urllib.request.Request(
        base_url.rstrip("/") + "/v1/messages",
        data=b'{{"model":"claude","messages":[]}}',
        headers={{"x-api-key": token, "Content-Type": "application/json"}},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200
else:
    cfg = (Path(os.environ["HOME"]) / ".codex" / "config.toml").read_text()
    line = [l for l in cfg.splitlines() if l.startswith("openai_base_url")][0]
    base_url = line.split("=", 1)[1].strip().strip('"')
    token = os.environ["OPENAI_API_KEY"]
    assert "/proxy/openai" in base_url, base_url
    req = urllib.request.Request(
        base_url.rstrip("/") + "/v1/responses",
        data=b'{{"model":"gpt","input":"hi"}}',
        headers={{"Authorization": f"Bearer {{token}}", "Content-Type": "application/json"}},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200

# 2. Commit in the task workspace and push through CONNECT to the fake forge.
# The engine starts in the task checkout the host already populated.
assert Path.cwd().parent.name == "task-workspaces", Path.cwd()
subprocess.run(["git", "rev-parse", "--verify", "HEAD"], check=True)
Path("feature.txt").write_text(f"implemented by {{mode}}\\n")
subprocess.run(["git", "add", "feature.txt"], check=True)
git_cfg = Path(os.environ["HOME"]) / ".agent-gitconfig"
git_cfg.write_text(
    f"[user]\\n\\tname = {{os.environ['ARGUS_GIT_AUTHOR_NAME']}}\\n"
    f"\\temail = {{os.environ['ARGUS_GIT_AUTHOR_EMAIL']}}\\n"
)
commit_env = dict(os.environ, GIT_CONFIG_GLOBAL=str(git_cfg), GIT_CONFIG_SYSTEM="/dev/null")
subprocess.run(["git", "commit", "-m", "feat: mode a commit"], env=commit_env, check=True)
branch = subprocess.run(
    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
    capture_output=True, text=True, check=True,
).stdout.strip()
subprocess.run(["git", "push", "origin", f"HEAD:refs/heads/{{branch}}"], check=True)

# 3. Open PR through CONNECT (argus-github-api or proxy HTTPS request).
api_out = subprocess.run(
    [
        "node",
        {str(github_api_mjs)!r},
        "create",
        "--title", "Mode A PR",
        "--head", branch,
        "--base", "main",
        "--body", "Created via proxy",
    ],
    capture_output=True,
    text=True,
)
if api_out.returncode != 0:
    sys.stderr.write(api_out.stdout + api_out.stderr)
    sys.exit(1)
pr = json.loads(api_out.stdout)
assert pr["number"] == 7, pr

# 4. Other repository is refused by the proxy with 403 repo_scope_denied.
other_git = subprocess.run(
    ["git", "ls-remote", {OTHER_REPO_URL!r}],
    capture_output=True,
    text=True,
)
assert other_git.returncode != 0
assert "403" in other_git.stderr, other_git.stderr

other_api = subprocess.run(
    [
        "node",
        {str(github_api_mjs)!r},
        "list-prs",
        "--state", "open",
        "--repository", {OTHER_REPO_URL!r},
    ],
    capture_output=True,
    text=True,
)
assert other_api.returncode != 0

if mode == "claude":
    print(json.dumps({{"type": "result", "is_error": False, "result": "Opened https://github.com/acme/widget/pull/7", "session_id": "sess-1"}}))
else:
    print(json.dumps({{"type": "thread.started", "thread_id": "th-1"}}))
    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Opened https://github.com/acme/widget/pull/7"}}}}))
"""
    for tool in ("claude", "codex"):
        p = shim_bin / tool
        p.write_text(common)
        p.chmod(0o755)


class _LocalProcess:
    """A local subprocess as a `DockerProcess` (stdin held open until `stop`)."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc

    async def send(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line.encode() + b"\n")
        await self.proc.stdin.drain()

    async def read_line(self) -> str | None:
        assert self.proc.stdout is not None
        raw = await self.proc.stdout.readline()
        return raw.decode(errors="replace") if raw else None

    def stderr_tail(self) -> str:
        return ""

    async def wait(self) -> int:
        return await self.proc.wait()

    async def stop(self, *, grace: float = 0.0) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        if self.proc.returncode is None:
            self.proc.kill()
        await self.proc.wait()


class _LocalExecDocker:
    """`DockerCli` stub running `docker exec` locally against a mapped container root."""

    def __init__(self, container_root: Path, shim_bin: Path) -> None:
        self.root = container_root
        self.shim_bin = shim_bin
        self.container_envs: list[dict[str, str]] = []
        self.exec_envs: list[dict[str, str]] = []
        self._base_env: dict[str, str] = {}
        self._wait_done = asyncio.Event()

    def _remap(self, text: str) -> str:
        return (
            text.replace(HOME, str(self.root / "home"))
            .replace(
                CA_CONTAINER_PATH, str(self.root / "etc" / "argus" / "proxy-ca.pem")
            )
            .replace(
                MANAGED_SETTINGS,
                str(self.root / "etc" / "claude-code" / "managed-settings.json"),
            )
            .replace(
                "/usr/local/lib/argus",
                str(self.root / "usr" / "local" / "lib" / "argus"),
            )
        )

    def _local_exec(self, args: tuple[str, ...]):
        """Parse a `docker exec` into (argv, cwd, env) mapped to the local root."""
        exec_env: dict[str, str] = {}
        cwd: str | None = None
        i = 1
        while i < len(args):
            a = args[i]
            if a == "-i":
                i += 1
            elif a == "-w" and i + 1 < len(args):
                cwd = args[i + 1]
                i += 2
            elif a == "-e" and i + 1 < len(args):
                k, _, v = args[i + 1].partition("=")
                exec_env[k] = v
                i += 2
            else:
                break
        argv = [self._remap(x) for x in args[i + 1 :]]
        merged = dict(self._base_env)
        merged.update(exec_env)
        remapped_env = {k: self._remap(v) for k, v in merged.items()}
        self.exec_envs.append(dict(remapped_env))
        remapped_env["PATH"] = f"{self.shim_bin}:{os.environ.get('PATH', '')}"
        return argv, cwd, remapped_env

    async def start(self, *args: str) -> _LocalProcess:
        argv, cwd, env = self._local_exec(args)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return _LocalProcess(proc)

    async def run(
        self, *args: str, stdin: str | None = None, on_stdout: Any = None
    ) -> tuple[int, str, str]:
        verb = args[0]
        if verb == "ps":
            return 0, "", ""
        if verb in ("run", "create"):
            env: dict[str, str] = {}
            i = 1
            while i < len(args):
                if args[i] == "-e" and i + 1 < len(args):
                    k, _, v = args[i + 1].partition("=")
                    env[k] = v
                    i += 2
                else:
                    i += 1
            self._base_env = env
            self.container_envs.append(dict(env))
            return 0, "cid-local\n", ""
        if verb == "wait":
            await self._wait_done.wait()
            return 0, "0\n", ""
        if verb in ("kill", "rm"):
            self._wait_done.set()
            return 0, "", ""
        if verb == "inspect":
            return 0, "false\n", ""
        if verb == "exec":
            argv, cwd, remapped_env = self._local_exec(args)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=remapped_env,
                stdin=asyncio.subprocess.PIPE
                if stdin is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            in_bytes = self._remap(stdin).encode() if stdin is not None else None
            out, err = await proc.communicate(in_bytes)
            for line in out.decode(errors="replace").splitlines() if on_stdout else ():
                on_stdout(line)
            return (
                proc.returncode or 0,
                out.decode(errors="replace"),
                err.decode(errors="replace"),
            )
        return 0, "", ""


# The real changed-file gate and the path gate it runs first, copied into a seed repo.
REAL_GATE_SCRIPTS = ("check_changed.py", "check_paths.py", "path_policy.json")

# Runs a command with writes allowed only beneath the listed paths (Landlock), so a
# worktree's `.git` is read-only to it under kernel enforcement, as in the native
# Codex sandbox; the host bridge, outside this process tree, still writes `.git`.
LANDLOCK_EXEC = """# landlock_exec.py PATH... -- CMD...
import ctypes
import os
import struct
import sys

CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
WRITE_FILE = 1 << 1
DIR_WRITES = sum(1 << b for b in (4, 5, 6, 7, 8, 9, 10, 11, 12))
REFER, TRUNCATE = 1 << 13, 1 << 14

libc = ctypes.CDLL(None, use_errno=True)
abi = libc.syscall(CREATE_RULESET, None, 0, 1)
if abi < 1:
    sys.exit(f"landlock unavailable: {os.strerror(ctypes.get_errno())}")
file_rights = WRITE_FILE | (TRUNCATE if abi >= 3 else 0)
dir_rights = file_rights | DIR_WRITES | (REFER if abi >= 2 else 0)
attr = struct.pack("Q", dir_rights)
ruleset = libc.syscall(CREATE_RULESET, attr, len(attr), 0)
if ruleset < 0:
    sys.exit(f"landlock_create_ruleset: {os.strerror(ctypes.get_errno())}")
split = sys.argv.index("--")
for path in sys.argv[1:split]:
    fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    rights = dir_rights if os.path.isdir(path) else file_rights
    rule = struct.pack("=Qi", rights, fd)
    if libc.syscall(ADD_RULE, ruleset, 1, rule, 0) != 0:
        sys.exit(f"landlock_add_rule {path}: {os.strerror(ctypes.get_errno())}")
    os.close(fd)
if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(RESTRICT_SELF, ruleset, 0) != 0:
    sys.exit(f"landlock_restrict_self: {os.strerror(ctypes.get_errno())}")
os.execvp(sys.argv[split + 1], sys.argv[split + 1 :])
"""

# Runs a command under BOTH Landlock (writes allowed only beneath listed paths, so `.git`
# is kernel-enforced read-only) AND seccomp BPF (`connect(2)` returns kernel `EPERM`,
# reproducing Codex bwrap/seccomp network isolation with zero direct sandbox egress).
SECCOMP_LANDLOCK_EXEC = """# seccomp_landlock_exec.py PATH... -- CMD...
import ctypes
import os
import platform
import struct
import sys

CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
WRITE_FILE = 1 << 1
DIR_WRITES = sum(1 << b for b in (4, 5, 6, 7, 8, 9, 10, 11, 12))
REFER, TRUNCATE = 1 << 13, 1 << 14
SYS_CONNECT = {"x86_64": 42, "aarch64": 203}.get(platform.machine())
if SYS_CONNECT is None:
    sys.exit(f"unsupported arch for seccomp test: {platform.machine()}")

libc = ctypes.CDLL(None, use_errno=True)
abi = libc.syscall(CREATE_RULESET, None, 0, 1)
if abi < 1:
    sys.exit(f"landlock unavailable: {os.strerror(ctypes.get_errno())}")
file_rights = WRITE_FILE | (TRUNCATE if abi >= 3 else 0)
dir_rights = file_rights | DIR_WRITES | (REFER if abi >= 2 else 0)
attr = struct.pack("Q", dir_rights)
ruleset = libc.syscall(CREATE_RULESET, attr, len(attr), 0)
if ruleset < 0:
    sys.exit(f"landlock_create_ruleset: {os.strerror(ctypes.get_errno())}")
split = sys.argv.index("--")
for path in sys.argv[1:split]:
    fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    rights = dir_rights if os.path.isdir(path) else file_rights
    rule = struct.pack("=Qi", rights, fd)
    if libc.syscall(ADD_RULE, ruleset, 1, rule, 0) != 0:
        sys.exit(f"landlock_add_rule {path}: {os.strerror(ctypes.get_errno())}")
    os.close(fd)
if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(RESTRICT_SELF, ruleset, 0) != 0:
    sys.exit(f"landlock_restrict_self: {os.strerror(ctypes.get_errno())}")

# Install seccomp BPF filter: SYS_connect -> EPERM (errno 1), all else ALLOW.
prog = [
    struct.pack("HBBI", 0x20, 0, 0, 0),
    struct.pack("HBBI", 0x15, 0, 1, SYS_CONNECT),
    struct.pack("HBBI", 0x06, 0, 0, 0x00050001),
    struct.pack("HBBI", 0x06, 0, 0, 0x7FFF0000),
]
raw = b"".join(prog)
buf = ctypes.create_string_buffer(raw)
fprog = struct.pack("HP", len(prog), ctypes.addressof(buf))
if libc.prctl(22, 2, fprog, 0, 0) != 0:
    sys.exit(f"prctl seccomp: {os.strerror(ctypes.get_errno())}")
os.execvp(sys.argv[split + 1], sys.argv[split + 1 :])
"""


def _seed_bare_repo(tmp_path: Path, *, real_gate: bool = False) -> Path:
    seed = tmp_path / "seed"
    seed.mkdir()
    cfg = tmp_path / "seed-gitconfig"
    cfg.write_text("[user]\n\tname = Seed\n\temail = seed@example.invalid\n")
    _git_sync(
        seed, "init", "-q", "-b", "main", extra_env={"GIT_CONFIG_GLOBAL": str(cfg)}
    )
    (seed / "README.md").write_text("seed\n")
    gate = "@true"
    if real_gate:
        (seed / "scripts").mkdir()
        for name in REAL_GATE_SCRIPTS:
            src = Path(__file__).resolve().parents[3] / "scripts" / name
            (seed / "scripts" / name).write_bytes(src.read_bytes())
        gate = "python3 scripts/check_changed.py"
    (seed / "Makefile").write_text(f"check-changed:\n\t{gate}\nsecret-scan:\n\t@true\n")
    _git_sync(
        seed,
        "add",
        "README.md",
        "Makefile",
        *(["scripts"] if real_gate else []),
        extra_env={"GIT_CONFIG_GLOBAL": str(cfg)},
    )
    _git_sync(
        seed, "commit", "-q", "-m", "init", extra_env={"GIT_CONFIG_GLOBAL": str(cfg)}
    )
    bare = tmp_path / "bare.git"
    _git_sync(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    return bare


@pytest.mark.parametrize("engine_kind", ["claude", "codex"])
@pytest.mark.parametrize(
    "deliverable,review,expected_states",
    [
        ("pr_merged", "orchestrator", ("done", "in_review")),
        # `pr_open` completes (200) into `in_review` while forge verification is pending.
        ("pr_open", "none", ("succeeded", "in_review")),
        # `pr_green` reads exact-head CI from the fake forge on COMPLETE; acceptance is off.
        ("pr_green", "none", ("succeeded",)),
    ],
)
async def test_mode_a_claude_and_codex_end_to_end_through_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    engine_kind: str,
    deliverable: str,
    review: str,
    expected_states: tuple[str, ...],
) -> None:
    caplog.set_level(logging.DEBUG)
    bare_repo = _seed_bare_repo(tmp_path)
    upstreams = _FakeUpstreams(tmp_path, bare_repo)
    await upstreams.start()

    proxy_port = free_port()
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{proxy_port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)

    try:
        async with app.router.lifespan_context(app):
            mem_store = MemorySecretStore()
            app.state.secrets = mem_store
            app.state.secrets_ok = True
            app.state.pr_checker = PrChecker(
                mem_store, transport=httpx.MockTransport(upstreams.github_api_mock)
            )
            proxy_svc = app.state.credential_proxy
            proxy_svc.resolver._secrets = mem_store

            async def _fake_open_upstream(
                host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await asyncio.open_connection(
                    "127.0.0.1",
                    upstreams.port,
                    ssl=upstreams.ca.client_context(),
                    server_hostname=host,
                )

            async def _fake_connector(
                _scheme: str, host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await _fake_open_upstream(host, 443)

            proxy_svc.server.connect._open_upstream = _fake_open_upstream
            proxy_svc.server.reverse.__self__._connector = _fake_connector

            asgi = httpx.ASGITransport(app=app)
            admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
            boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
            await admin._call(
                "PUT",
                "/projects/demo",
                {"name": "Demo", "repository_url": REPO_URL},
            )
            await admin._call(
                "POST",
                "/projects/demo/integrations",
                {
                    "kind": "forge",
                    "name": "forge",
                    "access": "read_write",
                    "config": {"host": "github.com"},
                    "secret": {"token": REAL_FORGE_TOKEN},
                },
            )
            # The CA host set is fixed at start; reissue it for the new forge host.
            await proxy_svc.prepare()
            await admin._call(
                "PUT",
                "/settings/git.identity",
                {"value": {"name": "Argus Bot", "email": "bot@example.invalid"}},
            )
            if deliverable == "pr_green":
                await admin._call(
                    "PUT",
                    "/settings/review.acceptance",
                    {"value": False},
                )
            if engine_kind == "claude":
                provider = "anthropic"
                adapter = "claude"
                acct_payload = {
                    "name": "claude-key",
                    "provider": "anthropic",
                    "kind": "api_key",
                    "credential": {"api_key": REAL_ANTHROPIC_KEY},
                }
            else:
                provider = "openai"
                adapter = "codex"
                acct_payload = {
                    "name": "openai-key",
                    "provider": "openai",
                    "kind": "api_key",
                    "credential": {
                        "auth_mode": "apikey",
                        "OPENAI_API_KEY": REAL_OPENAI_KEY,
                    },
                }
            await admin._call("POST", "/accounts", acct_payload)
            await admin._call(
                "PUT",
                "/settings/execution.chains",
                {
                    "value": {
                        "version": 1,
                        "difficulties": {
                            "standard": [
                                {
                                    "id": f"worker-{engine_kind}",
                                    "mode": "single",
                                    "runtime": "worker",
                                    "harness": {
                                        "adapter": adapter,
                                        "provider": provider,
                                        "model": {"source": "explicit", "id": MODEL},
                                    },
                                }
                            ]
                        },
                    }
                },
            )
            created = await admin._call(
                "POST",
                "/tasks",
                {
                    "project": "demo",
                    "title": f"Mode A {engine_kind} e2e",
                    "spec": "Push branch and open PR",
                    "required_capabilities": ["repository:write"],
                    "deliverable": deliverable,
                    "review": review,
                    "max_attempts": 1,
                },
            )
            task_id = created["id"]

            ws_root = tmp_path / "workspaces"
            settings = make_settings(
                ARGUS_WORKSPACES_ROOT=str(ws_root),
                ARGUS_BOOTSTRAP_TOKEN=boot["token"],
                ARGUS_KEEP_ALIVE="0",
                ARGUS_PROXY_CA_DIR=str(tmp_path / "worker-ca"),
                ARGUS_WORKER_CODEX_BWRAP="1",
                ARGUS_WORKER_SECCOMP=str(SECCOMP_PROFILE),
            )
            client = ArgusClient(settings.api_url, transport=asgi)
            ca = ProxyCa(settings.proxy_ca_dir)
            await ca.refresh(admin)

            container_root = tmp_path / "container-root"
            shim_bin = tmp_path / "shim-bin"
            _install_container_rootfs(container_root, ca.path, shim_bin, engine_kind)

            docker = _LocalExecDocker(container_root, shim_bin)
            runner = ContainerRunner(
                docker,
                settings.instance_id,
                forbidden_values=[settings.bootstrap_token],
            )
            group_dir = f"{settings.options.workspaces_root}/{settings.instance_id}"
            hooks = NativeAttemptHooks(
                client,
                group_dir=group_dir,
                checkpoint_dir=str(tmp_path / "ckpt"),
                prior_recheck_s=0,
                git_ca_path=CA_CONTAINER_PATH,
                host_git_ca_path=str(ca.path),
                probe_repository=True,
            )
            worker = Worker(
                settings,
                client,
                NativeSessionFactory(),
                runner,
                hooks=hooks,
                ca=ca,
            )
            await worker.run()

            state = await admin._call("GET", f"/tasks/{task_id}")
            assert state["state"] in expected_states, (
                str(state.get("error"))[-1500:],
                state.get("progress_message"),
                state.get("block_reason"),
                state.get("state"),
            )
            assert state["progress_kind"] == "pr_opened"
            assert (
                state["progress_data"]["url"] == "https://github.com/acme/widget/pull/7"
            )

            # The engine's stream reached the live log before the completion.
            live = await admin._call("GET", f"/tasks/{task_id}/log")
            last = "claude finished" if engine_kind == "claude" else "codex started"
            assert ("worker", last) in [(x["source"], x["line"]) for x in live["lines"]]

            # Verify pushed branch exists in the bare repo and PR was created.
            branch = f"argus/task-{task_id[:8]}"
            pushed_sha = _git_sync(bare_repo, "rev-parse", f"refs/heads/{branch}")
            assert len(pushed_sha) == 40
            assert upstreams.pr_created
            assert upstreams.pr_created[0]["head"] == branch

            # Verify no upstream call was ever made for the other repository.
            assert not any(
                "other" in h["path"] and h["host"] in ("github.com", "api.github.com")
                for h in upstreams.hits
            )

            # Verify leases ended with the attempt (cannot be reused after completion).
            assert len(docker.container_envs) == 1
            c_env = docker.container_envs[0]
            for v in FORGE_TOKEN_VARS:
                assert v not in c_env
            proxy_token = c_env["ARGUS_PROXY_TOKEN_ENGINE"]
            async with httpx.AsyncClient(trust_env=False) as raw_http:
                route = "anthropic" if engine_kind == "claude" else "openai"
                r_after = await raw_http.post(
                    f"http://127.0.0.1:{proxy_port}/proxy/{route}/v1/messages",
                    headers={
                        "x-api-key": proxy_token,
                        "Authorization": f"Bearer {proxy_token}",
                    },
                    json={},
                )
                assert r_after.status_code == 401

            # Secret scan across container spec, env files, logs, and task JSON.
            connect_pw = proxy_svc.tokens.connect_password(client.agent_id or "")
            raw_secrets = [
                REAL_ANTHROPIC_KEY,
                REAL_OPENAI_KEY,
                REAL_FORGE_TOKEN,
                ADMIN_TOKEN,
                boot["token"],
            ]
            if client.token:
                raw_secrets.append(client.token)
            scan_blobs = [
                json.dumps(docker.container_envs),
                json.dumps(docker.exec_envs),
                json.dumps(state),
                caplog.text,
                json.dumps(live),
            ]
            scan_blobs.extend(
                f.read_text(errors="replace")
                for f in (container_root / "home").rglob("*")
                if f.is_file()
            )
            combined = "\n".join(scan_blobs)
            for secret in raw_secrets:
                assert secret not in combined
            # The lease CONNECT password is the container's own HTTPS_PROXY userinfo by design
            # (credential-proxy spec); it must not leak anywhere else.
            assert connect_pw not in "\n".join(scan_blobs[2:])

            await admin.aclose()
            await client.aclose()
    finally:
        await upstreams.stop()


async def test_mode_a_codex_readonly_dot_git_commit_and_deliver_pr_green(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Native Codex repository:write regression: tracked edit staged & committed via
    `argus-task commit` + delivered via bridged `argus-task deliver` (with no direct
    network inside the sandboxed child) through the real Credential Proxy to a fake
    forge for `pr_green`, verifying commit contents, attribution, and sandbox wiring.

    The deliver runs with `.git` read-only under Landlock (kernel-enforced, not a mock)
    and the real `scripts/check_changed.py` as its changed-file gate: the gate passes,
    cannot store its pass record, and the push and PR still happen."""
    caplog.set_level(logging.DEBUG)
    bare_repo = _seed_bare_repo(tmp_path, real_gate=True)
    landlock_exec = tmp_path / "landlock_exec.py"
    landlock_exec.write_text(LANDLOCK_EXEC)
    upstreams = _FakeUpstreams(tmp_path, bare_repo)
    await upstreams.start()

    proxy_port = free_port()
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{proxy_port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)

    try:
        async with app.router.lifespan_context(app):
            mem_store = MemorySecretStore()
            app.state.secrets = mem_store
            app.state.secrets_ok = True
            app.state.pr_checker = PrChecker(
                mem_store, transport=httpx.MockTransport(upstreams.github_api_mock)
            )
            proxy_svc = app.state.credential_proxy
            proxy_svc.resolver._secrets = mem_store

            async def _fake_open_upstream(
                host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await asyncio.open_connection(
                    "127.0.0.1",
                    upstreams.port,
                    ssl=upstreams.ca.client_context(),
                    server_hostname=host,
                )

            async def _fake_connector(
                _scheme: str, host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await _fake_open_upstream(host, 443)

            proxy_svc.server.connect._open_upstream = _fake_open_upstream
            proxy_svc.server.reverse.__self__._connector = _fake_connector

            asgi = httpx.ASGITransport(app=app)
            admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
            boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
            await admin._call(
                "PUT",
                "/projects/demo",
                {"name": "Demo", "repository_url": REPO_URL},
            )
            await admin._call(
                "POST",
                "/projects/demo/integrations",
                {
                    "kind": "forge",
                    "name": "forge",
                    "access": "read_write",
                    "config": {"host": "github.com"},
                    "secret": {"token": REAL_FORGE_TOKEN},
                },
            )
            await proxy_svc.prepare()
            await admin._call(
                "PUT",
                "/settings/git.identity",
                {"value": {"name": "Argus Bot", "email": "bot@example.invalid"}},
            )
            await admin._call(
                "PUT",
                "/settings/review.acceptance",
                {"value": False},
            )
            await admin._call(
                "POST",
                "/accounts",
                {
                    "name": "openai-key",
                    "provider": "openai",
                    "kind": "api_key",
                    "credential": {
                        "auth_mode": "apikey",
                        "OPENAI_API_KEY": REAL_OPENAI_KEY,
                    },
                },
            )
            await admin._call(
                "PUT",
                "/settings/execution.chains",
                {
                    "value": {
                        "version": 1,
                        "difficulties": {
                            "standard": [
                                {
                                    "id": "worker-codex",
                                    "mode": "single",
                                    "runtime": "worker",
                                    "harness": {
                                        "adapter": "codex",
                                        "provider": "openai",
                                        "model": {"source": "explicit", "id": MODEL},
                                    },
                                }
                            ]
                        },
                    }
                },
            )
            created = await admin._call(
                "POST",
                "/tasks",
                {
                    "project": "demo",
                    "title": "Codex guarded commit pr_green",
                    "spec": "Edit tracked README and deliver via argus-task",
                    "required_capabilities": ["repository:write"],
                    "deliverable": "pr_green",
                    "review": "none",
                    "max_attempts": 1,
                },
            )
            task_id = created["id"]

            ws_root = tmp_path / "workspaces"
            settings = make_settings(
                ARGUS_WORKSPACES_ROOT=str(ws_root),
                ARGUS_BOOTSTRAP_TOKEN=boot["token"],
                ARGUS_KEEP_ALIVE="0",
                ARGUS_PROXY_CA_DIR=str(tmp_path / "worker-ca"),
                ARGUS_WORKER_CODEX_BWRAP="1",
                ARGUS_WORKER_SECCOMP=str(SECCOMP_PROFILE),
            )
            client = ArgusClient(settings.api_url, transport=asgi)
            ca = ProxyCa(settings.proxy_ca_dir)
            await ca.refresh(admin)

            container_root = tmp_path / "container-root"
            shim_bin = tmp_path / "shim-bin"
            _install_container_rootfs(container_root, ca.path, shim_bin, "codex")

            repo_root = Path(__file__).resolve().parent.parent.parent.parent
            argus_task_mjs = repo_root / "packages" / "worker-tools" / "argus-task.mjs"
            command_guard_py = (
                repo_root / "packages" / "worker-tools" / "engines" / "command_guard.py"
            )

            # Replace the codex shim with one that proves:
            # - sandbox_mode = "workspace-write" and narrow writable_roots (never .git)
            # - command_guard rejects core.hooksPath override
            # - argus-task commit + bridged argus-task deliver work with no direct HTTPS_PROXY
            codex_shim = f"""#!{sys.executable}
import json, os, subprocess, sys, tempfile, urllib.request
from pathlib import Path

if sys.argv[1:2] == ["app-server"]:
    home = Path(os.environ["HOME"])
    state_file = home / ".codex" / "trust_state.json"
    for line in sys.stdin:
        msg = json.loads(line)
        mid, method = msg.get("id"), msg.get("method")
        if method == "hooks/list":
            trusted = state_file.exists()
            res = {{"data": [{{"cwd": msg["params"]["cwds"][0], "hooks": [{{
                "eventName": "preToolUse",
                "command": "python3 {GUARD_SCRIPT}",
                "matcher": "Bash",
                "source": "user",
                "sourcePath": {HOOKS_PATH!r},
                "enabled": True,
                "key": "guard-key",
                "trustStatus": "trusted" if trusted else "untrusted",
                "currentHash": "sha256:" + "a" * 64,
            }}]}}]}}
            print(json.dumps({{"id": mid, "result": res}}), flush=True)
        elif method == "initialize":
            print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
        elif method == "config/batchWrite":
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text("trusted")
            print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
    sys.exit(0)

# Assert Codex sandbox flags and config.toml invariants.
assert "-s" in sys.argv and sys.argv[sys.argv.index("-s") + 1] == "workspace-write", sys.argv
assert "danger-full-access" not in sys.argv, sys.argv
bridge_dir = os.environ["ARGUS_GIT_BRIDGE_DIR"]
cfg = (Path(os.environ["HOME"]) / ".codex" / "config.toml").read_text()
assert 'sandbox_mode = "workspace-write"' in cfg, cfg
assert f'writable_roots = ["{{bridge_dir}}"]' in cfg, cfg
assert ".git" not in cfg, cfg
assert "network_access" not in cfg, cfg

# 1. Verify Mode A model request reaches fake OpenAI upstream through proxy.
base_url = [l for l in cfg.splitlines() if l.startswith("openai_base_url")][0].split("=", 1)[1].strip().strip('"')
token = os.environ["OPENAI_API_KEY"]
req = urllib.request.Request(
    base_url.rstrip("/") + "/v1/responses",
    data=b'{{"model":"gpt","input":"hi"}}',
    headers={{"Authorization": f"Bearer {{token}}", "Content-Type": "application/json"}},
    method="POST",
)
with urllib.request.urlopen(req, timeout=10) as r:
    assert r.status == 200

# 2. Verify command_guard.py still blocks core.hooksPath override.
guard_res = subprocess.run(
    [sys.executable, {str(command_guard_py)!r}],
    input=json.dumps({{"tool_name": "Bash", "tool_input": {{"command": "git -c core.hooksPath=/tmp/x commit -m hi"}}}}),
    capture_output=True, text=True, check=True,
)
assert "hooks_path_override" in guard_res.stdout or "core.hooksPath" in guard_res.stdout, guard_res.stdout

# 3. Edit tracked README.md in the task checkout.
Path("README.md").write_text("seed\\nupdated via codex guarded write path\\n")

# 4. Run argus-task with NO direct network env (modeling bwrap --unshare-net).
sandbox_env = {{k: v for k, v in os.environ.items() if k.lower() not in ("https_proxy", "http_proxy")}}

# Before committing, deliver refuses with dirty_worktree and recommends argus-task commit.
dirty = subprocess.run(
    ["node", {str(argus_task_mjs)!r}, "deliver", "--title", "Codex guarded commit PR"],
    env=sandbox_env, capture_output=True, text=True,
)
assert dirty.returncode != 0
assert "dirty_worktree" in dirty.stderr, dirty.stderr
assert "argus-task commit" in dirty.stderr, dirty.stderr

# 5. Stage and commit through the host-validated git bridge.
commit_res = subprocess.run(
    [
        "node", {str(argus_task_mjs)!r}, "commit",
        "--message", "docs: update tracked README via guarded bridge",
        "--path", "README.md",
    ],
    env=sandbox_env, capture_output=True, text=True,
)
assert commit_res.returncode == 0, commit_res.stdout + commit_res.stderr
committed = json.loads(commit_res.stdout)
assert committed["committed"] is True
assert committed["author_name"] == "Argus Bot"
assert committed["author_email"] == "bot@example.invalid"

# 6. From here `.git` is read-only to the sandboxed commands (Landlock), as under bwrap.
writable = [str(p) for p in Path.cwd().iterdir() if p.name != ".git"]
ro_git = [sys.executable, {str(landlock_exec)!r}, *writable, bridge_dir, tempfile.gettempdir(), "/dev", "--"]
record = Path(subprocess.run(
    ["git", "rev-parse", "--git-path", "argus-checked-changes"],
    capture_output=True, text=True, check=True,
).stdout.strip())
probe = subprocess.run([*ro_git, "touch", ".git/argus-probe"], capture_output=True, text=True)
assert probe.returncode != 0 and "Permission denied" in probe.stderr, probe.stderr
# The real changed-file gate passes and says it could not store its pass record.
gate = subprocess.run([*ro_git, "make", "check-changed"], env=sandbox_env, capture_output=True, text=True)
assert gate.returncode == 0, gate.stdout + gate.stderr
assert "check-changed: 1 changed files" in gate.stdout, gate.stdout
assert "pass record not stored (the git dir is read-only)" in gate.stdout, gate.stdout
assert not record.exists()

# 7. Deliver via host bridge (runs pre-push checks locally, syncs & pushes via proxy, opens PR).
with tempfile.NamedTemporaryFile("w", delete=False, suffix=".md") as bf:
    bf.write("Updated tracked README via guarded Codex commit bridge.\\n")
    body_path = bf.name
try:
    deliver_res = subprocess.run(
        [
            *ro_git, "node", {str(argus_task_mjs)!r}, "deliver",
            "--title", "Codex guarded commit PR",
            "--body-file", body_path,
        ],
        env=sandbox_env, capture_output=True, text=True,
    )
finally:
    os.unlink(body_path)
assert deliver_res.returncode == 0, deliver_res.stdout + deliver_res.stderr
delivered = json.loads(deliver_res.stdout)
assert delivered["url"] == "https://github.com/acme/widget/pull/7", delivered
assert delivered["head_sha"] == committed["sha"]
assert not record.exists()

print(json.dumps({{"type": "thread.started", "thread_id": "th-codex-bridge"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Opened https://github.com/acme/widget/pull/7"}}}}))
"""
            p = shim_bin / "codex"
            p.write_text(codex_shim)
            p.chmod(0o755)
            # Ensure argus-task deliver's `gitleaks version` probe passes on CI
            # runners that do not pre-install gitleaks alongside the test Makefile.
            gitleaks_shim = shim_bin / "gitleaks"
            gitleaks_shim.write_text("#!/bin/sh\nexit 0\n")
            gitleaks_shim.chmod(0o755)

            docker = _LocalExecDocker(container_root, shim_bin)
            runner = ContainerRunner(
                docker,
                settings.instance_id,
                forbidden_values=[settings.bootstrap_token],
            )
            group_dir = f"{settings.options.workspaces_root}/{settings.instance_id}"
            hooks = NativeAttemptHooks(
                client,
                group_dir=group_dir,
                checkpoint_dir=str(tmp_path / "ckpt"),
                prior_recheck_s=0,
                git_ca_path=CA_CONTAINER_PATH,
                host_git_ca_path=str(ca.path),
                probe_repository=True,
            )
            worker = Worker(
                settings,
                client,
                NativeSessionFactory(),
                runner,
                hooks=hooks,
                ca=ca,
            )
            await worker.run()

            state = await admin._call("GET", f"/tasks/{task_id}")
            assert state["state"] == "succeeded", (
                str(state.get("error"))[-1500:],
                state.get("progress_message"),
                state.get("block_reason"),
                state.get("state"),
            )
            assert state["progress_kind"] == "pr_opened"
            assert (
                state["progress_data"]["url"] == "https://github.com/acme/widget/pull/7"
            )

            # Verify pushed branch contents and exact attribution in the bare forge repo.
            branch = f"argus/task-{task_id[:8]}"
            pushed_sha = _git_sync(bare_repo, "rev-parse", f"refs/heads/{branch}")
            assert len(pushed_sha) == 40
            assert (
                _git_sync(bare_repo, "show", f"{pushed_sha}:README.md")
                == "seed\nupdated via codex guarded write path"
            )
            assert (
                _git_sync(
                    bare_repo,
                    "log",
                    "-1",
                    "--format=%an <%ae>|%cn <%ce>|%s",
                    pushed_sha,
                )
                == "Argus Bot <bot@example.invalid>|Argus Bot <bot@example.invalid>|docs: update tracked README via guarded bridge"
            )
            commit_body = _git_sync(bare_repo, "show", "-s", "--format=%B", pushed_sha)
            assert "Co-Authored-By" not in commit_body

            # Secret isolation: no raw credentials anywhere in container env, files, or logs.
            combined = "\n".join(
                [
                    json.dumps(docker.container_envs),
                    json.dumps(docker.exec_envs),
                    json.dumps(state),
                    caplog.text,
                ]
            )
            for secret in (
                REAL_OPENAI_KEY,
                REAL_FORGE_TOKEN,
                ADMIN_TOKEN,
                boot["token"],
            ):
                assert secret not in combined

            await admin.aclose()
            await client.aclose()
    finally:
        await upstreams.stop()


async def test_mode_a_codex_mediated_ci_observation_and_pr_ready_under_seccomp_eperm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Controlled-forge E2E under kernel Landlock (RO `.git`) + kernel seccomp
    (`connect(2)` -> `EPERM`), exercising real `argus-task.mjs` CLI entry points:

    1. Reproduces the v0.35.0 failure: direct (unbridged) `argus-task pr-ready` under
       seccomp returns `network_error` (`EPERM`), proving zero direct sandbox egress.
    2. Runs `argus-task commit` -> `argus-task deliver` -> verifies immediate PR binding
       (`pr_opened`) before completion -> `argus-task wait ci --pr 7 --all` observing
       exact-head pending-to-green transitions -> `argus-task pr-ready --pr 7` ready (exit 0).
    3. Verifies negative cases inside the same sandbox: stale `--sha`, wrong `--repository`,
       and mediated `ci-digest` diagnostics on a failed commit SHA.
    4. Finishes in `pr_green` (`state == "succeeded"`) with zero operator reconciliation
       or steering, `ci_passed` milestone via bridge `waiting.json`, and full secret isolation.
    """
    caplog.set_level(logging.DEBUG)
    bare_repo = _seed_bare_repo(tmp_path, real_gate=True)
    sandbox_exec = tmp_path / "seccomp_landlock_exec.py"
    sandbox_exec.write_text(SECCOMP_LANDLOCK_EXEC)
    failed_sha = "d" * 40
    upstreams = _FakeUpstreams(tmp_path, bare_repo)
    # 1st check-run poll happens during `pr_opened` binding; 2nd during `wait ci` poll 1
    # (pending); 3rd during `wait ci` poll 2 (green).
    upstreams.pending_polls_before_green = 2
    upstreams.failed_shas.add(failed_sha)
    await upstreams.start()

    proxy_port = free_port()
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{proxy_port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)

    try:
        async with app.router.lifespan_context(app):
            mem_store = MemorySecretStore()
            app.state.secrets = mem_store
            app.state.secrets_ok = True
            app.state.pr_checker = PrChecker(
                mem_store, transport=httpx.MockTransport(upstreams.github_api_mock)
            )
            proxy_svc = app.state.credential_proxy
            proxy_svc.resolver._secrets = mem_store

            async def _fake_open_upstream(
                host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await asyncio.open_connection(
                    "127.0.0.1",
                    upstreams.port,
                    ssl=upstreams.ca.client_context(),
                    server_hostname=host,
                )

            async def _fake_connector(
                _scheme: str, host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await _fake_open_upstream(host, 443)

            proxy_svc.server.connect._open_upstream = _fake_open_upstream
            proxy_svc.server.reverse.__self__._connector = _fake_connector

            asgi = httpx.ASGITransport(app=app)
            admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
            boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
            await admin._call(
                "PUT",
                "/projects/demo",
                {"name": "Demo", "repository_url": REPO_URL},
            )
            await admin._call(
                "POST",
                "/projects/demo/integrations",
                {
                    "kind": "forge",
                    "name": "forge",
                    "access": "read_write",
                    "config": {"host": "github.com"},
                    "secret": {"token": REAL_FORGE_TOKEN},
                },
            )
            await proxy_svc.prepare()
            await admin._call(
                "PUT",
                "/settings/git.identity",
                {"value": {"name": "Argus Bot", "email": "bot@example.invalid"}},
            )
            await admin._call(
                "PUT",
                "/settings/review.acceptance",
                {"value": False},
            )
            await admin._call(
                "PUT",
                "/settings/review.forge_agentic",
                {"value": False},
            )
            await admin._call(
                "POST",
                "/accounts",
                {
                    "name": "openai-key",
                    "provider": "openai",
                    "kind": "api_key",
                    "credential": {
                        "auth_mode": "apikey",
                        "OPENAI_API_KEY": REAL_OPENAI_KEY,
                    },
                },
            )
            await admin._call(
                "PUT",
                "/settings/execution.chains",
                {
                    "value": {
                        "version": 1,
                        "difficulties": {
                            "standard": [
                                {
                                    "id": "worker-codex",
                                    "mode": "single",
                                    "runtime": "worker",
                                    "harness": {
                                        "adapter": "codex",
                                        "provider": "openai",
                                        "model": {"source": "explicit", "id": MODEL},
                                    },
                                }
                            ]
                        },
                    }
                },
            )
            created = await admin._call(
                "POST",
                "/tasks",
                {
                    "project": "demo",
                    "title": "Codex mediated CI observation",
                    "spec": "Commit, deliver, wait ci, pr-ready under seccomp EPERM",
                    "required_capabilities": ["repository:write"],
                    "deliverable": "pr_green",
                    "review": "none",
                    "max_attempts": 1,
                },
            )
            task_id = created["id"]

            ws_root = tmp_path / "workspaces"
            settings = make_settings(
                ARGUS_WORKSPACES_ROOT=str(ws_root),
                ARGUS_BOOTSTRAP_TOKEN=boot["token"],
                ARGUS_KEEP_ALIVE="0",
                ARGUS_PROXY_CA_DIR=str(tmp_path / "worker-ca"),
                ARGUS_WORKER_CODEX_BWRAP="1",
                ARGUS_WORKER_SECCOMP=str(SECCOMP_PROFILE),
            )
            client = ArgusClient(settings.api_url, transport=asgi)
            ca = ProxyCa(settings.proxy_ca_dir)
            await ca.refresh(admin)

            container_root = tmp_path / "container-root"
            shim_bin = tmp_path / "shim-bin"
            _install_container_rootfs(container_root, ca.path, shim_bin, "codex")

            repo_root = Path(__file__).resolve().parent.parent.parent.parent
            argus_task_mjs = repo_root / "packages" / "worker-tools" / "argus-task.mjs"

            codex_shim = f"""#!{sys.executable}
import json, os, subprocess, sys, tempfile, urllib.request
from pathlib import Path

if sys.argv[1:2] == ["app-server"]:
    home = Path(os.environ["HOME"])
    state_file = home / ".codex" / "trust_state.json"
    for line in sys.stdin:
        msg = json.loads(line)
        mid, method = msg.get("id"), msg.get("method")
        if method == "hooks/list":
            trusted = state_file.exists()
            res = {{"data": [{{"cwd": msg["params"]["cwds"][0], "hooks": [{{
                "eventName": "preToolUse",
                "command": "python3 {GUARD_SCRIPT}",
                "matcher": "Bash",
                "source": "user",
                "sourcePath": {HOOKS_PATH!r},
                "enabled": True,
                "key": "guard-key",
                "trustStatus": "trusted" if trusted else "untrusted",
                "currentHash": "sha256:" + "a" * 64,
            }}]}}]}}
            print(json.dumps({{"id": mid, "result": res}}), flush=True)
        elif method == "initialize":
            print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
        elif method == "config/batchWrite":
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text("trusted")
            print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
    sys.exit(0)

if "resume" in sys.argv:
    sys.stderr.write("UNEXPECTED_RESUME: " + sys.stdin.read())
    sys.exit(1)

# Assert Codex sandbox config invariants: workspace-write, narrow bridge root only, no network_access.
bridge_dir = os.environ["ARGUS_GIT_BRIDGE_DIR"]
cfg = (Path(os.environ["HOME"]) / ".codex" / "config.toml").read_text()
assert 'sandbox_mode = "workspace-write"' in cfg, cfg
assert f'writable_roots = ["{{bridge_dir}}"]' in cfg, cfg
assert ".git" not in cfg, cfg
assert "network_access" not in cfg, cfg

# Model turn through Mode A reverse proxy (Codex host/parent side outside child tool bwrap).
base_url = [l for l in cfg.splitlines() if l.startswith("openai_base_url")][0].split("=", 1)[1].strip().strip('"')
token = os.environ["OPENAI_API_KEY"]
req = urllib.request.Request(
    base_url.rstrip("/") + "/v1/responses",
    data=b'{{"model":"gpt","input":"hi"}}',
    headers={{"Authorization": f"Bearer {{token}}", "Content-Type": "application/json"}},
    method="POST",
)
with urllib.request.urlopen(req, timeout=10) as r:
    assert r.status == 200

# Edit tracked README.md, then run every CLI step inside kernel Landlock (RO .git) + seccomp (connect -> EPERM).
Path("README.md").write_text("seed\\nmediated codex ci observation\\n")
writable = [str(p) for p in Path.cwd().iterdir() if p.name != ".git"]
sandbox = [sys.executable, {str(sandbox_exec)!r}, *writable, bridge_dir, tempfile.gettempdir(), "/dev", "--"]

# 1. Commit via host bridge under RO .git + seccomp EPERM.
commit_res = subprocess.run(
    [*sandbox, "node", {str(argus_task_mjs)!r}, "commit", "--message", "docs: mediated ci test", "--path", "README.md"],
    capture_output=True, text=True,
)
assert commit_res.returncode == 0, commit_res.stdout + commit_res.stderr
head_sha = json.loads(commit_res.stdout)["sha"]

# 2. Deliver via host bridge under RO .git + seccomp EPERM.
deliver_res = subprocess.run(
    [*sandbox, "node", {str(argus_task_mjs)!r}, "deliver", "--title", "Mediated CI PR"],
    capture_output=True, text=True,
)
assert deliver_res.returncode == 0, deliver_res.stdout + deliver_res.stderr
delivered = json.loads(deliver_res.stdout)
assert delivered["number"] == 7, delivered
assert delivered["head_sha"] == head_sha, delivered

# 3. Reproduction proof: unbridged direct `pr-ready` under seccomp fails with EPERM.
no_bridge_env = {{k: v for k, v in os.environ.items() if k != "ARGUS_GIT_BRIDGE_DIR"}}
direct_ready = subprocess.run(
    [*sandbox, "node", {str(argus_task_mjs)!r}, "pr-ready", "--pr", "7"],
    env=no_bridge_env, capture_output=True, text=True,
)
assert direct_ready.returncode == 1, direct_ready.stdout + direct_ready.stderr
direct_err = json.loads(direct_ready.stderr.strip().splitlines()[-1])["error"]
assert direct_err["code"] == "network_error", direct_err
assert "EPERM" in direct_err["message"], direct_err

# 4. Mediated `wait ci --pr 7 --all` under RO .git + seccomp EPERM observes pending -> green.
wait_res = subprocess.run(
    [*sandbox, "node", {str(argus_task_mjs)!r}, "wait", "ci", "--pr", "7", "--all", "--max", "30"],
    capture_output=True, text=True,
)
assert wait_res.returncode == 0, wait_res.stdout + wait_res.stderr
waited = json.loads(wait_res.stdout)
assert waited["state"] == "success", waited
assert waited["watched_sha"] == head_sha, waited
assert waited["pr_head_sha"] == head_sha, waited
assert waited["head_matches"] is True, waited

# 5. Mediated `pr-ready --pr 7` under RO .git + seccomp EPERM returns exit 0 ready:true.
ready_res = subprocess.run(
    [*sandbox, "node", {str(argus_task_mjs)!r}, "pr-ready", "--pr", "7"],
    capture_output=True, text=True,
)
assert ready_res.returncode == 0, ready_res.stdout + ready_res.stderr
ready = json.loads(ready_res.stdout)
assert ready["ready"] is True, ready
assert ready["head_sha"] == head_sha, ready
assert ready["reasons"] == [], ready
assert ready["ci"]["state"] == "success", ready

# 6. Negative CLI checks inside the same sandbox:
#    - Stale head never reports success.
stale_res = subprocess.run(
    [*sandbox, "node", {str(argus_task_mjs)!r}, "wait", "ci", "--pr", "7", "--sha", "0" * 40, "--max", "1"],
    capture_output=True, text=True,
)
assert stale_res.returncode == 10, stale_res.stdout + stale_res.stderr
stale = json.loads(stale_res.stdout)
assert stale["head_matches"] is False, stale
assert stale["pr_head_sha"] == head_sha, stale

#    - Wrong repository is rejected with policy_denied.
wrong_repo = subprocess.run(
    [*sandbox, "node", {str(argus_task_mjs)!r}, "pr-ready", "--pr", "7", "--repository", {OTHER_REPO_URL!r}],
    capture_output=True, text=True,
)
assert wrong_repo.returncode == 1, wrong_repo.stdout + wrong_repo.stderr
assert json.loads(wrong_repo.stderr.strip().splitlines()[-1])["error"]["code"] == "policy_denied", wrong_repo.stderr

#    - Failed check diagnostics via mediated `ci-digest --sha <failed_sha>`.
digest_res = subprocess.run(
    [*sandbox, "node", {str(argus_task_mjs)!r}, "ci-digest", "--sha", {failed_sha!r}],
    capture_output=True, text=True,
)
assert digest_res.returncode == 0, digest_res.stdout + digest_res.stderr
digest = json.loads(digest_res.stdout)
assert digest["failed_runs"] == 1, digest
assert "AssertionError: controlled failure" in digest["excerpts"][0]["text"], digest

# Complete WITHOUT repeating the PR URL in final text: proves immediate PR binding from deliver!
print(json.dumps({{"type": "thread.started", "thread_id": "th-codex-mediated"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "CI passed and PR #7 is ready at exact head " + head_sha}}}}))
"""
            p = shim_bin / "codex"
            p.write_text(codex_shim)
            p.chmod(0o755)
            gitleaks_shim = shim_bin / "gitleaks"
            gitleaks_shim.write_text("#!/bin/sh\nexit 0\n")
            gitleaks_shim.chmod(0o755)

            docker = _LocalExecDocker(container_root, shim_bin)
            runner = ContainerRunner(
                docker,
                settings.instance_id,
                forbidden_values=[settings.bootstrap_token],
            )
            group_dir = f"{settings.options.workspaces_root}/{settings.instance_id}"
            hooks = NativeAttemptHooks(
                client,
                group_dir=group_dir,
                checkpoint_dir=str(tmp_path / "ckpt"),
                prior_recheck_s=0,
                git_ca_path=CA_CONTAINER_PATH,
                host_git_ca_path=str(ca.path),
                probe_repository=True,
                relay_interval_s=0.1,
            )
            worker = Worker(
                settings,
                client,
                NativeSessionFactory(),
                runner,
                hooks=hooks,
                ca=ca,
            )
            await worker.run()

            state = await admin._call("GET", f"/tasks/{task_id}")
            assert state["state"] == "succeeded", (
                str(state.get("error"))[-1500:],
                state.get("progress_message"),
                state.get("block_reason"),
                state.get("state"),
            )
            # Pending -> green transition actually ran against the controlled forge.
            branch = f"argus/task-{task_id[:8]}"
            pushed_sha = _git_sync(bare_repo, "rev-parse", f"refs/heads/{branch}")
            assert upstreams.check_run_polls.get(pushed_sha, 0) >= 2

            # PR was bound via immediate `pr_opened` (not completion reconciliation),
            # and `ci_passed` was relayed from the writable bridge `waiting.json` fallback!
            events = await admin._call(
                "GET", f"/events?subject_type=task&subject_id={task_id}"
            )
            event_kinds = [e["kind"] for e in events]
            assert "task.pr_bound" not in event_kinds
            progress_kinds = [
                e["data"].get("kind") for e in events if e["kind"] == "task.progress"
            ]
            assert "pr_opened" in progress_kinds, progress_kinds
            assert "ci_passed" in progress_kinds, progress_kinds

            # No upstream call ever reached the wrong repository.
            assert not any(
                "other" in h["path"] and h["host"] in ("github.com", "api.github.com")
                for h in upstreams.hits
            )

            # Full secret-isolation scan.
            combined = "\n".join(
                [
                    json.dumps(docker.container_envs),
                    json.dumps(docker.exec_envs),
                    json.dumps(state),
                    json.dumps(events),
                    caplog.text,
                ]
            )
            for secret in (
                REAL_OPENAI_KEY,
                REAL_FORGE_TOKEN,
                ADMIN_TOKEN,
                boot["token"],
            ):
                assert secret not in combined

            await admin.aclose()
            await client.aclose()
    finally:
        await upstreams.stop()


async def test_mode_a_codex_read_only_task_cannot_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative E2E: a read-only native Codex task runs with `-s read-only`, has no
    git bridge directory or env var, and `argus-task commit` fails with zero commits."""
    bare_repo = _seed_bare_repo(tmp_path)
    upstreams = _FakeUpstreams(tmp_path, bare_repo)
    await upstreams.start()

    proxy_port = free_port()
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{proxy_port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)

    try:
        async with app.router.lifespan_context(app):
            mem_store = MemorySecretStore()
            app.state.secrets = mem_store
            app.state.secrets_ok = True
            proxy_svc = app.state.credential_proxy
            proxy_svc.resolver._secrets = mem_store

            async def _fake_open_upstream(
                host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await asyncio.open_connection(
                    "127.0.0.1",
                    upstreams.port,
                    ssl=upstreams.ca.client_context(),
                    server_hostname=host,
                )

            async def _fake_connector(
                _scheme: str, host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await _fake_open_upstream(host, 443)

            proxy_svc.server.connect._open_upstream = _fake_open_upstream
            proxy_svc.server.reverse.__self__._connector = _fake_connector

            asgi = httpx.ASGITransport(app=app)
            admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
            boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
            await admin._call(
                "PUT",
                "/projects/demo",
                {"name": "Demo", "repository_url": REPO_URL},
            )
            await admin._call(
                "POST",
                "/projects/demo/integrations",
                {
                    "kind": "forge",
                    "name": "forge",
                    "access": "read_write",
                    "config": {"host": "github.com"},
                    "secret": {"token": REAL_FORGE_TOKEN},
                },
            )
            await proxy_svc.prepare()
            await admin._call(
                "POST",
                "/accounts",
                {
                    "name": "openai-key",
                    "provider": "openai",
                    "kind": "api_key",
                    "credential": {
                        "auth_mode": "apikey",
                        "OPENAI_API_KEY": REAL_OPENAI_KEY,
                    },
                },
            )
            await admin._call(
                "PUT",
                "/settings/execution.chains",
                {
                    "value": {
                        "version": 1,
                        "difficulties": {
                            "standard": [
                                {
                                    "id": "worker-codex",
                                    "mode": "single",
                                    "runtime": "worker",
                                    "harness": {
                                        "adapter": "codex",
                                        "provider": "openai",
                                        "model": {"source": "explicit", "id": MODEL},
                                    },
                                }
                            ]
                        },
                    }
                },
            )
            created = await admin._call(
                "POST",
                "/tasks",
                {
                    "project": "demo",
                    "title": "Read-only Codex inspection",
                    "spec": "Inspect only; no repository:write",
                    "required_capabilities": [],
                    "deliverable": "response",
                    "review": "none",
                    "max_attempts": 1,
                },
            )
            task_id = created["id"]

            ws_root = tmp_path / "workspaces"
            settings = make_settings(
                ARGUS_WORKSPACES_ROOT=str(ws_root),
                ARGUS_BOOTSTRAP_TOKEN=boot["token"],
                ARGUS_KEEP_ALIVE="0",
                ARGUS_PROXY_CA_DIR=str(tmp_path / "worker-ca"),
                ARGUS_WORKER_CODEX_BWRAP="1",
                ARGUS_WORKER_SECCOMP=str(SECCOMP_PROFILE),
            )
            client = ArgusClient(settings.api_url, transport=asgi)
            ca = ProxyCa(settings.proxy_ca_dir)
            await ca.refresh(admin)

            container_root = tmp_path / "container-root"
            shim_bin = tmp_path / "shim-bin"
            _install_container_rootfs(container_root, ca.path, shim_bin, "codex")

            repo_root = Path(__file__).resolve().parent.parent.parent.parent
            argus_task_mjs = repo_root / "packages" / "worker-tools" / "argus-task.mjs"

            ro_shim = f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

if sys.argv[1:2] == ["app-server"]:
    home = Path(os.environ["HOME"])
    state_file = home / ".codex" / "trust_state.json"
    for line in sys.stdin:
        msg = json.loads(line)
        mid, method = msg.get("id"), msg.get("method")
        if method == "hooks/list":
            trusted = state_file.exists()
            res = {{"data": [{{"cwd": msg["params"]["cwds"][0], "hooks": [{{
                "eventName": "preToolUse",
                "command": "python3 {GUARD_SCRIPT}",
                "matcher": "Bash",
                "source": "user",
                "sourcePath": {HOOKS_PATH!r},
                "enabled": True,
                "key": "guard-key",
                "trustStatus": "trusted" if trusted else "untrusted",
                "currentHash": "sha256:" + "a" * 64,
            }}]}}]}}
            print(json.dumps({{"id": mid, "result": res}}), flush=True)
        elif method == "initialize":
            print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
        elif method == "config/batchWrite":
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text("trusted")
            print(json.dumps({{"id": mid, "result": {{}}}}), flush=True)
    sys.exit(0)

assert "-s" in sys.argv and sys.argv[sys.argv.index("-s") + 1] == "read-only", sys.argv
assert "ARGUS_GIT_BRIDGE_DIR" not in os.environ
cfg = (Path(os.environ["HOME"]) / ".codex" / "config.toml").read_text()
assert 'sandbox_mode = "read-only"' in cfg, cfg
assert "writable_roots" not in cfg, cfg

head_before = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
commit_res = subprocess.run(
    ["node", {str(argus_task_mjs)!r}, "commit", "--message", "forbidden commit", "--all"],
    capture_output=True, text=True,
)
assert commit_res.returncode != 0
assert "prerequisite_missing" in commit_res.stderr, commit_res.stderr
head_after = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
assert head_after == head_before

print(json.dumps({{"type": "thread.started", "thread_id": "th-codex-ro"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Read-only inspection complete."}}}}))
"""
            p = shim_bin / "codex"
            p.write_text(ro_shim)
            p.chmod(0o755)

            docker = _LocalExecDocker(container_root, shim_bin)
            runner = ContainerRunner(
                docker,
                settings.instance_id,
                forbidden_values=[settings.bootstrap_token],
            )
            group_dir = f"{settings.options.workspaces_root}/{settings.instance_id}"
            hooks = NativeAttemptHooks(
                client,
                group_dir=group_dir,
                checkpoint_dir=str(tmp_path / "ckpt"),
                prior_recheck_s=0,
                git_ca_path=CA_CONTAINER_PATH,
                host_git_ca_path=str(ca.path),
                probe_repository=True,
            )
            worker = Worker(
                settings,
                client,
                NativeSessionFactory(),
                runner,
                hooks=hooks,
                ca=ca,
            )
            await worker.run()

            state = await admin._call("GET", f"/tasks/{task_id}")
            assert state["state"] == "succeeded", state
            assert not (Path(group_dir) / "argus-task-git-bridge").exists()
            assert not upstreams.pr_created

            await admin.aclose()
            await client.aclose()
    finally:
        await upstreams.stop()


async def test_unservable_cursor_api_key_lease_fails_over_cleanly_in_execution_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cursor api_key alternative advances execution chain cleanly to Claude Mode A
    without burning attempts or leaking secrets."""
    caplog.set_level(logging.DEBUG)
    proxy_port = free_port()
    cursor_secret = "key_cursor_raw_secret_never_exposed"
    anthropic_secret = "sk-ant-api03-chain-fallback-secret"
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{proxy_port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)

    async with app.router.lifespan_context(app):
        mem_store = MemorySecretStore()
        app.state.secrets = mem_store
        app.state.secrets_ok = True
        app.state.credential_proxy.resolver._secrets = mem_store

        asgi = httpx.ASGITransport(app=app)
        admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
        boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
        await admin._call("PUT", "/projects/demo", {"name": "Demo"})
        await admin._call(
            "POST",
            "/accounts",
            {
                "name": "ant-1",
                "provider": "anthropic",
                "kind": "api_key",
                "credential": {"api_key": anthropic_secret},
            },
        )
        await admin._call(
            "POST",
            "/accounts",
            {
                "name": "cur-key",
                "provider": "cursor",
                "kind": "api_key",
                "credential": {"api_key": cursor_secret},
            },
        )
        await admin._call(
            "PUT",
            "/settings/execution.chains",
            {
                "value": {
                    "version": 1,
                    "difficulties": {
                        "standard": [
                            {
                                "id": "alt-cursor-key",
                                "mode": "paired",
                                "runtime": "worker",
                                "harness": CLAUDE_SEL,
                                "executor": {
                                    "adapter": "agent",
                                    "provider": "cursor",
                                    "model": {"source": "explicit", "id": MODEL},
                                },
                            },
                            {
                                "id": "alt-claude-only",
                                "mode": "single",
                                "runtime": "worker",
                                "harness": CLAUDE_SEL,
                            },
                        ]
                    },
                }
            },
        )
        created = await admin._call(
            "POST",
            "/tasks",
            {"project": "demo", "title": "failover test", "max_attempts": 1},
        )
        task_id = created["id"]

        settings = make_settings(
            ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
            ARGUS_BOOTSTRAP_TOKEN=boot["token"],
            ARGUS_KEEP_ALIVE="1",
            ARGUS_PROXY_CA_DIR=str(tmp_path / "ca"),
        )
        client = ArgusClient(settings.api_url, transport=asgi)
        ca = ProxyCa(settings.proxy_ca_dir)
        container_root = tmp_path / "container-root"
        shim_bin = tmp_path / "shim-bin"
        # The engine's working directory is the worker's group directory.
        (tmp_path / "ws" / settings.instance_id).mkdir(parents=True)
        (container_root / "home").mkdir(parents=True, exist_ok=True)
        (container_root / "etc" / "claude-code").mkdir(parents=True, exist_ok=True)
        (container_root / "usr" / "local" / "lib" / "argus").mkdir(
            parents=True, exist_ok=True
        )
        (container_root / "etc" / "claude-code" / "managed-settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": f"python3 {GUARD_SCRIPT}",
                                    }
                                ],
                            }
                        ]
                    }
                }
            )
        )
        for gf in GUARD_FILES:
            (container_root / "usr" / "local" / "lib" / "argus" / gf).write_text(
                "# guard\n"
            )
        shim_bin.mkdir(parents=True, exist_ok=True)
        claude_shim = shim_bin / "claude"
        claude_shim.write_text(
            f"#!{sys.executable}\nimport json\n"
            "print(json.dumps({'type':'result','is_error':False,'result':'ok after failover','session_id':'s2'}))\n"
        )
        claude_shim.chmod(0o755)

        docker = _LocalExecDocker(container_root, shim_bin)
        runner = ContainerRunner(docker, settings.instance_id)
        worker = Worker(
            settings,
            client,
            NativeSessionFactory(),
            runner,
            ca=ca,
        )

        # Stop after the attempt completes.
        orig_complete = client.complete

        async def stop_after_complete(*a: Any, **kw: Any) -> dict[str, Any]:
            res = await orig_complete(*a, **kw)
            worker.request_stop()
            return res

        client.complete = stop_after_complete  # type: ignore[method-assign] — stop loop cleanly after failover completes
        await worker.run()

        # The unservable Cursor alternative is skipped at claim time: one attempt, on Claude.
        assert worker.tasks_run == 1
        state = await admin._call("GET", f"/tasks/{task_id}")
        assert state["state"] == "succeeded"
        assert state["failures"] == 0
        events = await admin._call(
            "GET", f"/events?subject_type=task&subject_id={task_id}"
        )
        kinds = [e["kind"] for e in events]
        assert "task.execution_route_skipped" in kinds
        assert cursor_secret not in json.dumps(state) + json.dumps(events) + caplog.text
        assert (
            anthropic_secret not in json.dumps(state) + json.dumps(events) + caplog.text
        )
        await admin.aclose()
        await client.aclose()


async def test_worker_env_refusal_blocks_cleanly_on_real_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An EngineError(ENVIRONMENT) (e.g. missing Claude managed settings) sends block
    `worker_env`, never an invalid fail reason that 422s."""
    proxy_port = free_port()
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{proxy_port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)

    async with app.router.lifespan_context(app):
        mem_store = MemorySecretStore()
        app.state.secrets = mem_store
        app.state.secrets_ok = True
        app.state.credential_proxy.resolver._secrets = mem_store

        asgi = httpx.ASGITransport(app=app)
        admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
        boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
        await admin._call("PUT", "/projects/demo", {"name": "Demo"})
        await admin._call(
            "POST",
            "/accounts",
            {
                "name": "ant-1",
                "provider": "anthropic",
                "kind": "api_key",
                "credential": {"api_key": REAL_ANTHROPIC_KEY},
            },
        )
        created = await admin._call(
            "POST",
            "/tasks",
            {"project": "demo", "title": "missing guard", "max_attempts": 1},
        )
        task_id = created["id"]

        settings = make_settings(
            ARGUS_WORKSPACES_ROOT=str(tmp_path / "ws"),
            ARGUS_BOOTSTRAP_TOKEN=boot["token"],
            ARGUS_KEEP_ALIVE="0",
            ARGUS_PROXY_CA_DIR=str(tmp_path / "ca"),
        )
        client = ArgusClient(settings.api_url, transport=asgi)
        ca = ProxyCa(settings.proxy_ca_dir)
        # Empty container root: managed-settings.json is missing, triggering ENVIRONMENT.
        docker = _LocalExecDocker(tmp_path / "empty-root", tmp_path / "empty-bin")
        runner = ContainerRunner(docker, settings.instance_id)
        worker = Worker(settings, client, NativeSessionFactory(), runner, ca=ca)
        await worker.run()

        state = await admin._call("GET", f"/tasks/{task_id}")
        assert state["state"] == "blocked"
        assert state["block_reason"] == "worker_env"
        await admin.aclose()
        await client.aclose()


def _docker_bridge_ip() -> str:
    out = subprocess.run(
        [
            "docker",
            "network",
            "inspect",
            "bridge",
            "--format",
            "{{(index .IPAM.Config 0).Gateway}}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return out


@pytest.mark.skipif(
    os.environ.get("ARGUS_DOCKER_TESTS") != "1",
    reason="set ARGUS_DOCKER_TESTS=1 (needs a Docker daemon and worker-agent image)",
)
async def test_docker_mode_a_git_and_github_api_in_real_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify real `git push` and `argus-github-api` inside the real worker-agent
    container through the host's CredentialProxy over the Docker bridge."""
    image = os.environ.get("ARGUS_WORKER_TEST_IMAGE", "argus-worker-agent:ci")
    bridge = _docker_bridge_ip()
    bare_repo = _seed_bare_repo(tmp_path)
    upstreams = _FakeUpstreams(tmp_path, bare_repo)
    await upstreams.start()

    proxy_port = free_port()
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"{bridge}:{proxy_port}")
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)

    try:
        async with app.router.lifespan_context(app):
            mem_store = MemorySecretStore()
            app.state.secrets = mem_store
            app.state.secrets_ok = True
            proxy_svc = app.state.credential_proxy
            proxy_svc.resolver._secrets = mem_store

            async def _fake_open_upstream(
                host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await asyncio.open_connection(
                    "127.0.0.1",
                    upstreams.port,
                    ssl=upstreams.ca.client_context(),
                    server_hostname=host,
                )

            async def _fake_connector(
                _scheme: str, host: str, _port: int
            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
                return await _fake_open_upstream(host, 443)

            proxy_svc.server.connect._open_upstream = _fake_open_upstream
            proxy_svc.server.reverse.__self__._connector = _fake_connector

            asgi = httpx.ASGITransport(app=app)
            admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
            boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
            await admin._call(
                "PUT",
                "/projects/demo",
                {"name": "Demo", "repository_url": REPO_URL},
            )
            await admin._call(
                "POST",
                "/projects/demo/integrations",
                {
                    "kind": "forge",
                    "name": "forge",
                    "access": "read_write",
                    "config": {"host": "github.com"},
                    "secret": {"token": REAL_FORGE_TOKEN},
                },
            )
            # The CA host set is fixed at start; reissue it for the new forge host.
            await proxy_svc.prepare()
            await admin._call(
                "POST",
                "/accounts",
                {
                    "name": "ant-1",
                    "provider": "anthropic",
                    "kind": "api_key",
                    "credential": {"api_key": REAL_ANTHROPIC_KEY},
                },
            )
            created = await admin._call(
                "POST",
                "/tasks",
                {
                    "project": "demo",
                    "title": "docker container forge test",
                    "required_capabilities": ["repository:write"],
                },
            )

            client = ArgusClient("http://argus.test", transport=asgi)
            await client.register(
                boot["token"], "docker-e2e-worker", ["repository:write"]
            )
            task = await client.claim(["repository:write"], ["anthropic"], 0)
            assert task is not None and task.id == created["id"]

            ca = ProxyCa(tmp_path / "worker-ca")
            await ca.refresh(client)
            ws_root = tmp_path / "ws"
            group_dir = f"{ws_root}/docker-e2e"
            hooks = NativeAttemptHooks(
                client,
                group_dir=group_dir,
                prior_recheck_s=0,
                git_ca_path=CA_CONTAINER_PATH,
                host_git_ca_path=str(ca.path),
            )
            assert await hooks.before_start(task) is None
            assert hooks.workspace is not None
            ws_root.chmod(0o755)
            Path(group_dir).chmod(0o755)
            Path(group_dir, "task-workspaces").chmod(0o755)
            Path(hooks.workspace.path).chmod(0o777)

            env: dict[str, str] = {}
            assert task.engine_lease is not None
            hooks.container_env(task, env, {"engine": task.engine_lease})
            env |= {
                "SSL_CERT_FILE": CA_CONTAINER_PATH,
                "NODE_EXTRA_CA_CERTS": CA_CONTAINER_PATH,
                "ARGUS_GIT_AUTHOR_NAME": "Argus Bot",
                "ARGUS_GIT_AUTHOR_EMAIL": "bot@example.invalid",
            }
            runner = ContainerRunner(SubprocessDocker(), "docker-e2e")
            spec = ContainerSpec(
                name="argus-docker-e2e-1",
                image=image,
                instance_id="docker-e2e",
                task_id=task.id,
                env=env,
                mounts=(Mount(group_dir, group_dir), ca.mount),
                seccomp_profile=None,
                apparmor_profile=None,
                command=("sleep", "120"),
            )
            await runner.start(spec)
            try:
                script = (
                    f"set -euo pipefail\n"
                    f"cd {shlex.quote(hooks.workspace.path)}\n"
                    f"git rev-parse --verify HEAD\n"
                    f"git fetch origin main\n"
                    f"echo 'docker mode a' > docker.txt\n"
                    f"git add docker.txt\n"
                    f"GIT_AUTHOR_NAME='Argus Bot' GIT_AUTHOR_EMAIL='bot@example.invalid' "
                    f"GIT_COMMITTER_NAME='Argus Bot' GIT_COMMITTER_EMAIL='bot@example.invalid' "
                    f"git commit -m 'feat: docker push'\n"
                    f"git push origin HEAD:refs/heads/{hooks.workspace.branch}\n"
                    f"argus-github-api create --title 'Docker PR' --head {hooks.workspace.branch} --base main --body 'ok'\n"
                    f"if git ls-remote {OTHER_REPO_URL} 2>/dev/null; then exit 1; fi\n"
                )
                code, out, err = await SubprocessDocker().run(
                    "exec", spec.name, "bash", "-c", script
                )
                assert code == 0, f"stdout={out}\nstderr={err}"
                assert '"number": 7' in out or '"number":7' in out
                assert (
                    len(
                        _git_sync(
                            bare_repo,
                            "rev-parse",
                            f"refs/heads/{hooks.workspace.branch}",
                        )
                    )
                    == 40
                )
            finally:
                await runner.stop(spec.name, 2)
                await client.leave()
                await admin.aclose()
                await client.aclose()
    finally:
        await upstreams.stop()
