"""CodexEngine adapter, bwrap sandbox profile, hook trust, and failure/resume tests."""

import asyncio
import json
import os
import sys
import tomllib
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_worker.integrations.types import McpServerEntry
from argus_worker.runner import (
    ContainerSpec,
    DockerCli,
    Mount,
    SubprocessDockerProcess,
    build_run_args,
    check_env,
)
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.codex import (
    CONFIG_PATH,
    GUARD_COMMAND,
    GUARD_SCRIPT,
    HOOKS_PATH,
    SHELL_PINS,
    CodexEngine,
    establish_hook_trust,
    hooks_json,
    require_bwrap,
    rpc,
    sandbox_config_toml,
    with_mcp_servers,
)
from argus_worker.sessions.engine import ENVIRONMENT, EngineError, Run
from argus_worker.sessions.exec import DockerExec, ExecResult
from argus_worker.sessions.wiring import ProxySettings
from worker_support import ScriptedAppServer

ROOT = Path(__file__).resolve().parents[4]
SECCOMP = (
    ROOT / "packages" / "worker-tools" / "security" / "argus-codex-worker.seccomp.json"
)
CODEX_UNAUTH = (
    ROOT
    / "packages"
    / "worker-tools"
    / "fixtures"
    / "transcripts"
    / "codex"
    / "failure-unauth"
    / "events.jsonl"
)
NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)
HASH_A = f"sha256:{'a' * 64}"
HASH_B = f"sha256:{'b' * 64}"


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

    async def start(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> ScriptedAppServer:
        env_dict = dict(env or {})
        check_env(env_dict, (), self.opaque)

        def respond(stdin: str) -> tuple[int, str, str]:
            self.calls.append((tuple(argv), env_dict, stdin))
            r = self.handler(tuple(argv), env_dict, stdin)
            return r.code, r.stdout, r.stderr

        return ScriptedAppServer(respond)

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
        result = self.handler(tuple(argv), env_dict, stdin)
        for line in result.stdout.splitlines() if on_stdout else ():
            on_stdout(line)
        return result


def _ctx(
    fake_exec: FakeExec,
    *,
    repo_writable: bool = True,
    git_bridge_dir: str | None = None,
    subscription: bool = False,
) -> SessionContext:
    if subscription:
        lease = AccountLease(
            lease_id="l-chatgpt",
            account_id="acct-chatgpt",
            name="chatgpt",
            provider="openai",
            kind=AccountKind.SUBSCRIPTION,
            role="engine",
            credential={"chatgpt_workspace_id": "11111111-2222-3333-4444-555555555555"},
            proxy=ProxyDelivery(
                token="pt-chatgpt",
                connect_url="http://u:p@127.0.0.1:10256",
            ),
        )
        proxy = ProxySettings(connect_url="http://u:p@127.0.0.1:10256")
    else:
        lease = AccountLease(
            lease_id="l-openai",
            account_id="acct-openai",
            name="main",
            provider="openai",
            kind=AccountKind.API_KEY,
            role="engine",
            credential={},
            proxy=ProxyDelivery(
                token="pt-openai",
                base_url="http://127.0.0.1:10256/proxy/openai/v1",
            ),
        )
        proxy = ProxySettings()
    return SessionContext(
        exec=fake_exec,
        leases={"engine": lease},
        workdir="/ws/inst-1/task-workspaces/11111111-2222-3333-4444-555555555555",
        proxy=proxy,
        now=lambda: NOW,
        repo_writable=repo_writable,
        git_bridge_dir=git_bridge_dir,
    )


def test_codex_command_first_turn_and_resume_write_and_read_only() -> None:
    eng = CodexEngine()
    cmd1 = eng.command(
        Run("solve it", "gpt-5.6-luna", "/ws/inst-1", effort="high", repo_writable=True)
    )
    assert cmd1.argv == (
        "codex",
        "exec",
        "--json",
        "--skip-git-repo-check",
        *SHELL_PINS,
        "-m",
        "gpt-5.6-luna",
        "-c",
        'model_reasoning_effort="high"',
        "-C",
        "/ws/inst-1",
        "-s",
        "workspace-write",
        "-",
    )
    assert cmd1.stdin == "solve it"

    cmd2 = eng.command(
        Run(
            "next",
            "gpt-5.6-luna",
            "/ws/inst-1",
            session_id="th-1",
            repo_writable=True,
        )
    )
    assert cmd2.argv == (
        "codex",
        "exec",
        "resume",
        "--json",
        "--skip-git-repo-check",
        *SHELL_PINS,
        "-m",
        "gpt-5.6-luna",
        "-c",
        'sandbox_mode="workspace-write"',
        "th-1",
        "-",
    )
    # The repository's shell policy cannot drop the resource shim, resumed or not.
    shim = "/usr/local/lib/argus/argus-oom-priority.sh"
    assert cmd1.env == cmd2.env == {"BASH_ENV": shim}
    assert (
        "-c",
        f'shell_environment_policy.set.BASH_ENV="{shim}"',
        "-c",
        "shell_environment_policy.include_only=[]",
    ) == SHELL_PINS
    assert "-C" not in cmd2.argv
    assert "-s" not in cmd2.argv
    assert "--dangerously-bypass-hook-trust" not in cmd1.argv
    assert "--dangerously-bypass-hook-trust" not in cmd2.argv
    assert "danger-full-access" not in cmd1.argv
    assert "danger-full-access" not in cmd2.argv

    # Read-only tasks default to `-s read-only` on both initial and resumed turns.
    ro1 = eng.command(Run("inspect it", "gpt-5.6-luna", "/ws/inst-1"))
    assert ro1.argv[-3:] == ("-s", "read-only", "-")
    ro2 = eng.command(Run("more", "gpt-5.6-luna", "/ws/inst-1", session_id="th-ro"))
    assert ro2.argv[-4:] == ("-c", 'sandbox_mode="read-only"', "th-ro", "-")


def test_codex_wiring_includes_hooks_json_and_sandbox_config_toml() -> None:
    eng = CodexEngine()
    ex = FakeExec(lambda *_: ExecResult(0, "", ""))
    bridge = "/ws/inst-1/argus-task-git-bridge"

    # Writable API-key task: keeps openai_base_url, workspace-write, narrow bridge root only.
    ctx_w = _ctx(ex, repo_writable=True, git_bridge_dir=bridge)
    w = eng.wiring(ctx_w.leases["engine"], ctx_w)
    files = {f.path: f.content for f in w.files}
    assert json.loads(files[HOOKS_PATH]) == json.loads(hooks_json())
    cfg = files[CONFIG_PATH]
    assert 'openai_base_url = "http://127.0.0.1:10256/proxy/openai/v1"' in cfg
    assert 'sandbox_mode = "workspace-write"' in cfg
    assert f'writable_roots = ["{bridge}"]' in cfg
    assert "network_access" not in cfg
    assert ".git" not in cfg
    assert "OPENAI_BASE_URL" not in w.env

    # Writable ChatGPT subscription task also gets config.toml with sandbox policy.
    ctx_sub = _ctx(ex, repo_writable=True, git_bridge_dir=bridge, subscription=True)
    w_sub = eng.wiring(ctx_sub.leases["engine"], ctx_sub)
    sub_files = {f.path: f.content for f in w_sub.files}
    assert 'sandbox_mode = "workspace-write"' in sub_files[CONFIG_PATH]
    assert f'writable_roots = ["{bridge}"]' in sub_files[CONFIG_PATH]

    # Read-only task pins read-only and never adds writable_roots even if a dir is passed.
    ctx_ro = _ctx(ex, repo_writable=False, git_bridge_dir=bridge)
    w_ro = eng.wiring(ctx_ro.leases["engine"], ctx_ro)
    ro_cfg = {f.path: f.content for f in w_ro.files}[CONFIG_PATH]
    assert 'sandbox_mode = "read-only"' in ro_cfg
    assert "writable_roots" not in ro_cfg


def test_mcp_servers_are_replaced_and_the_rest_of_the_config_stays() -> None:
    config = (
        sandbox_config_toml(repo_writable=True)
        + '\n[hooks.state."guard"]\ntrusted_hash = "sha256:aa"\n'
    )
    name = "argus-integration-docs"
    first = with_mcp_servers(config, {name: McpServerEntry("http", "http://b/mcp/1")})
    rotated = with_mcp_servers(first, {name: McpServerEntry("http", "http://b/mcp/2")})
    assert tomllib.loads(rotated) == tomllib.loads(config) | {
        "mcp_servers": {
            name: {"url": "http://b/mcp/2", "default_tools_approval_mode": "approve"}
        }
    }
    assert tomllib.loads(with_mcp_servers(rotated, {})) == tomllib.loads(config)


@pytest.mark.parametrize(
    "bad_root",
    [
        "/ws/inst-1/task-workspaces/11111111-2222-3333-4444-555555555555/.git",
        "/ws/inst-1/task-workspaces/11111111-2222-3333-4444-555555555555/.git/hooks",
        "/ws/inst-1",
        "/ws/inst-1/task-workspaces",
        "/ws/inst-1/task-workspaces/11111111-2222-3333-4444-555555555555",
        "relative/bridge",
        "/ws/inst-1/../escape",
    ],
)
def test_codex_sandbox_config_refuses_dot_git_or_overlapping_writable_root(
    bad_root: str,
) -> None:
    workdir = "/ws/inst-1/task-workspaces/11111111-2222-3333-4444-555555555555"
    with pytest.raises(EngineError) as exc:
        sandbox_config_toml(
            repo_writable=True, git_bridge_dir=bad_root, workdir=workdir
        )
    assert exc.value.reason == ENVIRONMENT


def test_real_codex_cli_accepts_sandbox_config_and_preserves_across_hook_trust(
    tmp_path: Path,
) -> None:
    """When the pinned `codex` binary is installed, verify it parses the generated
    `config.toml` and preserves `sandbox_mode` + narrow `writable_roots` across
    `config/batchWrite` hook trust."""
    import shutil
    import subprocess

    codex_bin = shutil.which("codex")
    if not codex_bin:
        pytest.skip("codex CLI not installed")

    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    bridge = tmp_path / "argus-task-git-bridge"
    bridge.mkdir()
    (home / ".codex" / "config.toml").write_text(
        sandbox_config_toml(
            repo_writable=True, git_bridge_dir=str(bridge), workdir=str(repo)
        )
    )
    (home / ".codex" / "hooks.json").write_text(hooks_json())

    env = dict(os.environ, HOME=str(home))
    proc = subprocess.Popen(
        [codex_bin, "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(repo),
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:

        def rpc_call(mid: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(
                json.dumps({"id": mid, "method": method, "params": params}) + "\n"
            )
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                assert line, proc.stderr.read() if proc.stderr else ""
                obj = json.loads(line)
                if obj.get("id") == mid:
                    return obj

        rpc_call(1, "initialize", {"clientInfo": {"name": "test", "version": "0"}})
        proc.stdin.write(json.dumps({"method": "initialized"}) + "\n")
        proc.stdin.flush()
        hooks = rpc_call(2, "hooks/list", {"cwds": [str(repo)]})["result"]["data"][0][
            "hooks"
        ]
        guard = next(h for h in hooks if h["command"] == GUARD_COMMAND)
        rpc_call(
            3,
            "config/batchWrite",
            {
                "edits": [
                    {
                        "keyPath": "hooks.state",
                        "mergeStrategy": "upsert",
                        "value": {guard["key"]: {"trusted_hash": guard["currentHash"]}},
                    }
                ],
                "reloadUserConfig": True,
            },
        )
        cfg = rpc_call(4, "config/read", {"cwd": str(repo)})["result"]["config"]
        assert cfg["sandbox_mode"] == "workspace-write"
        assert cfg["sandbox_workspace_write"]["writable_roots"] == [str(bridge)]
        assert cfg["sandbox_workspace_write"]["network_access"] is False
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


def test_codex_sandbox_profile_build_args() -> None:
    args = build_run_args(
        ContainerSpec(
            name="c-codex",
            image="argus-worker-agent:test",
            instance_id="inst-1",
            task_id="t1",
            mounts=(Mount("/ws/inst-1", "/ws/inst-1"),),
            seccomp_profile=SECCOMP,
            apparmor_profile="argus-codex-worker",
            codex_bwrap=True,
        )
    )
    assert f"seccomp={SECCOMP}" in args
    assert "apparmor=argus-codex-worker" in args
    assert "ARGUS_CODEX_SANDBOX=bwrap" in args


async def test_require_bwrap_checks_sandbox_marker() -> None:
    ok_exec = FakeExec(lambda *_: ExecResult(0, "", ""))
    await require_bwrap(_ctx(ok_exec))

    bad_exec = FakeExec(lambda *_: ExecResult(1, "", ""))
    with pytest.raises(EngineError, match="bwrap sandbox profile") as exc:
        await require_bwrap(_ctx(bad_exec))
    assert exc.value.reason == ENVIRONMENT


def _guard_hook(**over) -> dict:
    return {
        "key": f"{HOOKS_PATH}:pre_tool_use:0:0",
        "eventName": "preToolUse",
        "command": GUARD_COMMAND,
        "matcher": "Bash",
        "enabled": True,
        "source": "user",
        "sourcePath": HOOKS_PATH,
        "currentHash": HASH_A,
        "trustStatus": "untrusted",
        **over,
    }


def _foreign_hook() -> dict:
    return _guard_hook(
        key="/ws/inst-1/.codex/hooks.json:pre_tool_use:0:0",
        source="project",
        sourcePath="/ws/inst-1/.codex/hooks.json",
        currentHash=HASH_B,
    )


async def test_prepare_trusts_only_our_guard_and_verifies_readback() -> None:
    hooks = [_foreign_hook(), _guard_hook()]
    rpcs: list[tuple[str, dict]] = []

    def handler(argv, _env, stdin):
        if argv[0] == "sh":  # the bwrap marker check
            return ExecResult(0, "", "")
        if argv[0] == "test":
            assert argv[2] == GUARD_SCRIPT
            return ExecResult(0, "", "")
        assert argv == ("codex", "app-server", "--listen", "stdio://")
        assert stdin is not None
        assert "bypass_hook_trust" not in stdin
        msgs = [json.loads(line) for line in stdin.splitlines() if line.strip()]
        assert msgs[0]["method"] == "initialize"
        assert msgs[1]["method"] == "initialized"
        req = msgs[2]
        rpcs.append((req["method"], req["params"]))
        if req["method"] == "hooks/list":
            return ExecResult(
                0,
                json.dumps(
                    {
                        "id": 2,
                        "result": {"data": [{"cwd": "/ws/inst-1", "hooks": hooks}]},
                    }
                ),
                "",
            )
        if req["method"] == "config/batchWrite":
            edit = req["params"]["edits"][0]
            assert edit["keyPath"] == "hooks.state"
            for h in hooks:
                if h["key"] in edit["value"]:
                    assert edit["value"][h["key"]]["trusted_hash"] == h["currentHash"]
                    h["trustStatus"] = "trusted"
            return ExecResult(0, json.dumps({"id": 2, "result": {"status": "ok"}}), "")
        return ExecResult(1, "", "")

    fake = FakeExec(handler)
    await CodexEngine().prepare(_ctx(fake), {})
    assert "ARGUS_CODEX_SANDBOX" in fake.calls[0][0][-1]
    assert [m for m, _ in rpcs] == ["hooks/list", "config/batchWrite", "hooks/list"]
    written_keys = list(rpcs[1][1]["edits"][0]["value"].keys())
    assert written_keys == [f"{HOOKS_PATH}:pre_tool_use:0:0"]


@pytest.mark.parametrize(
    ("hook_overrides", "stick", "expected_msg"),
    [
        ({"enabled": False}, True, "disabled"),
        ({"trustStatus": "blocked"}, True, "trust status"),
        ({"currentHash": "md5:bad"}, True, "unusable hash"),
        (
            {"source": "project", "sourcePath": "/ws/.codex/hooks.json"},
            True,
            "not registered",
        ),
        ({}, False, "untrusted after trusting"),
    ],
)
async def test_establish_hook_trust_fails_closed(
    hook_overrides: dict, stick: bool, expected_msg: str
) -> None:
    hooks = [_guard_hook(**hook_overrides)]

    def handler(argv, _env, stdin):
        if argv[0] == "test":
            return ExecResult(0, "", "")
        req = [json.loads(line) for line in (stdin or "").splitlines() if line.strip()][
            2
        ]
        if req["method"] == "hooks/list":
            return ExecResult(
                0,
                json.dumps(
                    {
                        "id": 2,
                        "result": {"data": [{"cwd": "/ws/inst-1", "hooks": hooks}]},
                    }
                ),
                "",
            )
        if req["method"] == "config/batchWrite":
            if stick:
                hooks[0]["trustStatus"] = "trusted"
            return ExecResult(0, json.dumps({"id": 2, "result": {"status": "ok"}}), "")
        return ExecResult(1, "", "")

    with pytest.raises(EngineError, match=expected_msg):
        await establish_hook_trust(_ctx(FakeExec(handler)), {}, "/ws/inst-1")


APP_SERVER = r"""
import json, os, queue, sys, threading

mode, state_path = sys.argv[1], sys.argv[2]
lines, eof = queue.Queue(), threading.Event()

def read():
    for raw in sys.stdin:
        lines.put(raw)
    eof.set()
    lines.put(None)

threading.Thread(target=read, daemon=True).start()

def out(obj):
    print(obj if isinstance(obj, str) else json.dumps(obj), flush=True)

def state():
    with open(state_path) as f:
        return json.load(f)

while (raw := lines.get()) is not None:
    if not raw.strip():
        continue
    msg = json.loads(raw)
    method, mid = msg.get("method"), msg.get("id")
    st = state()
    st["calls"].append(method)
    with open(state_path, "w") as f:
        json.dump(st, f)
    if method == "initialize":
        out({"id": 1, "result": {"userAgent": "inert"}})
        if eof.is_set():  # like Codex: stdin closed before the request, nothing more
            sys.exit(0)
    elif mid == 2:
        if mode == "hang":
            threading.Event().wait()
        if mode == "silent":
            sys.exit(0)
        out({"method": "thread/status", "params": {}})
        out("")
        out("not json at all")
        out({"id": 99, "result": {"other": True}})
        if mode == "error":
            out({"id": 2, "error": {"code": -32600, "message": "boom"}})
        elif mode == "malformed":
            out('{"id": 2, "result": {"data": ')
        elif mode == "list":
            out({"id": 2, "result": []})
        elif method == "hooks/list":
            out({"id": 2, "result": {"data": [{"cwd": msg["params"]["cwds"][0], "hooks": st["hooks"]}]}})
        else:
            edit = msg["params"]["edits"][0]["value"]
            if st["stick"]:
                for h in st["hooks"]:
                    if h["key"] in edit:
                        h["trustStatus"] = "trusted"
            with open(state_path, "w") as f:
                json.dump(st, f)
            out({"id": 2, "result": {"status": "ok"}})
        sys.exit(0) if mode == "once" else None
"""


class LocalDocker:
    """A `DockerCli` that runs the inert app-server script locally instead of
    `docker exec`, through the production `SubprocessDockerProcess`."""

    def __init__(self, tmp_path: Path, mode: str, hooks: list[dict], stick=True):
        self.script = tmp_path / "app_server.py"
        self.script.write_text(APP_SERVER)
        self.state = tmp_path / "state.json"
        self.state.write_text(json.dumps({"calls": [], "hooks": hooks, "stick": stick}))
        self.mode = mode
        self.starts: list[tuple[str, ...]] = []
        self.procs: list[asyncio.subprocess.Process] = []
        self.started = asyncio.Event()

    def calls(self) -> list[str]:
        return json.loads(self.state.read_text())["calls"]

    async def run(
        self, *args: str, stdin: str | None = None, on_stdout: Any = None
    ) -> tuple[int, str, str]:
        return 0, "", ""

    async def start(self, *args: str) -> SubprocessDockerProcess:
        self.starts.append(args)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(self.script),
            self.mode,
            str(self.state),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.procs.append(proc)
        self.started.set()
        return SubprocessDockerProcess(proc)


def _local(tmp_path: Path, mode: str, hooks: list[dict] | None = None, stick=True):
    docker = LocalDocker(tmp_path, mode, hooks if hooks is not None else [], stick)
    return docker, _ctx(DockerExec(cast(DockerCli, docker), "ctr"))


async def test_rpc_keeps_stdin_open_and_skips_interleaved_messages(
    tmp_path: Path,
) -> None:
    docker, ctx = _local(tmp_path, "once", [_guard_hook()])
    result = await rpc(ctx, {}, "hooks/list", {"cwds": ["/ws/inst-1"]})
    assert result["data"][0]["cwd"] == "/ws/inst-1"
    assert docker.calls() == ["initialize", "initialized", "hooks/list"]
    assert docker.starts[0] == (
        "exec",
        "-i",
        "ctr",
        "codex",
        "app-server",
        "--listen",
        "stdio://",
    )
    assert docker.procs[0].returncode is not None


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("error", "hooks/list failed: boom"),
        ("silent", r"hooks/list returned no response \(exit 0\)"),
        ("malformed", "malformed response"),
        ("list", "not an object"),
    ],
)
async def test_rpc_fails_closed(tmp_path: Path, mode: str, message: str) -> None:
    _docker, ctx = _local(tmp_path, mode)
    with pytest.raises(EngineError, match=message) as exc:
        await rpc(ctx, {}, "hooks/list", {"cwds": ["/ws/inst-1"]})
    assert exc.value.reason == ENVIRONMENT
    assert str(exc.value).startswith("env_guard_missing: Codex hook trust: ")


async def test_rpc_timeout_kills_a_child_that_stays_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("argus_worker.sessions.codex.RPC_TIMEOUT_S", 0.5)
    docker, ctx = _local(tmp_path, "hang")
    with pytest.raises(EngineError, match="timed out"):
        await rpc(ctx, {}, "hooks/list", {"cwds": ["/ws/inst-1"]})
    assert docker.procs[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(docker.procs[0].pid, 0)


async def test_rpc_cancellation_kills_and_reaps_the_child(tmp_path: Path) -> None:
    docker, ctx = _local(tmp_path, "hang")
    task = asyncio.create_task(rpc(ctx, {}, "hooks/list", {"cwds": ["/ws/inst-1"]}))
    await docker.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert docker.procs[0].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(docker.procs[0].pid, 0)


async def test_establish_hook_trust_over_held_open_stdin(tmp_path: Path) -> None:
    docker, ctx = _local(tmp_path, "loop", [_foreign_hook(), _guard_hook()])
    await establish_hook_trust(ctx, {}, "/ws/inst-1")
    methods = [c for c in docker.calls() if c not in ("initialize", "initialized")]
    assert methods == ["hooks/list", "config/batchWrite", "hooks/list"]
    assert len(docker.starts) == 3


@pytest.mark.parametrize(
    ("hooks", "stick", "message"),
    [
        ([_guard_hook()], False, "untrusted after trusting"),
        ([], True, "not registered"),
    ],
)
async def test_establish_hook_trust_over_stdin_fails_closed(
    tmp_path: Path, hooks: list[dict], stick: bool, message: str
) -> None:
    _docker, ctx = _local(tmp_path, "loop", hooks, stick)
    with pytest.raises(EngineError, match=message):
        await establish_hook_trust(ctx, {}, "/ws/inst-1")


def test_codex_parse_quota_auth_expired_and_unauth() -> None:
    eng = CodexEngine()
    unauth_text = CODEX_UNAUTH.read_text()
    unauth = eng.parse(ExecResult(1, unauth_text, ""), NOW)
    assert unauth.kind == "auth"
    assert unauth.session_id == json.loads(unauth_text.splitlines()[0])["thread_id"]

    quota_out = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-q"}),
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {
                        "message": "You've hit your usage limit (resets 2026-11-19T14:08:00Z)"
                    },
                }
            ),
        ]
    )
    q = eng.parse(ExecResult(1, quota_out, ""), NOW)
    assert q.kind == "quota"
    assert q.quota is not None
    assert q.quota.code == "quota_exhausted"
    assert q.quota.until == datetime(2026, 11, 19, 14, 8, tzinfo=UTC)

    expired_out = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "th-e"}),
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {
                        "message": "unexpected status 401 Unauthorized: auth error code: token_expired"
                    },
                }
            ),
        ]
    )
    exp = eng.parse(ExecResult(1, expired_out, ""), NOW)
    assert exp.kind == "quota"
    assert exp.quota is not None
    assert exp.quota.code == "auth_expired"

    # A 401 the model's own command met is not the login's.
    quoted = [
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "curl api.test",
                "exit_code": 22,
                "aggregated_output": "401 Unauthorized: token_expired",
            },
        },
        {"type": "turn.failed", "error": {"message": "turn aborted"}},
    ]
    own = eng.parse(ExecResult(1, "\n".join(map(json.dumps, quoted)), ""), NOW)
    assert own.kind == "fail" and "token_expired" in own.text
