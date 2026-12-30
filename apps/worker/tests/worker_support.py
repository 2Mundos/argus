"""Shared fakes for the worker tests: an in-memory Argus API, a stub Docker CLI."""

import asyncio
import json
import re
import socket
from collections.abc import Callable
from typing import Any

import httpx2 as httpx
from argus_worker.api_client import ArgusClient
from argus_worker.config import WorkerSettings
from argus_worker.loop import Worker
from argus_worker.proxy_ca import ProxyCa
from argus_worker.runner import ContainerRunner
from argus_worker.sessions.base import ScriptedFactory, ScriptedSession

AGENT_TOKEN = "agent-secret-token"
BOOTSTRAP = "bootstrap-secret-token"
PROXY_TOKEN = "pt-engine"
CA_PEM = "-----BEGIN CERTIFICATE-----\nTESTCA\n-----END CERTIFICATE-----\n"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def task_json(task_id: str = "t1", attempt: int = 1, **over: Any) -> dict[str, Any]:
    now = "2026-12-09T10:00:00Z"
    base: dict[str, Any] = {
        "id": task_id,
        "parent_id": None,
        "kind": "code",
        "title": "Do it",
        "spec": "spec",
        "acceptance": [],
        "input": {},
        "required_capabilities": [],
        "priority": 0,
        "state": "claimed",
        "requires_approval": False,
        "review": "none",
        "prompt_trust": "orchestrator",
        "assignee_agent_id": "agent-1",
        "lease_expires_at": None,
        "lease_ttl_s": 300,
        "timeout_s": None,
        "timeout_at": None,
        "attempt": attempt,
        "failures": 0,
        "max_attempts": 3,
        "result": None,
        "error": None,
        "block_reason": None,
        "progress_message": None,
        "progress_percent": None,
        "progress_at": None,
        "depends_on": [],
        "project": "demo",
        "knowledge": [],
        "created_by": "admin",
        "created_at": now,
        "updated_at": now,
        "archived_at": None,
        "version": "v1",
    }
    return base | over


def lease_json(
    role: str = "engine",
    account: str | None = None,
    *,
    provider: str = "anthropic",
    connect_url: str | None = None,
) -> dict[str, Any]:
    proxy: dict[str, Any] = {
        "token": f"pt-{role}",
        "base_url": "http://proxy.test/anthropic",
    }
    if connect_url:
        proxy |= {"connect_url": connect_url, "connect_password": "pw"}
    return {
        "lease_id": f"lease-{role}",
        "account_id": account or f"acct-{role}",
        "name": "main",
        "provider": provider,
        "kind": "api_key",
        "role": role,
        "credential": {},
        "proxy": proxy,
    }


def err(
    status: int, code: str, message: str = "nope", details: list[str] | None = None
) -> httpx.Response:
    detail: dict[str, Any] = {"code": code, "message": message}
    if details:
        detail["details"] = details
    return httpx.Response(status, json={"detail": detail})


Reply = httpx.Response | dict[str, Any] | Callable[[dict[str, Any]], Any]


class FakeArgus:
    """Scripted REST API. `on(key, *replies)` queues replies for `METHOD /path`; a
    callable reply is persistent. Every request is recorded in `calls`."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.queue: dict[str, list[Reply]] = {}
        self.on_idle: Callable[[], None] | None = None
        self.hooks: dict[str, Callable[[], None]] = {}

    def on(self, key: str, *replies: Reply) -> None:
        self.queue.setdefault(key, []).extend(replies)

    def seen(self) -> list[str]:
        return [k for k, _ in self.calls]

    def bodies(self, key: str) -> list[dict[str, Any]]:
        return [b for k, b in self.calls if k == key]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        key = f"{request.method} {request.url.path.removeprefix('/api')}"
        if re.match(r"(POST|PUT) /tasks/(?!claim)[^/]+/", key):
            parts = key.split("/")
            if (
                len(parts) == 5
                and parts[3] == "repository"
                and parts[4] == "credential"
            ):
                key = f"{parts[0]}/tasks/{{id}}/repository/credential"
            else:
                key = f"{parts[0]}/tasks/{{id}}/{parts[-1]}"
        try:
            body = json.loads(request.content) if request.content else {}
        except ValueError:
            body = {"raw": request.content.decode("utf-8", errors="replace")}
        if key.endswith("/execution") and body.get("action") == "applied":
            key += (
                " applied"  # the acknowledgement before a session, not a route report
            )
        self.calls.append((key, body))
        reply = self._next(key, body)
        hook = self.hooks.get(key)
        if hook:
            hook()
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    def _next(self, key: str, body: dict[str, Any]) -> Reply:
        queue = self.queue.get(key, [])
        if queue:
            head = queue[0]
            if callable(head):
                return head(body)
            return queue.pop(0)
        return self._default(key, body)

    def _default(self, key: str, body: dict[str, Any]) -> Reply:
        match key:
            case "POST /agents/register":
                return httpx.Response(
                    201,
                    json={
                        "agent": {"id": "agent-1"},
                        "token": AGENT_TOKEN,
                        "heartbeat_interval_s": 30,
                    },
                )
            case "POST /agents/me/heartbeat":
                return {
                    "state": "active",
                    "renewed": [],
                    "rejected": [],
                    "heartbeat_interval_s": 30,
                    "steers": [],
                }
            case "POST /tasks/claim":
                if self.on_idle:
                    self.on_idle()
                return httpx.Response(204)
            case "GET /proxy/ca.pem":
                return httpx.Response(200, text=CA_PEM)
            case "POST /accounts/lease":
                return lease_json(body["role"])
            case "POST /tasks/{id}/repository/credential":
                return {
                    "kind": "forge_proxy",
                    "lease_id": "lease-repository",
                    "integration_id": "int-forge",
                    "name": "forge",
                    "provider": "gitea",
                    "host": "git.example.test",
                    "owner": "org",
                    "repo": "repo",
                    "access": "read_write",
                    "secret_version": 1,
                    "config_version": 1,
                    "proxy": {
                        "token": "pt-repository",
                        "connect_url": "http://agent-1:pw@127.0.0.1:10256",
                        "connect_password": "pw",
                    },
                }
            case "POST /tasks/{id}/ask":
                return {"id": "d1", "paused": True, "pause_reason": "ask"}
            case _ if key.endswith("/exhausted"):
                return {"paused": True, "pause_reason": "quota"}
            case "POST /accounts/release" | "POST /agents/me/leave":
                return httpx.Response(204)
        return {}


def steer_once(
    task_id: str, attempt: int, message: str, resumes: str | None = "quota"
) -> Callable[[dict], dict]:
    """A heartbeat reply that delivers one steer to the first beat holding the lease,
    by default the one that ends a quota pause."""
    sent = False

    def reply(body: dict[str, Any]) -> dict[str, Any]:
        nonlocal sent
        out: dict[str, Any] = {
            "state": "active",
            "renewed": [],
            "rejected": [],
            "heartbeat_interval_s": 30,
            "steers": [],
        }
        held = [x for x in body.get("leases", []) if x["task_id"] == task_id]
        if held and not sent:
            sent = True
            out["steers"] = [
                {
                    "id": "s1",
                    "task_id": task_id,
                    "attempt": attempt,
                    "message": message,
                    "resumes": resumes,
                }
            ]
        return out

    return reply


def heartbeat_reply(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "state": "active",
        "renewed": [],
        "rejected": [],
        "heartbeat_interval_s": 30,
        "steers": [],
    }
    return base | over


async def end_claim(worker: Worker, fake: FakeArgus, ending: str) -> None:
    """End the held claim the way a worker learns of it: a stop signal, or a heartbeat
    that rejects the lease (`claim_rejected`) or declares the agent lost."""
    if ending == "stop":
        worker.request_stop()
        return

    def reply(body: dict[str, Any]) -> dict[str, Any]:
        if ending == "agent_lost":
            return heartbeat_reply(state="lost")
        return heartbeat_reply(
            rejected=[
                {
                    "task_id": x["task_id"],
                    "attempt": x["attempt"],
                    "code": "stale_attempt",
                }
                for x in body.get("leases", [])
            ]
        )

    fake.on("POST /agents/me/heartbeat", reply)
    await worker.beat()


class ScriptedAppServer:
    """An in-memory `DockerProcess` for a Codex app-server. It answers `initialize`
    (id 1) itself and calls `respond(stdin_text)` -> (code, stdout, stderr) when the
    request (id 2) arrives; the stdout lines follow, then EOF."""

    def __init__(self, respond) -> None:
        self.respond = respond
        self.sent: list[str] = []
        self.code = 0
        self.stopped = False
        self._err = ""
        self._out: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, line: str) -> None:
        self.sent.append(line)
        msg = json.loads(line)
        if msg.get("method") == "initialize":
            self._out.put_nowait(json.dumps({"id": 1, "result": {}}))
        elif msg.get("id") == 2:
            self.code, out, self._err = self.respond(
                "".join(m + "\n" for m in self.sent)
            )
            for out_line in out.splitlines():
                self._out.put_nowait(out_line)
            self._out.put_nowait(None)

    async def read_line(self) -> str | None:
        return await self._out.get()

    def stderr_tail(self) -> str:
        return self._err

    async def wait(self) -> int:
        return self.code

    async def stop(self, *, grace: float = 0.0) -> None:
        self.stopped = True


class StubDocker:
    """Records every `docker` call. `wait` blocks until the container is killed
    (SIGTERM only when `honors_sigterm`), or returns an exit code set in `exits`."""

    def __init__(self, *, honors_sigterm: bool = True) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.honors_sigterm = honors_sigterm
        self.exits: dict[str, tuple[int, bool]] = {}
        self.orphans: list[str] = []
        self._released: dict[str, asyncio.Event] = {}
        self.by_id: dict[str, tuple[str, str]] = {}  # id -> (name, instance label)
        self.last_id = ""
        self.running_ids: set[str] = set()  # ids `inspect` reports as running
        self._ids = 0
        self.started: list[str] = []  # ids `docker start` was issued for
        # id -> the daemon's `.Mounts`: each source as it was given, not resolved
        self.mounts: dict[str, list[dict[str, object]]] = {}
        # alters what `inspect` reports for a created container, by its id
        self.tamper: Callable[[str, dict[str, Any]], None] | None = None
        self.launch_by_id: dict[str, str] = {}  # id -> argus.worker.launch token

    def _name(self, ref: str) -> str:
        return self.by_id[ref][0] if ref in self.by_id else ref

    def _event(self, name: str) -> asyncio.Event:
        return self._released.setdefault(name, asyncio.Event())

    def verbs(self) -> list[str]:
        """Docker verbs issued; a session container launch (`create` + `start`) is
        reported as `run`, the one thing most tests ask about."""
        return ["run" if c[0] == "create" else c[0] for c in self.calls]

    def run_args(self) -> list[str]:
        return list(next(c for c in self.calls if c[0] in ("run", "create")))

    async def run(self, *args: str, stdin: str | None = None) -> tuple[int, str, str]:
        self.calls.append(args)
        verb = args[0]
        if verb in ("run", "create"):
            self._ids += 1
            cid = f"{self._ids:064x}"
            binds = [args[i + 1].split(":") for i, a in enumerate(args) if a == "-v"]
            self.mounts[cid] = [
                {
                    "Type": "bind",
                    "Source": b[0],
                    "Destination": b[1],
                    "RW": b[2:] != ["ro"],
                }
                for b in binds
            ]
            if "--name" in args and "--label" in args:
                labels: dict[str, str] = {}
                for j, a in enumerate(args):
                    if a == "--label" and j + 1 < len(args):
                        key, val = args[j + 1].split("=", 1)
                        labels[key] = val
                from argus_worker.runner import INSTANCE_LABEL, LAUNCH_LABEL

                inst = labels.get(INSTANCE_LABEL, "")
                self.by_id[cid] = (args[args.index("--name") + 1], inst)
                if LAUNCH_LABEL in labels:
                    self.launch_by_id[cid] = labels[LAUNCH_LABEL]
                self.last_id = cid
            return 0, cid + "\n", ""
        if verb == "start" and args[-1] in self.by_id:
            self.started.append(args[-1])
            if self._name(args[-1]) not in self.exits:
                self.running_ids.add(args[-1])
            return 0, args[-1] + "\n", ""
        if verb == "wait":
            name = self._name(args[1])
            if name in self.exits:
                return 0, str(self.exits[name][0]), ""
            await self._event(name).wait()
            return 0, "137", ""
        if verb == "kill":
            if args[2] == "SIGKILL" or self.honors_sigterm:
                self._event(self._name(args[3])).set()
                self.running_ids.discard(args[3])
            return 0, "", ""
        if verb == "inspect" and "--type" in args and any(".Mounts" in a for a in args):
            from argus_worker.runner import INSTANCE_LABEL, LAUNCH_LABEL

            cid = args[-1]
            if cid not in self.mounts or cid not in self.by_id:
                return 1, "", f"Error: No such container: {cid}"
            labels = {INSTANCE_LABEL: self.by_id[cid][1]}
            if cid in self.launch_by_id:
                labels[LAUNCH_LABEL] = self.launch_by_id[cid]
            made = {"id": cid, "labels": labels, "mounts": self.mounts[cid]}
            if self.tamper is not None:
                self.tamper(cid, made)
            return 0, json.dumps(made) + "\n", ""
        if verb == "inspect" and "--type" in args:
            from argus_worker.runner import (
                _EXIT_FORMAT,
                _INSPECT_FORMAT,
                LAUNCH_PROOF_FORMAT,
            )

            ref = args[-1]
            cid = next(
                (
                    i
                    for i, (n, _) in self.by_id.items()
                    if ref == n or i.startswith(ref)
                ),
                None,
            )
            if cid is None:
                return 1, "", f"Error: No such container: {ref}"
            name, label = self.by_id[cid]
            fmt = args[args.index("-f") + 1] if "-f" in args else ""
            if fmt == _EXIT_FORMAT:
                code, oom = self.exits.get(name, (137, False))
                running = str(cid in self.running_ids).lower()
                return 0, f"{running}|{code}|{str(oom).lower()}|/{name}\n", ""
            if fmt == LAUNCH_PROOF_FORMAT:
                launch = self.launch_by_id.get(cid, "")
                return 0, f"{cid}|{label}|{launch}\n", ""
            if fmt == _INSPECT_FORMAT:
                running = "true" if cid in self.running_ids else "false"
                return 0, f"{cid}|/{name}|{label}|{running}\n", ""
            running = "true" if cid in self.running_ids else "false"
            return 0, f"{cid}|/{name}|{label}|{running}\n", ""
        if verb == "rm":
            for ref in args[2:]:
                self.by_id.pop(ref, None)
                self.running_ids.discard(ref)
        if verb == "ps":
            return 0, "\n".join(self.orphans) + "\n", ""
        return 0, "", ""


def make_settings(**env: str) -> WorkerSettings:
    base = {
        "ARGUS_URL": "http://argus.test",
        "ARGUS_BOOTSTRAP_TOKEN": BOOTSTRAP,
        "ARGUS_WORKSPACES_ROOT": "/srv/argus/workspaces",
        "ARGUS_AGENT_IMAGE": "argus-agent:test",
        "ARGUS_WORKER_NAME": "w1",
        "ARGUS_NODE_ID": "node-1",
        "ARGUS_WORKER_INSTANCE": "inst-1",
    }
    return WorkerSettings.from_env(base | env)


def make_worker(
    fake: FakeArgus,
    sessions: list[ScriptedSession],
    docker: StubDocker | None = None,
    ca: ProxyCa | None = None,
    **env: str,
) -> tuple[Worker, StubDocker, ScriptedFactory]:
    docker = docker or StubDocker()
    settings = make_settings(**env)
    client = ArgusClient(settings.api_url, transport=fake.transport())
    runner = ContainerRunner(
        docker, settings.instance_id, forbidden_values=[BOOTSTRAP, AGENT_TOKEN]
    )
    factory = ScriptedFactory(sessions)
    worker = Worker(settings, client, factory, runner, ca=ca)
    worker.session_gone_s = 0
    fake.on_idle = worker.request_stop
    return worker, docker, factory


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
