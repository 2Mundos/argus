"""BridgeClaudeEngine (custom and local harnesses) and LocalForward tests."""

import asyncio
import json
import os
import shutil
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_core.custom_accounts import LeaseSettings
from argus_core.tasks import ClaimedTask
from argus_worker.runner import ContainerSpec, build_run_args, check_env
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.bridge import (
    BRIDGE_DIR,
    BridgeClaudeEngine,
    LocalForward,
    needs_host_gateway,
)
from argus_worker.sessions.engine import EngineSession
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.wiring import (
    CUSTOM_PLACEHOLDER,
    LOCAL_PLACEHOLDER,
    ProxySettings,
)
from worker_support import task_json

ROOT = Path(__file__).resolve().parents[4]
ENGINES_DIR = ROOT / "packages" / "worker-tools" / "engines"
MANAGED_SETTINGS_FILE = ENGINES_DIR / "claude-managed-settings.json"
NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)


class FakeExec:
    def __init__(self, handler) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, str], str | None]] = []
        self.files: dict[str, tuple[str, str]] = {}
        self.opaque: set[str] = set()
        self.handler = handler

    def allow(self, values: Collection[str]) -> None:
        self.opaque |= set(values)

    async def write_file(self, path: str, content: str, mode: str = "600") -> None:
        self.files[path] = (content, mode)

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        cwd: str | None = None,
        on_stdout: Any = None,
    ) -> ExecResult:
        env_dict = dict(env or {})
        check_env(env_dict, (), self.opaque)
        self.calls.append((tuple(argv), env_dict, stdin))
        return await self.handler(tuple(argv), env_dict, stdin)


def _custom_lease() -> AccountLease:
    return AccountLease(
        lease_id="lease-cust",
        account_id="acct-cust",
        name="openrouter",
        provider="custom",
        kind=AccountKind.API_KEY,
        role="engine",
        credential={},
        settings=LeaseSettings(
            base_url="http://172.17.0.1:10256/proxy/custom/lease-cust/v1",
            label="openrouter",
            model="qwen/qwen3-coder",
            provider={"order": ["novita"]},
        ),
        proxy=ProxyDelivery(
            token="pt-custom",
            base_url="http://172.17.0.1:10256/proxy/custom/lease-cust/v1",
        ),
    )


def _local_lease(base_url: str = "http://host.docker.internal:11434") -> AccountLease:
    return AccountLease(
        lease_id="lease-loc",
        account_id="acct-loc",
        name="strata",
        provider="local",
        kind=AccountKind.API_KEY,
        role="engine",
        credential={
            "base_url": base_url,
            "model": "qwen3.8-flash",
            "context_tokens": 65536,
        },
        proxy=None,
    )


async def test_custom_bridge_wires_opaque_token_and_launches_with_bridge_key(
    tmp_path: Path,
) -> None:
    managed = MANAGED_SETTINGS_FILE.read_text()
    bridge_proc: asyncio.subprocess.Process | None = None
    upstream_reqs: list[tuple[str, str, dict]] = []

    async def handle_upstream(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raw = await reader.read(65536)
        head, _, body = raw.decode().partition("\r\n\r\n")
        auth = ""
        for line in head.splitlines():
            if line.lower().startswith("authorization:"):
                auth = line.split(":", 1)[1].strip()
        upstream_reqs.append((head.splitlines()[0], auth, json.loads(body)))
        resp_body = json.dumps(
            {
                "id": "chatcmpl-1",
                "model": "qwen/qwen3-coder",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "bridge ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            }
        ).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(resp_body)}\r\nConnection: close\r\n\r\n".encode()
            + resp_body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle_upstream, "127.0.0.1", 0)
    up_port = server.sockets[0].getsockname()[1]
    lease = _custom_lease()
    assert lease.settings is not None
    up_url = f"http://127.0.0.1:{up_port}/v1"
    lease = lease.model_copy(
        update={
            "settings": lease.settings.model_copy(update={"base_url": up_url}),
            "proxy": ProxyDelivery(token="pt-custom", base_url=up_url),
        }
    )

    async def handler(argv, env, stdin):
        nonlocal bridge_proc
        if argv[0] == "sh" and "managed-settings.json" in argv[2]:
            return ExecResult(0, managed, "")
        if argv[0] == "sh" and "runner.mjs" in argv[2]:
            # Run the real Node bridge in tmp_path to verify end-to-end launch + auth!
            bridge_file = tmp_path / "bridge.mjs"
            runner_file = tmp_path / "runner.mjs"
            bridge_file.write_text(ex.files[f"{BRIDGE_DIR}/bridge.mjs"][0])
            runner_file.write_text(ex.files[f"{BRIDGE_DIR}/runner.mjs"][0])
            port_file = tmp_path / "port"
            bridge_proc = await asyncio.create_subprocess_exec(
                shutil.which("node") or "node",
                str(runner_file),
                str(port_file),
                cwd=str(tmp_path),
                env={
                    "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                    **env,
                },
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            while not port_file.exists() or not port_file.read_text().strip():
                await asyncio.sleep(0)
            return ExecResult(0, port_file.read_text().strip() + "\n", "")
        if argv[0] == "claude":
            # Verify the bridge refuses missing key and translates with valid key.
            async with httpx.AsyncClient(trust_env=False) as http:
                bad = await http.post(
                    f"{env['ANTHROPIC_BASE_URL']}/v1/messages",
                    json={
                        "model": "x",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert bad.status_code == 401
                key_name, _, key_val = env["ANTHROPIC_CUSTOM_HEADERS"].partition(":")
                good = await http.post(
                    f"{env['ANTHROPIC_BASE_URL']}/v1/messages",
                    headers={key_name.strip(): key_val.strip()},
                    json={
                        "model": "x",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert good.status_code == 200
                assert good.json()["content"][0]["text"] == "bridge ok"
            return ExecResult(
                0,
                json.dumps(
                    {"type": "result", "is_error": False, "result": "bridge ok"}
                ),
                "",
            )
        return ExecResult(1, "", "unexpected")

    ex = FakeExec(handler)
    try:
        session = EngineSession(
            BridgeClaudeEngine("custom"),
            ClaimedTask.model_validate(task_json()),
            model=None,
        )
        session.attach(
            SessionContext(
                exec=ex,
                leases={"engine": lease},
                workdir="/ws/inst-1",
                proxy=ProxySettings(),
                engines_dir=ENGINES_DIR,
                now=lambda: NOW,
            )
        )
        await session.start(ClaimedTask.model_validate(task_json()), {})
        directive = await session.next_directive()
        assert directive is not None and directive.kind == "complete"
        assert session.env["ANTHROPIC_AUTH_TOKEN"] == CUSTOM_PLACEHOLDER
        assert session.env["ARGUS_CUSTOM_HARNESS"] == "1"
        assert session.env["ANTHROPIC_MODEL"] == "qwen/qwen3-coder"
        assert "ARGUS_ACCOUNT_API_KEY" not in session.env
        assert upstream_reqs[0][1] == "Bearer pt-custom"
        assert upstream_reqs[0][2]["provider"] == {"order": ["novita"]}
    finally:
        if bridge_proc is not None:
            bridge_proc.terminate()
            await bridge_proc.wait()
        server.close()
        await server.wait_closed()


def test_custom_bridge_parse_classifies_402_429_as_quota_and_401_as_auth() -> None:
    eng = BridgeClaudeEngine("custom")
    r429 = eng.parse(
        ExecResult(
            1,
            json.dumps(
                {
                    "type": "result",
                    "is_error": True,
                    "result": "API Error: 429 Rate limit (resets 2026-10-21T00:00:00Z)",
                }
            ),
            "",
        ),
        NOW,
    )
    assert r429.kind == "quota"
    assert r429.quota is not None
    assert r429.quota.until == datetime(2026, 10, 21, 0, 0, tzinfo=UTC)

    r402 = eng.parse(
        ExecResult(
            1,
            json.dumps(
                {"type": "result", "is_error": True, "result": "402 Payment required"}
            ),
            "",
        ),
        NOW,
    )
    assert r402.kind == "quota"

    r401 = eng.parse(
        ExecResult(
            1,
            json.dumps(
                {
                    "type": "result",
                    "is_error": True,
                    "result": "API Error: 401 Unauthorized",
                }
            ),
            "",
        ),
        NOW,
    )
    # Per argus_core.quota, HTTP 401 for custom is auth_expired (rotates the account).
    assert r401.kind == "quota"
    assert r401.quota is not None
    assert r401.quota.code == "auth_expired"

    r403 = eng.parse(
        ExecResult(
            1,
            json.dumps(
                {
                    "type": "result",
                    "is_error": True,
                    "result": "API Error: 403 Forbidden",
                }
            ),
            "",
        ),
        NOW,
    )
    assert r403.kind == "auth"


def test_local_bridge_is_quota_exempt_and_adds_host_gateway() -> None:
    lease = _local_lease()
    assert needs_host_gateway(lease) is True
    assert needs_host_gateway(_local_lease("http://127.0.0.1:11434")) is False
    args = build_run_args(
        ContainerSpec(
            name="c-loc",
            image="argus-worker-agent:test",
            instance_id="inst-1",
            task_id="t1",
            host_gateway=needs_host_gateway(lease),
        )
    )
    assert "--add-host" in args
    assert "host.docker.internal:host-gateway" in args

    eng = BridgeClaudeEngine("local")
    w = eng.wiring(
        lease,
        SessionContext(
            exec=FakeExec(lambda *_: ExecResult(0, "", "")),
            leases={"engine": lease},
            workdir="/ws",
        ),
    )
    check_env(w.env, (), w.opaque)
    assert w.env["ANTHROPIC_BASE_URL"] == "http://host.docker.internal:11434"
    assert w.env["ANTHROPIC_AUTH_TOKEN"] == LOCAL_PLACEHOLDER
    assert w.env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "65536"
    assert w.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == str(int(65536 * 0.7))
    assert w.env["ANTHROPIC_MODEL"] == "qwen3.8-flash"
    assert "host.docker.internal" in w.env["NO_PROXY"]
    assert "ARGUS_ACCOUNT_API_KEY" not in w.env

    # Local never marks quota exhausted.
    local_err = eng.parse(
        ExecResult(
            1,
            json.dumps(
                {
                    "type": "result",
                    "is_error": True,
                    "result": "You've hit your session limit · resets 2am (UTC)",
                }
            ),
            "",
        ),
        NOW,
    )
    assert local_err.kind == "fail"
    assert local_err.quota is None


async def test_local_forward_relays_tcp_traffic_to_loopback() -> None:
    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        data = await reader.read(1024)
        writer.write(b"echo:" + data)
        await writer.drain()
        writer.close()

    backend = await asyncio.start_server(echo, "127.0.0.1", 0)
    port = backend.sockets[0].getsockname()[1]
    fwd = LocalForward(port, bind_host="127.0.0.1")
    # Bind ephemeral port by listening on 0 and verifying forward piping directly:
    server = await asyncio.start_server(fwd._serve, "127.0.0.1", 0)
    fwd_port = server.sockets[0].getsockname()[1]
    try:
        r, w = await asyncio.open_connection("127.0.0.1", fwd_port)
        w.write(b"ping")
        await w.drain()
        assert await r.read(1024) == b"echo:ping"
        w.close()
    finally:
        server.close()
        await server.wait_closed()
        backend.close()
        await backend.wait_closed()
