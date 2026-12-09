"""End to end, isolated: Argus delivers an MCP integration to the attempt, the NanoClaw
channel's own installer grants it on the channel's real MCP broker and writes the
session's MCP config, and a client consumes that config against a fake HTTPS Streamable
HTTP MCP server whose private CA this test mints (docs/specs/integrations.spec.md 3.6).
No real MCP server, no real credential.

The channel runs in a node subprocess (test_integration_kubectl_e2e.ChannelHost), its
Argus calls answered by the API's own delivery service. The broker listens on this
host's non-loopback IPv4, as socket mode binds it, so the grant URL names that address
literally. The session's proxy env points at a recording gateway that answers 502: what
it records is what OneCLI would see. The client is curl, which honours HTTP_PROXY and
NO_PROXY as Codex does; with ARGUS_ACCEPTANCE_CODEX_RUNNER naming an installed NanoClaw
runner root (container/agent-runner), the installed Codex provider consumes the same
session config through the same proxy env (tests/e2e/installed-codex-mcp-e2e.ts).

curl, node and a non-loopback IPv4 are required; without one the tests are skipped with
a reason.
"""

import asyncio
import json
import os
import shutil
import socketserver
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest
from api_support import FakeClock
from argus_api.db import Database
from argus_api.errors import ConflictError
from argus_api.integrations import service
from argus_api.secrets import MemorySecretStore
from argus_api.tasks import service as tasks
from test_integration_delivery import TOKEN, deliver, make_task, start
from test_integration_kubectl_e2e import (
    HOST_IP,
    MCP_HOST,
    NATIVE,
    NODE,
    ROOT,
    ChannelHost,
    _dedicated_ipv4,
    _serve,
    _server_tls,
    _world,
)

CURL = shutil.which("curl")
BUN = shutil.which("bun")
CODEX_RUNNER = os.environ.get("ARGUS_ACCEPTANCE_CODEX_RUNNER")
CODEX_RECEIPT = os.environ.get("ARGUS_ACCEPTANCE_CODEX_RECEIPT")
CODEX_E2E = ROOT / "integrations/nanoclaw/tests/e2e/installed-codex-mcp-e2e.ts"
_MISSING = [
    why
    for why, missing in (
        ("curl is the session's MCP client here", CURL is None),
        ("node runs the channel and its broker", NODE is None and not NATIVE),
        ("the broker refuses loopback; no other IPv4 to serve on", HOST_IP is None),
    )
    if missing
]
E2E = pytest.mark.skipif(bool(_MISSING), reason="; ".join(_MISSING))
SERVER = "argus-integration-docs"
POLICY_ERROR = -32003


class FakeMcp(BaseHTTPRequestHandler):
    """Streamable HTTP with JSON answers: two tools, `search` and `delete_all`; 401
    without the bearer. Records (rpc method, tool, Authorization) per request."""

    seen: ClassVar[list[tuple[str, str | None, str | None]]] = []

    def log_message(self, *args) -> None:
        pass

    def _reply(self, code: int, body: dict | None = None) -> None:
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self._reply(405)

    def do_DELETE(self) -> None:
        self._reply(200)

    def do_POST(self) -> None:
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        auth = self.headers.get("Authorization")
        params = msg.get("params") or {}
        self.seen.append((msg.get("method"), params.get("name"), auth))
        if auth != f"Bearer {TOKEN}":
            return self._reply(401)
        if "id" not in msg:
            return self._reply(202)
        method = msg["method"]
        if method in ("initialize", "server/discover"):
            result = {
                "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "fake-docs", "version": "1"},
            }
        elif method == "tools/list":
            schema = {"type": "object", "properties": {"query": {"type": "string"}}}
            result = {
                "tools": [
                    {"name": n, "description": n, "inputSchema": schema}
                    for n in ("search", "delete_all")
                ]
            }
        elif method == "tools/call":
            text = f"found: {json.dumps(params.get('arguments'))}"
            result = {"content": [{"type": "text", "text": text}]}
        else:
            result = {}
        self._reply(200, {"jsonrpc": "2.0", "id": msg["id"], "result": result})


@dataclass
class Upstream:
    url: str
    ca: bytes


@pytest.fixture
def upstream(tmp_path: Path) -> Iterator[Upstream]:
    context, ca = _server_tls(tmp_path / "tls", "mcp")
    FakeMcp.seen = []
    server = ThreadingHTTPServer((_dedicated_ipv4(HOST_IP), 0), FakeMcp)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = _serve(server)
    try:
        yield Upstream(f"https://{MCP_HOST}:{server.server_address[1]}/mcp", ca)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class Gateway(socketserver.ThreadingTCPServer):
    """The session's HTTP(S)_PROXY: records every request head it is sent, answers 502."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), GatewayHandler)
        self.heads: list[bytes] = []

    @property
    def url(self) -> str:
        return f"http://x:onecli-agent-token@127.0.0.1:{self.server_address[1]}"


class GatewayHandler(socketserver.BaseRequestHandler):
    server: Gateway

    def handle(self) -> None:
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.request.recv(4096)
            if not chunk:
                break
            head += chunk
        self.server.heads.append(head)
        self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")


@pytest.fixture
def gateway() -> Iterator[Gateway]:
    server = Gateway()
    thread = _serve(server)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _proxy_env(gateway: Gateway, direct: list[str] | None) -> dict[str, str]:
    """The session's env: every request through the gateway, except NO_PROXY's hosts."""
    env = {"PATH": os.environ["PATH"]}
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env[name] = gateway.url
    if direct is not None:
        no_proxy = ",".join(["127.0.0.1", "localhost", *direct])
        env["NO_PROXY"] = env["no_proxy"] = no_proxy
    return env


async def rpc(url: str, env: dict[str, str], method: str, **params) -> tuple[int, dict]:
    """One JSON-RPC request with curl, as a Streamable HTTP client sends it."""
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    proc = await asyncio.create_subprocess_exec(
        CURL or "curl",
        "-sS",
        "-o",
        "-",
        "-w",
        "\n%{http_code}",
        "-H",
        "Content-Type: application/json",
        "-H",
        "Accept: application/json, text/event-stream",
        "--data",
        json.dumps(body),
        url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, _ = await proc.communicate()
    text, _, code = out.decode().rpartition("\n")
    return int(code), json.loads(text) if text.strip() else {}


async def _mcp(
    db: Database, store: MemorySecretStore, clock: FakeClock, url: str
) -> str:
    """An active, validated read-only integration allowing `search` at `url` (the API
    refuses non-443 test hosts at create, so the url is set behind its back). The
    broker caps its grant at the credential's expiry on the worker's real clock, so
    Argus's clock starts at real time here."""
    clock.now = datetime.now(UTC)
    body = service.IntegrationCreate.model_validate(
        {
            "kind": "mcp",
            "name": "docs",
            "config": {"url": f"https://{MCP_HOST}/mcp", "tools": ["search"]},
            "secret": {"token": TOKEN},
            "expires_at": clock.now + timedelta(seconds=60),
        }
    )
    iid = (await service.create(db, store, "demo", body, "admin:test")).id
    async with db.write() as tx:  # validation itself is covered in test_integrations.py
        await tx.conn.execute(
            "UPDATE integrations SET validation = 'ok',"
            " config = json_set(config, '$.url', ?) WHERE id = ?",
            (url, iid),
        )
    return iid


def _session(path: Path) -> dict:
    text = path.read_text()
    assert TOKEN not in text
    return json.loads(text)


async def _installed(
    host: ChannelHost, tmp_path: Path, task_id: str, iid: str, **kw
) -> tuple[dict, str]:
    out = await host.install(tmp_path / "group", task_id, iid, **kw)
    assert out["ok"] is True, out
    assert TOKEN not in json.dumps(out)  # what the channel logs and prompts from
    assert host.session
    entry = _session(host.session)[SERVER]
    return out["installed"], entry["url"]


def _denied(reply: dict, why: str) -> None:
    assert reply["error"]["code"] == POLICY_ERROR, reply
    assert why in reply["error"]["message"], reply


@E2E
@pytest.mark.parametrize("engine", ["anthropic", "openai"])  # Claude, Codex
async def test_the_session_reads_through_the_broker_direct_and_is_refused_elsewhere(
    db: Database,
    clock: FakeClock,
    tmp_path: Path,
    upstream: Upstream,
    gateway: Gateway,
    engine: str,
) -> None:
    store = MemorySecretStore()
    await _world(db, store, "agent-a")
    iid = await _mcp(db, store, clock, upstream.url)
    task_id = await make_task(db, iid)
    await start(db, store, "agent-a")
    session = tmp_path / "mcp_servers.json"
    async with ChannelHost(
        db, store, "agent-a", mcp_ca=upstream.ca, session=session
    ) as host:
        installed, url = await _installed(host, tmp_path, task_id, iid, engine=engine)
        entry = _session(session)[SERVER]
        assert entry["type"] == "http"
        assert url.startswith(f"http://{HOST_IP}:")  # the bind, literally: no DNS
        probes = len(FakeMcp.seen)
        assert probes > 0  # the broker proved TLS, route and credential first

        # Negative control: under the session's proxy env without NO_PROXY the grant
        # URL goes to the gateway, which sees it and refuses; nothing reaches upstream.
        code, _ = await rpc(url, _proxy_env(gateway, None), "initialize")
        assert code == 502
        assert len(gateway.heads) == 1
        assert url.encode() in gateway.heads[0]
        assert len(FakeMcp.seen) == probes
        gateway.heads.clear()

        # The OneCLI session hook puts the session's broker hosts in NO_PROXY.
        direct = await host.direct_hosts(json.dumps(_session(session)), tmp_path)
        assert direct == [HOST_IP]
        env = _proxy_env(gateway, direct)
        code, init = await rpc(url, env, "initialize", protocolVersion="2025-03-26")
        assert code == 200, init
        assert init["result"]["capabilities"] == {"tools": {}}  # tools only
        _, listed = await rpc(url, env, "tools/list")
        assert [t["name"] for t in listed["result"]["tools"]] == ["search"]
        _, found = await rpc(url, env, "tools/call", name="search", arguments={"q": 1})
        assert found["result"]["content"][0]["text"] == 'found: {"q": 1}'
        _, refused = await rpc(url, env, "tools/call", name="delete_all", arguments={})
        _denied(refused, "not in this integration's allowlist")
        _, refused = await rpc(url, env, "resources/list")
        _denied(refused, "method resources/list is not allowed")
        assert ("tools/call", "delete_all", f"Bearer {TOKEN}") not in FakeMcp.seen
        assert ("tools/call", "search", f"Bearer {TOKEN}") in FakeMcp.seen
        assert {auth for _, _, auth in FakeMcp.seen} == {f"Bearer {TOKEN}"}
        assert gateway.heads == []

        # A guessed grant is unknown (404, never 401: no OAuth flow starts).
        guessed = url.rpartition("/")[0] + "/" + "A" * 43
        assert (await rpc(guessed, env, "tools/list"))[0] == 404

        # Expired: refused at the next request, before the channel's recheck, which
        # then removes the server from the session and drops the grant.
        clock.advance(61)
        with pytest.raises(ConflictError):
            await deliver(db, store, task_id, iid, agent="agent-a")
        seen = len(FakeMcp.seen)
        _, refused = await rpc(url, env, "tools/call", name="search", arguments={})
        _denied(refused, "no longer delivers this integration")
        assert len(FakeMcp.seen) == seen
        out = await host.recheck(tmp_path / "group", installed)
        assert out["state"] == "removed"
        assert _session(session) == {}
        assert (await rpc(url, env, "tools/list"))[0] == 404
    assert all(TOKEN.encode() not in head for head in gateway.heads)


@E2E
async def test_grants_are_fenced_by_attempt_and_end_on_revocation(
    db: Database,
    clock: FakeClock,
    tmp_path: Path,
    upstream: Upstream,
    gateway: Gateway,
) -> None:
    store = MemorySecretStore()
    await _world(db, store, "agent-a")
    iid = await _mcp(db, store, clock, upstream.url)
    task_id = await make_task(db, iid)
    await start(db, store, "agent-a")
    session = tmp_path / "mcp_servers.json"
    async with ChannelHost(
        db, store, "agent-a", mcp_ca=upstream.ca, session=session
    ) as host:
        _, first = await _installed(host, tmp_path, task_id, iid)
        env = _proxy_env(gateway, [HOST_IP])
        await rpc(first, env, "tools/list")
        _, ok = await rpc(first, env, "tools/call", name="search", arguments={})
        assert "result" in ok, ok

        # A new attempt: the old one is refused at once (its lease is gone), and
        # installing the new attempt ends the old grant.
        async with db.write() as tx:
            await tasks.release(tx, task_id, "admin:test", "moved")
        await start(db, store, "agent-a")
        _, refused = await rpc(first, env, "tools/call", name="search", arguments={})
        _denied(refused, "no longer delivers this integration")
        installed, second = await _installed(host, tmp_path, task_id, iid, attempt=2)
        assert second != first
        assert (await rpc(first, env, "tools/list"))[0] == 404
        await rpc(second, env, "tools/list")
        _, ok = await rpc(second, env, "tools/call", name="search", arguments={})
        assert "result" in ok, ok

        # Revoked: refused before the recheck, which removes it from the session.
        await service.revoke(db, store, "demo", iid, "admin:test")
        _, refused = await rpc(second, env, "tools/call", name="search", arguments={})
        _denied(refused, "no longer delivers this integration")
        out = await host.recheck(tmp_path / "group", installed)
        assert out["state"] == "removed"
        assert _session(session) == {}
    assert gateway.heads == []


@E2E
@pytest.mark.skipif(
    NATIVE or not (CODEX_RUNNER and BUN),
    reason="NanoClaw only (the native worker has no TS Codex provider), or opt-in: ARGUS_ACCEPTANCE_CODEX_RUNNER names an installed runner root"
    " (container/agent-runner with the Codex provider) and bun is on PATH",
)
async def test_installed_codex_consumes_the_session_through_the_broker(
    db: Database,
    clock: FakeClock,
    tmp_path: Path,
    upstream: Upstream,
    gateway: Gateway,
) -> None:
    """The installed Codex provider renders the session's MCP config, calls `search`
    through the broker under the session's proxy env, and the gateway sees none of it.
    Negative control first: without the broker host in NO_PROXY the call fails and the
    gateway is sent the grant URL (Codex 0.162.1 proxies plain-HTTP MCP)."""
    store = MemorySecretStore()
    await _world(db, store, "agent-a")
    iid = await _mcp(db, store, clock, upstream.url)
    task_id = await make_task(db, iid)
    await start(db, store, "agent-a")
    session = tmp_path / "mcp_servers.json"
    async with ChannelHost(
        db, store, "agent-a", mcp_ca=upstream.ca, session=session
    ) as host:
        _, url = await _installed(host, tmp_path, task_id, iid, engine="openai")
        direct = await host.direct_hosts(json.dumps(_session(session)), tmp_path)

        async def codex(env: dict[str, str], out: Path) -> tuple[int, dict, bytes]:
            proc = await asyncio.create_subprocess_exec(
                BUN or "bun",
                str(CODEX_E2E),
                str(CODEX_RUNNER),
                str(session),
                "search",
                json.dumps({"query": "pods"}),
                "--out",
                str(out),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            printed, _ = await proc.communicate()
            assert proc.returncode is not None
            return proc.returncode, json.loads(out.read_text()), printed

        proxied = tmp_path / "proxied.json"
        code, receipt, printed = await codex(_proxy_env(gateway, []), proxied)
        assert code == 1, printed
        assert any(url.encode() in head for head in gateway.heads)
        gateway.heads.clear()

        searches = FakeMcp.seen.count(("tools/call", "search", f"Bearer {TOKEN}"))
        out = Path(CODEX_RECEIPT) if CODEX_RECEIPT else tmp_path / "codex.json"
        code, receipt, printed = await codex(_proxy_env(gateway, direct), out)
        assert code == 0, printed
        assert receipt["status"] == "passed", receipt
        [call] = receipt["toolCalls"]
        assert (call["server"], call["tool"], call["status"]) == (
            SERVER,
            "search",
            "completed",
        )
        assert call["result"] == 'found: {"query": "pods"}'
        assert (
            FakeMcp.seen.count(("tools/call", "search", f"Bearer {TOKEN}"))
            == searches + 1
        )
        # Codex sends its own traffic (e.g. git to github.com) to the gateway; none of
        # it names the broker.
        broker = url.split("/")[2].encode()
        assert not any(broker in head for head in gateway.heads), gateway.heads
        for text in (out.read_text(), printed.decode()):
            assert TOKEN not in text
            assert url not in text  # the grant is a bearer: never in a receipt or log
