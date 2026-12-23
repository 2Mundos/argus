"""Agy and Muse single-harness routes end to end, offline (native-worker spec 3.14).

`cli.serve` runs whole: the startup probe, registration with the real in-process API,
the execution-chain claim, the session and its CONNECT traffic through the real
credential proxy to a fake TLS upstream. Only the CLIs are shims, run as local processes
in place of Docker; the Muse shim talks to the probe's fake Meta API as the real 1.4.25
does. All credentials are offline fixtures; no provider is called."""

import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2 as httpx
import pytest
from argus_api.main import app
from argus_api.secrets import MemorySecretStore
from argus_core.tasks import ClaimedTask
from argus_worker import cli, harness_probe
from argus_worker.api_client import ArgusClient
from argus_worker.config import EXECUTION_CAPABILITIES
from argus_worker.runner import ContainerRunner
from argus_worker.sessions.paired import NativeSessionFactory
from test_mode_a_e2e import _install_container_rootfs, _LocalExecDocker
from test_mode_b_e2e import harness_module  # noqa: F401  (a fixture)
from worker_support import StubDocker, free_port, make_settings

ADMIN_TOKEN = "harness-routes-admin-" + "h" * 32
SECRETS = {
    "google": "ya29.offline-fixture-google-access",
    "muse": "offline-fixture-muse-login-token",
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
}
MODELS = {"google": "gemini-3.1-pro", "muse": "muse-spark-1.3"}
ADAPTERS = {"google": "agy", "muse": "muse"}
UPSTREAM = {
    "google": ("cloudcode-pa.googleapis.com", "/v1internal:streamGenerateContent"),
    "muse": ("api.meta.ai", "/v1/responses"),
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

CLAUDE_SHIM = """
import json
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
        vanishes: bool = False,
        disabled: bool = False,
    ) -> Ran:
        tmp, env = self.tmp_path, self.monkeypatch
        env.setenv("ARGUS_DATA_DIR", str(tmp / "data"))
        env.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
        env.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{free_port()}")
        env.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
        # Never the CLIs of the machine the tests run on.
        env.setenv("PATH", "/usr/bin:/bin")
        shims = tmp / "shims"
        shims.mkdir()
        (shims / "python3").symlink_to(sys.executable)
        bodies = {"claude": CLAUDE_SHIM}
        if installed:
            muse = f"SHELL_WORKS = {shell_works}\n{MUSE_SHIM}"
            bodies |= {"agy": AGY_SHIM, "muse": muse}

        async with app.router.lifespan_context(app):
            store = MemorySecretStore()
            app.state.secrets = store
            app.state.secrets_ok = True
            proxy = app.state.credential_proxy
            proxy.resolver._secrets = store
            proxy.server.connect._open_upstream = self.harness._open_verified
            for name, secret in SECRETS.items():
                self.harness.markers.add(secret, f"real:{name}")

            asgi = httpx.ASGITransport(app=app)
            admin = ArgusClient("http://argus.test", ADMIN_TOKEN, transport=asgi)
            boot = await admin._call("POST", "/agents/bootstrap-tokens", {})
            await admin._call("PUT", "/projects/demo", {"name": "Demo"})
            credentials = {
                provider: CREDENTIALS[provider],
                "anthropic": {"api_key": "sk-ant-api03-offline-fixture"},
            }
            for name, credential in credentials.items():
                account = await admin._call(
                    "POST",
                    "/accounts",
                    {"name": name, "provider": name, "credential": credential},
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
                        "model": {"source": "explicit", "id": model},
                    },
                }
                for name, adapter, model in (
                    (provider, ADAPTERS[provider], MODELS[provider]),
                    ("anthropic", "claude", "claude-test"),
                )
            ]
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
            await cli.serve(settings, NativeSessionFactory())

            (agent,) = await admin._call("GET", "/agents")
            events = await admin._call("GET", "/events?limit=500")
            accounts = await admin._call("GET", "/accounts")
            ran = Ran(
                task=await admin._call("GET", f"/tasks/{task['id']}"),
                capabilities=set(agent["capabilities"]),
                events=events,
                accounts={a["provider"]: a for a in accounts},
                hits=self.harness.upstream.hits,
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
    async with harness_module.Harness(tmp_path / "fake") as harness:
        yield Rig(harness, tmp_path, monkeypatch)


@pytest.mark.parametrize("provider", ["google", "muse"])
async def test_a_proven_harness_is_registered_and_serves_its_route(
    rig: Rig, provider: str
) -> None:
    ran = await rig.run(provider)

    assert set(CAPS.values()) | set(EXECUTION_CAPABILITIES) <= ran.capabilities
    # Harness routes only: no paired executor is claimed from this proof.
    assert not any(c.startswith("worker:executor:") for c in ran.capabilities)
    assert ran.task["state"] == "succeeded"
    assert ran.task["attempt"] == 1
    assert ran.task["result"]["summary"].strip() == f"answer from {provider}"
    assert ran.selected == [f"{provider}-route"]
    assert ran.skips == []
    # The sentinel left the container; the leased login reached the provider host.
    (hit,) = ran.hits
    assert ((hit.host, hit.path), hit.markers) == (
        UPSTREAM[provider],
        [f"real:{provider}"],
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
    ],
    ids=["agy-absent", "muse-absent", "muse-shell-denied"],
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
    monkeypatch.setattr(harness_probe, "harness_probes", lambda: (probe,))
    settings = make_settings()
    runner = ContainerRunner(Docker(), settings.instance_id)
    assert await harness_probe.probed_harnesses(settings, runner, ["google"]) == ()
    if failure == "hangs":  # the abandoned container is removed, by its own name
        name = calls[0][calls[0].index("--name") + 1]
        assert calls[1:] == [("rm", "-f", name)]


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


async def test_a_rejected_muse_login_ends_the_attempt_and_its_lease(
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
    assert ran.task["failures"] == 1
    kinds = {e["kind"] for e in ran.events if e["subject_type"] == "account"}
    # Not leased again until the credential is renewed (`LEASE_BLOCK_SQL`).
    assert {"account.auth_rejected", "account.lease_released"} <= kinds
    assert [h.markers for h in ran.hits] == [["real:muse"]]
