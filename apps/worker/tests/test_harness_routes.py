"""Agy, Muse and Claude-endpoint routes, and a paired one, end to end, offline (native-worker
spec 3.14 and 3.15).

`cli.serve` runs whole: the startup probe, registration with the real in-process API,
the execution-chain claim, the session and its CONNECT traffic through the real
credential proxy to a fake TLS upstream. Only the CLIs are shims, run as local processes
in place of Docker; the Muse shim talks to the probe's fake Meta API as the real 1.4.25
does. All credentials are offline fixtures; no provider is called."""

import asyncio
import json
import os
import shutil
import signal
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_api.secrets import MemorySecretStore
from argus_core.tasks import ClaimedTask
from argus_worker import cli, harness_probe, probe_cache
from argus_worker.api_client import ArgusClient
from argus_worker.config import EXECUTION_CAPABILITIES
from argus_worker.runner import ContainerRunner
from argus_worker.sessions.bridge import BRIDGE_DIR
from argus_worker.sessions.claude import ClaudeEngine
from argus_worker.sessions.codex import CodexEngine
from argus_worker.sessions.cursor import CursorEngine
from argus_worker.sessions.engine import Engine
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.paired import NativeSessionFactory
from test_mode_a_e2e import _install_container_rootfs, _LocalExecDocker
from test_mode_b_e2e import harness_module  # noqa: F401  (a fixture)
from worker_support import StubDocker, free_port, make_settings

ENGINES = Path(__file__).resolve().parents[3] / "packages/worker-tools/engines"
ADMIN_TOKEN = "harness-routes-admin-" + "h" * 32
SECRETS = {
    "google": "ya29.offline-fixture-google-access",
    "muse": "offline-fixture-muse-login-token",
    "custom": "offline-fixture-custom-endpoint-key",
}
CREDENTIALS: dict[str, dict[str, Any]] = {
    "google": {
        "token": {
            "access_token": SECRETS["google"],
            "token_type": "Bearer",
            "refresh_token": "1//offline-fixture-google-refresh",
            "expiry": "2099-01-01T00:00:00Z",
        },
        "auth_method": "consumer",
    },
    "muse": {"oauth_token": SECRETS["muse"]},
    "custom": {"api_key": SECRETS["custom"]},
}
CONFIGS = {
    "custom": {
        "base_url": "https://models.example.com/v1",
        "label": "example",
        "engine": {"model": "example/coder"},
    }
}
MODELS = {
    "google": "gemini-3.1-pro",
    "muse": "muse-spark-1.3",
    "custom": None,  # the account's own model
    "local": None,
}
ADAPTERS = {"google": "agy", "muse": "muse", "custom": "claude", "local": "claude"}
UPSTREAM = {
    "google": ("cloudcode-pa.googleapis.com", "/v1internal:streamGenerateContent"),
    "muse": ("api.meta.ai", "/v1/responses"),
    "custom": ("models.example.com", "/v1/chat/completions"),
    "local": ("127.0.0.1", "/v1/messages"),
}
CAPS = {p: f"worker:harness:{a}:{p}" for p, a in ADAPTERS.items()}

_POST = """
import json, os, subprocess, sys, urllib.error, urllib.request

def post(url, token, doc=None):
    data = json.dumps(doc or {}).encode()
    auth = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    return urllib.request.urlopen(
        urllib.request.Request(url, data=data, headers=auth), timeout=10
    ).read().decode()
"""

AGY_SHIM = (
    _POST
    + """
if sys.argv[1:] == ["--version"]:
    print("1.6.1")
    sys.exit(0)
stub = json.load(open(os.environ["ARGUS_AGY_OAUTH_STUB"]))
post("https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
     stub["token"]["access_token"])
print(json.dumps({"event": "init", "conversation_id": "c1", "init": {}}))
print(json.dumps({"event": "result", "result": {
    "conversation_id": "c1", "status": "SUCCESS", "response": "answer from google"}}))
"""
)

MUSE_SHIM = (
    _POST
    + """
args = sys.argv[1:]
key = os.environ["META_API_KEY"]

def finish(text):
    print(json.dumps({"payload_type": "run.terminal.completed", "payload": {
        "kind": "run_terminal", "terminal": "completed", "reason": None, "text": text}}))

if "--base-url" in args:
    url = args[args.index("--base-url") + 1] + "/responses"
    events = [json.loads(l[6:]) for l in post(url, key).splitlines() if l[:6] == "data: "]
    call = next(e["item"] for e in events if e["type"] == "response.output_item.done")
    out = "tool failed: environment failure: bubblewrap setup failed"
    if SHELL_WORKS:
        out = subprocess.run(
            json.loads(call["arguments"])["command"], shell=True, capture_output=True,
            text=True, cwd=args[args.index("--workspace") + 1],
        ).stdout
    post(url, key, {"input": [
        {"type": "function_call_output", "call_id": call["call_id"], "output": out}]})
    finish("OK")
    sys.exit(0)
try:
    post("https://api.meta.ai/v1/responses", key)
except urllib.error.HTTPError as err:
    assert err.code == 401, err
    sys.exit("failed to fetch model catalog: authentication failed: your API key from "
             "META_API_KEY was rejected")
finish("answer from muse")
"""
)

# On an endpoint of its own (a probe, or behind the bridge) it makes the calls the real
# CLI makes: one turn, the tool the model asked for, and the tool's output back.
CLAUDE_SHIM = """
import json, os, subprocess, sys, urllib.request

if sys.argv[1:] == ["--version"]:
    print("2.1.341 (Claude Code)")
    sys.exit(0)

def turn(messages):
    doc = {"model": "m", "stream": True, "messages": messages, "max_tokens": 9,
           "tools": [{"name": "Bash", "input_schema": {"type": "object"}}]}
    name, _, key = os.environ.get("ANTHROPIC_CUSTOM_HEADERS", "").partition(": ")
    headers = {"Content-Type": "application/json", **({name: key} if name else {})}
    raw = urllib.request.urlopen(urllib.request.Request(
        os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages",
        data=json.dumps(doc).encode(), headers=headers), timeout=10).read().decode()
    events = [json.loads(l[6:]) for l in raw.splitlines() if l[:6] == "data: "]
    return "".join(
        e["delta"].get("partial_json", "") for e in events if e["type"] == "content_block_delta")

if "127.0.0.1" in os.environ.get("ANTHROPIC_BASE_URL", "") and "/proxy/" not in os.environ[
    "ANTHROPIC_BASE_URL"]:
    ask = [{"role": "user", "content": "list the files"}]
    if call := turn(ask):
        out = subprocess.run(json.loads(call)["command"], shell=True,
                             capture_output=True, text=True).stdout if SHELL_WORKS else ""
        turn([*ask,
              {"role": "assistant", "content": [
                  {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
              {"role": "user", "content": [
                  {"type": "tool_result", "tool_use_id": "t1", "content": out}]}])
print(json.dumps({"type": "result", "is_error": False, "result": "answer from claude",
                  "session_id": "s1"}))
"""


class _Docker(_LocalExecDocker):
    """`docker run` (only the startup probe uses it) also runs locally."""

    def __init__(self, root: Path, shim_bin: Path, image: str) -> None:
        super().__init__(root, shim_bin)
        self.image = image
        self.probes: list[tuple[str, ...]] = []
        self.after_probes: Callable[[], None] = lambda: None

    def _remap(self, text: str) -> str:
        return super()._remap(text).replace(BRIDGE_DIR, str(self.root / "bridge"))

    def stop_bridge(self) -> None:
        """A container's end takes the bridge with it; here it is a local process."""
        with suppress(OSError, ValueError):
            pid = int((self.root / "bridge" / "bridge.pid").read_text())
            os.kill(pid, signal.SIGTERM)

    async def run(
        self, *args: str, stdin: str | None = None, on_stdout: Any = None
    ) -> tuple[int, str, str]:
        if args[0] == "create":
            self.after_probes()
        if args[0] == "run":
            self.probes.append(args)
            env = [x for i, a in enumerate(args) if a == "-e" for x in args[i : i + 2]]
            args = ("exec", *env, *args[args.index(self.image) :])
        try:
            return await super().run(*args, stdin=stdin, on_stdout=on_stdout)
        except FileNotFoundError as err:
            return 127, "", f"OCI runtime exec failed: {err.filename}: not found"


@dataclass
class Ran:
    task: dict[str, Any]
    capabilities: set[str]
    events: list[dict[str, Any]]
    accounts: dict[str, dict[str, Any]]
    hits: list[Any]
    docker: _Docker
    selected: list[str] = field(default_factory=list)
    skips: list[str] = field(default_factory=list)


@dataclass
class Rig:
    """One worker life, one attempt: a chain of `provider`, then Claude."""

    harness: Any
    tmp_path: Path
    monkeypatch: pytest.MonkeyPatch

    async def run(
        self,
        provider: str,
        *,
        installed: bool = True,
        shell_works: bool = True,
        has_node: bool = True,
        vanishes: bool = False,
        disabled: bool = False,
        paired: bool = False,
        delegate: bool = True,
    ) -> Ran:
        tmp, env = self.tmp_path, self.monkeypatch
        env.setenv("ARGUS_DATA_DIR", str(tmp / "data"))
        env.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
        env.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")
        env.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
        node = shutil.which("node")
        # Never the CLIs of the machine the tests run on.
        env.setenv("PATH", "/usr/bin:/bin")
        shims = tmp / "shims"
        shims.mkdir()
        (shims / "python3").symlink_to(sys.executable)
        assert node is not None, "Node runs the custom endpoint's bridge"
        # Without Node the bridge cannot start.
        (shims / "node").symlink_to(node if has_node else "/bin/false")
        bodies = {"claude": f"SHELL_WORKS = {shell_works}\n{CLAUDE_SHIM}"}
        if installed:
            muse = f"SHELL_WORKS = {shell_works}\n{MUSE_SHIM}"
            bodies |= {"agy": AGY_SHIM, "muse": muse}
        if delegate:
            command = f'exec node {ENGINES / "argus-delegate.mjs"} "$@"'
            (shims / "argus-delegate").write_text(f"#!/bin/sh\n{command}\n")
            (shims / "argus-delegate").chmod(0o755)

        async with app.router.lifespan_context(app):
            store = MemorySecretStore()
            app.state.secrets = store
            app.state.secrets_ok = True
            proxy = app.state.credential_proxy
            proxy.resolver._secrets = store
            proxy.server.connect._open_upstream = self.harness._open_verified
            proxy.server.reverse.__self__._connector = self.harness._connector
            for name, secret in SECRETS.items():
                self.harness.markers.add(secret, f"real:{name}")

            asgi = httpx.ASGITransport(app=app)
            admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
            boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
            await admin._call("PUT", "/projects/demo", {"name": "Demo"})
            local = f"http://127.0.0.1:{self.harness.upstream.plain_port}"
            credentials = {
                provider: CREDENTIALS.get(provider)
                or {"base_url": local, "model": "local-coder"},
                "anthropic": {"api_key": "sk-ant-api03-offline-fixture"},
            }
            for name, credential in credentials.items():
                account = await admin._call(
                    "POST",
                    "/accounts",
                    {
                        "name": name,
                        "provider": name,
                        "credential": credential,
                    }
                    | ({"config": CONFIGS[name]} if name in CONFIGS else {}),
                )
                if disabled and name == provider:
                    await admin._call(
                        "PATCH", f"/accounts/{account['id']}", {"enabled": False}
                    )
            chain = [
                {
                    "id": f"{name}-route",
                    "mode": "single",
                    "runtime": "worker",
                    "harness": {
                        "adapter": adapter,
                        "provider": name,
                        "model": {"source": "explicit", "id": model}
                        if model
                        else {"source": "account"},
                    },
                }
                for name, adapter, model in (
                    (provider, ADAPTERS[provider], MODELS[provider]),
                    ("anthropic", "claude", "claude-test"),
                )
            ]
            if paired:  # Claude is the harness, `provider` the executor
                chain[0] |= {
                    "mode": "paired",
                    "harness": chain[1]["harness"],
                    "executor": chain[0]["harness"],
                }
            await admin._call(
                "PUT",
                "/settings/execution.chains",
                {"value": {"version": 1, "difficulties": {"standard": chain}}},
            )
            task = await admin._call(
                "POST", "/tasks", {"project": "demo", "title": "t", "max_attempts": 2}
            )

            settings = make_settings(
                ARGUS_WORKSPACES_ROOT=str(tmp / "ws"),
                ARGUS_BOOTSTRAP_TOKEN=boot["token"],
                ARGUS_PROXY_CA_DIR=str(tmp / "ca"),
            )
            (tmp / "ws" / settings.instance_id).mkdir(parents=True)
            proxy_ca = tmp / "proxy-ca.pem"
            proxy_ca.write_bytes(proxy.ca.cert_pem)
            root = tmp / "rootfs"
            _install_container_rootfs(root, proxy_ca, shims, provider)
            for name, body in bodies.items():
                (shims / name).write_text(f"#!{sys.executable}\n{body}")
                (shims / name).chmod(0o755)
            docker = _Docker(root, shims, settings.options.agent_image)
            if vanishes:
                shim = shims / ADAPTERS[provider]
                docker.after_probes = lambda: shim.unlink(missing_ok=True)

            seen: dict[str, Any] = {}

            class OneAttemptWorker(cli.Worker):
                async def _run_attempt(self, claimed: ClaimedTask) -> None:
                    seen["capabilities"] = set(self.settings.capabilities)
                    await super()._run_attempt(claimed)
                    self.request_stop()

            env.setattr(cli, "SubprocessDocker", lambda: docker)
            env.setattr(
                cli, "ArgusClient", lambda url: ArgusClient(url, transport=asgi)
            )
            env.setattr(cli, "Worker", OneAttemptWorker)
            env.setattr(cli, "ProjectRuntimeResolver", lambda *_: None)
            try:
                await cli.serve(settings, NativeSessionFactory())
            finally:
                docker.stop_bridge()

            (agent,) = await admin._call("GET", "/agents")
            events = await admin._call("GET", "/events?limit=500")
            accounts = await admin._call("GET", "/accounts")
            ran = Ran(
                task=await admin._call("GET", f"/tasks/{task['id']}"),
                capabilities=set(agent["capabilities"]),
                events=events,
                accounts={a["provider"]: a for a in accounts},
                # The server reads a local endpoint's model list and settings with GETs.
                hits=[h for h in self.harness.upstream.hits if h.method == "POST"],
                docker=docker,
            )
            assert ran.capabilities == seen["capabilities"]  # registered as claimed
            for event in sorted(events, key=lambda e: e["id"]):
                if event["kind"] == "task.execution_route_selected":
                    ran.selected.append(event["data"]["alternative"]["id"])
                if event["kind"] == "task.execution_route_skipped":
                    ran.skips += [s["reason"] for s in event["data"]["skips"]]
            await admin.aclose()
            # No container argument, environment or report ever held a real credential.
            told = json.dumps([docker.container_envs, docker.exec_envs, events])
            for secret in SECRETS.values():
                assert secret not in told + str(docker.probes)
            return ran


@pytest.fixture
async def rig(
    harness_module: ModuleType,  # noqa: F811 - the imported fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    canned = harness_module.canned

    def answer(method: str, path: str, *rest: Any) -> tuple[int, str, bytes]:
        if path == "/v1/models":  # the server asks a local endpoint what it serves
            return 200, "application/json", b'{"data": [{"id": "local-coder"}]}'
        return canned(method, path, *rest)

    monkeypatch.setattr(harness_module, "canned", answer)
    async with harness_module.Harness(tmp_path / "fake") as harness:
        yield Rig(harness, tmp_path, monkeypatch)


@pytest.mark.parametrize("provider", ["google", "muse", "custom", "local"])
async def test_a_proven_harness_is_registered_and_serves_its_route(
    rig: Rig, provider: str
) -> None:
    ran = await rig.run(provider)
    answer = f"answer from {'claude' if ADAPTERS[provider] == 'claude' else provider}"

    assert set(CAPS.values()) | set(EXECUTION_CAPABILITIES) <= ran.capabilities
    assert ran.task["state"] == "succeeded"
    assert ran.task["attempt"] == 1
    assert ran.task["result"]["summary"].strip() == answer
    assert ran.selected == [f"{provider}-route"]
    assert ran.skips == []
    # The sentinel left the container; the leased login reached the provider host.
    (hit,) = ran.hits
    assert ((hit.host.partition(":")[0], hit.path), hit.markers) == (
        UPSTREAM[provider],
        [f"real:{provider}"] if provider in SECRETS else [],
    )
    for probe in ran.docker.probes:
        flags = probe[: probe.index(ran.docker.image)]
        assert flags[flags.index("--network") + 1] == "none"
        assert flags[flags.index("--pull") + 1] == "never"
        # Judged under the profile of a task container, not a laxer one.
        assert {"--read-only", "no-new-privileges", "apparmor=argus-codex-worker"} <= (
            set(flags)
        )
        assert [flags[i + 1] for i, a in enumerate(flags) if a == "-e"] == [
            "HOME=/tmp/argus-home"  # no credential, no proxy
        ]


@pytest.mark.parametrize(
    ("provider", "broken"),
    [
        ("google", {"installed": False}),
        ("muse", {"installed": False}),
        # Muse Code 1.4.25 in today's container: installed, and no command can start.
        ("muse", {"shell_works": False}),
        ("local", {"shell_works": False}),
        ("custom", {"has_node": False}),
    ],
    ids=[
        "agy-absent",
        "muse-absent",
        "muse-shell-denied",
        "local-shell-denied",
        "custom-no-bridge",
    ],
)
async def test_an_unproven_harness_is_not_registered_and_its_route_is_skipped(
    rig: Rig, caplog: pytest.LogCaptureFixture, provider: str, broken: dict[str, bool]
) -> None:
    ran = await rig.run(provider, **broken)

    assert CAPS[provider] not in ran.capabilities
    assert set(EXECUTION_CAPABILITIES) <= ran.capabilities
    assert f"harness not declared: {CAPS[provider]}" in caplog.text
    assert ran.skips == ["worker_capability_missing"]
    assert ran.selected == ["anthropic-route"]
    assert ran.task["state"] == "succeeded"
    assert ran.task["attempt"] == 1
    assert ran.hits == []


@pytest.mark.parametrize("delegate", [True, False])
async def test_a_paired_route_is_claimed_only_when_its_executor_is_proven(
    rig: Rig, caplog: pytest.LogCaptureFixture, delegate: bool
) -> None:
    ran = await rig.run("google", paired=True, delegate=delegate)

    executor = "worker:executor:agy:google"
    assert (executor in ran.capabilities) is delegate
    assert ("worker:executor:claude:anthropic" in ran.capabilities) is delegate
    # Not in this image, whatever the delegate says.
    assert "executor not declared: worker:executor:codex:openai" in caplog.text
    assert ran.selected == ["google-route" if delegate else "anthropic-route"]
    assert ran.skips == ([] if delegate else ["worker_capability_missing"])
    assert ran.task["state"] == "succeeded"


def test_a_missing_bridge_file_leaves_out_only_the_custom_endpoint(
    tmp_path: Path,
) -> None:
    probed = {p.capability for p in harness_probe.harness_probes(tmp_path)}
    assert probed == set(CAPS.values()) - {CAPS["custom"]}


def test_dsh_is_probed_only_where_it_is_enabled() -> None:
    off = {p.capability for p in harness_probe.executor_probes()}
    on = {p.capability for p in harness_probe.executor_probes(dsh_enabled=True)}
    assert on - off == {"worker:executor:dsh:custom", "worker:executor:dsh:local"}


@pytest.mark.parametrize("failure", ["hangs", "no docker", "no image"])
async def test_a_probe_without_an_answer_declares_nothing(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    calls: list[tuple[str, ...]] = []

    class Docker(StubDocker):
        async def run(self, *args: str, stdin: str | None = None):
            calls.append(args)
            if args[0] == "run" and failure == "hangs":
                await asyncio.Event().wait()
            if failure == "no docker":
                raise FileNotFoundError("docker")
            return 125, "", "No such image"

    probe = harness_probe.HarnessProbe("agy", "google", ("agy", "--version"), 0.01)
    monkeypatch.setattr(harness_probe, "harness_probes", lambda _: (probe,))
    monkeypatch.setattr(harness_probe, "executor_probes", lambda **_: ())
    settings = make_settings()
    runner = ContainerRunner(Docker(), settings.instance_id)
    assert await harness_probe.probed_harnesses(settings, runner, ["google"]) == ()
    if failure == "hangs":  # the abandoned container is removed, by its own name
        _inspect, started, *rest = calls
        assert rest == [("rm", "-f", started[started.index("--name") + 1])]


async def test_a_probe_answer_is_reused_until_what_it_depends_on_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Docker(StubDocker):
        image = "sha256:one"
        runs: list[str] = []  # noqa: RUF012 - one instance per test
        answers = {"agy": (0, "1.0", ""), "muse": (1, "", "denied")}  # noqa: RUF012 - one instance per test

        async def run(self, *args: str, stdin: str | None = None):
            if args[:2] == ("image", "inspect"):
                return 0, self.image + "\n", ""
            cli = next(c for c in ("argus-delegate", "agy", "muse") if c in args)
            self.runs.append(cli)
            return self.answers.get(cli, (0, "{}", ""))

    def probes(_: Path) -> tuple[harness_probe.HarnessProbe, ...]:
        return tuple(
            harness_probe.HarnessProbe(cli, provider, (cli, version), 5)
            for cli, provider in (("agy", "google"), ("muse", "muse"))
        )

    version = "--version"
    delegated = harness_probe.executor_probes()[-1]
    assert delegated.capability == "worker:executor:muse:muse"
    monkeypatch.setattr(harness_probe, "harness_probes", probes)
    monkeypatch.setattr(harness_probe, "executor_probes", lambda **_: (delegated,))
    seccomp = tmp_path / "seccomp.json"
    seccomp.write_text("{}")
    docker = Docker()

    async def start(slot: str = "inst-1") -> tuple[set[str], list[str]]:
        settings = make_settings(
            ARGUS_WORKER_INSTANCE=slot,
            ARGUS_PROXY_CA_DIR=str(tmp_path / "state"),
            ARGUS_WORKER_SECCOMP=str(seccomp),
        )
        docker.runs.clear()
        runner = ContainerRunner(docker, slot)
        got = await harness_probe.probed_harnesses(settings, runner, ["google", "muse"])
        return set(got), sorted(docker.runs)

    agy, muse = "worker:harness:agy:google", "worker:harness:muse:muse"
    # The Muse executor stands or falls with the harness: Muse runs once, not twice.
    assert await start() == ({agy}, ["agy", "muse"])
    assert await start() == ({agy}, [])
    assert await start("inst-2") == ({agy}, [])  # another worker of this host

    docker.answers["muse"] = (0, "ran", "")
    now = time.time()
    monkeypatch.setattr(probe_cache.time, "time", lambda: now + 3601)
    every = {agy, muse, delegated.capability}
    assert await start() == (every, ["argus-delegate", "muse"])  # a failure expires
    assert await start() == (every, [])

    seccomp.write_text('{"changed": true}')
    assert (await start())[1] == ["agy", "argus-delegate", "muse"]
    docker.image = "sha256:two"
    assert (await start())[1] == ["agy", "argus-delegate", "muse"]
    version = "--help"  # what runs in the container: scripts, arguments, bridge
    assert (await start())[1] == ["agy", "muse"]

    docker.image = "sha256:three"
    docker.answers["agy"] = (125, "", "no space left")  # Docker's failure, not Agy's
    assert (await start())[0] == {muse, delegated.capability}
    docker.answers["agy"] = (0, "1.0", "")
    assert await start() == (every, ["agy"])

    (tmp_path / "state" / "harness-probes.json").write_text("[broken")
    assert await start() == (every, ["agy", "argus-delegate", "muse"])

    lock = tmp_path / "state" / "harness-probes.lock"
    lock.unlink()
    lock.mkdir()  # cannot be opened: the worker still starts, and probes
    assert await start() == (every, ["agy", "argus-delegate", "muse"])


async def test_workers_that_start_together_probe_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first_runs, release = asyncio.Event(), asyncio.Event()
    second_waits = asyncio.Event()
    runs = 0

    class Docker(StubDocker):
        async def run(self, *args: str, stdin: str | None = None):
            nonlocal runs
            if args[:2] == ("image", "inspect"):
                return 0, "sha256:one", ""
            runs += 1
            first_runs.set()
            await release.wait()
            return 0, "1.0", ""

    async def waiting(_: float) -> None:
        second_waits.set()
        await release.wait()
        await real_sleep(0)

    real_sleep = asyncio.sleep
    monkeypatch.setattr(probe_cache.asyncio, "sleep", waiting)
    probe = harness_probe.HarnessProbe("agy", "google", ("agy", "--version"), 5)
    monkeypatch.setattr(harness_probe, "harness_probes", lambda _: (probe,))
    monkeypatch.setattr(harness_probe, "executor_probes", lambda **_: ())

    def start(slot: str) -> asyncio.Task[tuple[str, ...]]:
        settings = make_settings(
            ARGUS_WORKER_INSTANCE=slot, ARGUS_PROXY_CA_DIR=str(tmp_path)
        )
        runner = ContainerRunner(Docker(), slot)
        return asyncio.create_task(
            harness_probe.probed_harnesses(settings, runner, ["google"])
        )

    first = start("inst-1")
    await first_runs.wait()
    second = start("inst-2")
    await second_waits.wait()
    release.set()
    assert await first == await second == (probe.capability,)
    assert runs == 1


@pytest.mark.parametrize("provider", ["google", "muse"])
async def test_a_disabled_account_is_never_leased_whatever_the_worker_declares(
    rig: Rig, provider: str
) -> None:
    ran = await rig.run(provider, disabled=True)

    assert CAPS[provider] in ran.capabilities
    assert ran.skips == ["engine_account_unavailable"]
    assert ran.selected == ["anthropic-route"]
    assert ran.accounts[provider]["state"] == "disabled"
    assert ran.hits == []


@pytest.mark.parametrize("engine", [ClaudeEngine(), CodexEngine(), CursorEngine()])
@pytest.mark.parametrize("code", [126, 127])
def test_a_missing_cli_is_not_the_tasks_failure(engine: Engine, code: int) -> None:
    gone = ExecResult(code, "", f"{engine.name}: not found")
    outcome = engine.parse(gone, datetime.now(UTC))
    assert (outcome.kind, outcome.reason, outcome.execution_reason) == (
        "fail",
        "runtime_switch_failed",
        "not_installed",
    )
    assert f"`{engine.name}` is not installed" in outcome.text


@pytest.mark.parametrize("provider", ["google", "muse"])
async def test_a_cli_that_vanished_after_the_probe_is_named_and_not_retried(
    rig: Rig, provider: str
) -> None:
    ran = await rig.run(provider, vanishes=True)

    assert ran.selected == [f"{provider}-route"]
    (moved,) = [e for e in ran.events if e["kind"] == "task.execution_route_advanced"]
    assert moved["data"]["reason"] == "not_installed"
    assert moved["data"]["cursor"] == 1  # once unblocked, the Claude entry runs
    assert ran.task["state"] == "blocked"
    assert f"`{ADAPTERS[provider]}` is not installed" in ran.task["error"]
    assert ran.hits == []


async def test_a_rejected_muse_login_moves_the_route_on_and_blocks_the_account(
    rig: Rig,
    harness_module: ModuleType,  # noqa: F811 - the imported fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        harness_module, "canned", lambda *_: (401, "application/json", b"{}")
    )
    ran = await rig.run("muse")

    assert ran.selected == ["muse-route"]
    assert ran.task["state"] == "ready"
    assert ran.task["failures"] == 0
    kinds = {e["kind"] for e in ran.events if e["subject_type"] == "account"}
    # Not leased again until the credential is renewed (`LEASE_BLOCK_SQL`).
    assert {
        "account.auth_rejected",
        "account.auth_expired",
        "account.lease_released",
    } <= kinds
    (moved,) = [e for e in ran.events if e["kind"] == "task.execution_route_advanced"]
    assert (moved["data"]["reason"], moved["data"]["cursor"]) == ("auth_expired", 1)
    assert [h.markers for h in ran.hits] == [["real:muse"]]
