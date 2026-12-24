"""The Custom and Local harnesses: Claude Code over an OpenAI-compatible endpoint.

Claude Code speaks the Anthropic API, so both harnesses run the Claude engine against
`anthropic-openai-bridge.mjs`. Custom runs the bridge inside the container on loopback
with the proxy route `/proxy/custom/<lease_id>` as its upstream and the opaque lease
token as its key. Local needs no secret: it points at the account's URL, and when that
host is `host.docker.internal` a host-side forwarder relays docker0 to the loopback
listener (the container carries `--add-host host.docker.internal:host-gateway`).
"""

import asyncio
import fcntl
import json
import logging
import re
import secrets
import socket
import struct
from datetime import datetime
from urllib.parse import urlsplit

from argus_core.accounts import AccountLease
from argus_core.quota import classify_quota

from argus_worker.sessions import wiring
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.claude import ClaudeEngine
from argus_worker.sessions.engine import ENVIRONMENT, EngineError, Outcome
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.failures import auth_rejected_text
from argus_worker.sessions.wiring import Wiring

log = logging.getLogger("argus_worker")

BRIDGE_DIR = "/tmp/argus-bridge"  # noqa: S108 - a container tmpfs path
BRIDGE_SOURCE = "anthropic-openai-bridge.mjs"
BRIDGE_KEY_HEADER = "x-argus-bridge-key"
DOCKER_HOST_NAME = "host.docker.internal"

RUNNER = """\
import { writeFileSync } from "node:fs";
import { startAnthropicOpenAIBridge } from "./bridge.mjs";
const bridge = await startAnthropicOpenAIBridge({
  settings: JSON.parse(process.env.ARGUS_ACCOUNT_SETTINGS),
  apiKey: process.env.ARGUS_ACCOUNT_API_KEY,
  bridgeKey: process.env.ARGUS_BRIDGE_KEY,
});
writeFileSync(process.argv[2], String(bridge.port));
"""

# Start the runner detached, then wait (bounded, inside the container) for its port file.
LAUNCH = (
    f"cd {BRIDGE_DIR} && rm -f port && "
    '([ -f bridge.pid ] && kill "$(cat bridge.pid)" 2>/dev/null || true) && '
    "(nohup node runner.mjs port >bridge.log 2>&1 </dev/null & echo $! > bridge.pid) && "
    "for i in $(seq 1 100); do [ -s port ] && exec cat port; sleep 0.1; done; "
    "cat bridge.log >&2; exit 1"
)


def bridge_env(url: str, bridge_key: str) -> dict[str, str]:
    """What points Claude Code at the bridge listening on `url`."""
    return {
        "ANTHROPIC_BASE_URL": url,
        "ANTHROPIC_AUTH_TOKEN": wiring.CUSTOM_PLACEHOLDER,
        "ARGUS_ALLOWED_ANTHROPIC_BASE_URL": url,
        "ANTHROPIC_CUSTOM_HEADERS": f"{BRIDGE_KEY_HEADER}: {bridge_key}",
    }


def needs_host_gateway(*leases: AccountLease | None) -> bool:
    """A local lease whose URL names the Docker host needs the container's host alias."""
    for lease in leases:
        if lease is None or lease.provider != "local":
            continue
        if (
            urlsplit(str((lease.credential or {}).get("base_url", ""))).hostname
            == DOCKER_HOST_NAME
        ):
            return True
    return False


def docker0_ipv4() -> str:
    """The IPv4 address of the `docker0` bridge (what `host.docker.internal` resolves to)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        packed = fcntl.ioctl(
            s.fileno(), 0x8915, struct.pack("256s", b"docker0")
        )  # SIOCGIFADDR
    return socket.inet_ntoa(packed[20:24])


class LocalForward:
    """Relay `bind_host:port` to `127.0.0.1:port` on the host, so a container reaches a
    model server that only listens on loopback."""

    def __init__(self, port: int, bind_host: str | None = None) -> None:
        self.port = port
        self.bind_host = bind_host
        self.server: asyncio.Server | None = None

    async def start(self) -> None:
        host = self.bind_host or docker0_ipv4()
        self.server = await asyncio.start_server(self._serve, host, self.port)

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            ur, uw = await asyncio.open_connection("127.0.0.1", self.port)
        except OSError:
            w.close()
            return
        await asyncio.gather(self._pipe(r, uw), self._pipe(ur, w))

    @staticmethod
    async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
        except OSError:
            pass
        finally:
            dst.close()


_API_ERR_PREFIX = re.compile(r"^api error:\s*", re.IGNORECASE)


class BridgeClaudeEngine(ClaudeEngine):
    """Claude Code behind the bridge (`custom`) or straight at a local URL (`local`)."""

    def __init__(self, provider: str) -> None:
        super().__init__()
        self.provider = provider
        self.name = "claude"
        self._lease: AccountLease | None = None
        self._forward: LocalForward | None = None

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        self._lease = lease
        if self.provider == "local":
            w = wiring.local(lease, ctx.proxy)
            w.env.pop("ARGUS_ACCOUNT_API_KEY", None)
            return w
        token, base = wiring._delivery(lease)
        if not base or lease.settings is None:
            raise wiring.WiringError(
                "a custom lease needs its proxy route and settings"
            )
        w = Wiring(env=wiring.base_env(ctx.proxy))
        host = urlsplit(base).hostname
        hosts = ["127.0.0.1", "localhost", "::1", DOCKER_HOST_NAME]
        if host and host not in hosts:
            hosts.append(host)
        no_proxy = ",".join(hosts)
        w.env["NO_PROXY"] = no_proxy
        w.env["no_proxy"] = no_proxy
        w.env["ARGUS_CUSTOM_HARNESS"] = "1"
        if lease.settings.model:
            w.env["ANTHROPIC_MODEL"] = lease.settings.model
        w.opaque.add(token)
        w.opaque.add(wiring.CUSTOM_PLACEHOLDER)
        return w

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        await super().prepare(ctx, env)
        lease = self._lease
        if lease is None:
            raise EngineError(ENVIRONMENT, "worker_env: no lease to wire")
        if self.provider == "local":
            await self._local_forward(lease)
            return
        await self._start_bridge(ctx, env, lease)

    async def _local_forward(self, lease: AccountLease) -> None:
        if not needs_host_gateway(lease):
            return
        port = urlsplit(str((lease.credential or {})["base_url"])).port
        if port is None:
            raise EngineError(ENVIRONMENT, "worker_env: the local base_url has no port")
        await self._close_forward()
        self._forward = LocalForward(port)
        try:
            await self._forward.start()
        except OSError as err:
            self._forward = None
            raise EngineError(
                ENVIRONMENT, f"worker_env: the local forwarder failed: {err}"
            ) from err

    async def _start_bridge(
        self, ctx: SessionContext, env: dict[str, str], lease: AccountLease
    ) -> None:
        if ctx.engines_dir is None or lease.proxy is None or lease.settings is None:
            raise EngineError(
                ENVIRONMENT,
                "worker_env: the bridge source or the proxy route is missing",
            )
        source = (ctx.engines_dir / BRIDGE_SOURCE).read_text()
        bridge_key = secrets.token_hex(16)
        ctx.exec.allow([bridge_key])
        settings = {
            "base_url": lease.proxy.base_url,
            "label": lease.settings.label,
            "model": lease.settings.model,
            "provider": lease.settings.provider,
        }
        await ctx.exec.write_file(f"{BRIDGE_DIR}/bridge.mjs", source, "644")
        await ctx.exec.write_file(f"{BRIDGE_DIR}/runner.mjs", RUNNER, "644")
        launched = await ctx.exec.run(
            ["sh", "-c", LAUNCH],
            env={
                "ARGUS_ACCOUNT_API_KEY": lease.proxy.token,
                "ARGUS_ACCOUNT_SETTINGS": json.dumps(settings),
                "ARGUS_BRIDGE_KEY": bridge_key,
            },
        )
        port = launched.stdout.strip()
        if launched.code != 0 or not port.isdigit():
            raise EngineError(
                ENVIRONMENT, "worker_env: the custom bridge did not start"
            )
        env |= bridge_env(f"http://127.0.0.1:{port}", bridge_key)

    def parse(self, result: ExecResult, now: datetime) -> Outcome:
        o = super().parse(result, now)
        if self.provider == "local":
            if o.kind == "quota":
                return Outcome("fail", o.text, session_id=o.session_id, usage=o.usage)
            return o
        if o.kind in ("fail", "quota"):
            candidate = _API_ERR_PREFIX.sub("", o.text.strip())
            hit = classify_quota(candidate, "custom", now)
            if hit is not None:
                return Outcome(
                    "quota", hit.reason, hit, session_id=o.session_id, usage=o.usage
                )
            if o.kind == "fail" and auth_rejected_text(candidate):
                return Outcome("auth", o.text, session_id=o.session_id, usage=o.usage)
        return o

    async def _close_forward(self) -> None:
        if self._forward is not None:
            await self._forward.close()
            self._forward = None

    async def close(self) -> None:
        await self._close_forward()
