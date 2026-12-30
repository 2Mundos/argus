"""ClaudeEngine adapter, managed-settings guard, known-bad probe, and session tests."""

import json
import subprocess
import sys
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_core.tasks import ClaimedTask
from argus_worker.integrations.types import McpServerEntry
from argus_worker.runner import check_env
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.claude import (
    MANAGED_SETTINGS,
    MCP_CONFIG,
    SHELL_ENV,
    ClaudeEngine,
    registers_command_guard,
    require_guards,
    route_settings,
)
from argus_worker.sessions.engine import ENVIRONMENT, EngineError, EngineSession, Run
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.wiring import ProxySettings
from worker_support import task_json

ROOT = Path(__file__).resolve().parents[4]
MANAGED_SETTINGS_FILE = (
    ROOT / "packages" / "worker-tools" / "engines" / "claude-managed-settings.json"
)
COMMAND_GUARD = ROOT / "packages" / "worker-tools" / "engines" / "command_guard.py"
TRANSCRIPTS = ROOT / "packages" / "worker-tools" / "fixtures" / "transcripts" / "claude"
NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)


class FakeExec:
    def __init__(self, handler=None) -> None:
        self.calls: list[
            tuple[tuple[str, ...], dict[str, str], str | None, str | None]
        ] = []
        self.files: dict[str, tuple[str, str]] = {}
        self.writes: list[tuple[str, str]] = []
        self.opaque: set[str] = set()
        self.handler = handler

    def allow(self, values: Collection[str]) -> None:
        self.opaque |= set(values)

    async def write_file(self, path: str, content: str, mode: str = "600") -> None:
        self.files[path] = (content, mode)
        self.writes.append((path, content))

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
        self.calls.append((tuple(argv), env_dict, stdin, cwd))
        if self.handler is None:
            return ExecResult(0, "", "")
        result = self.handler(tuple(argv), env_dict, stdin, cwd)
        for line in result.stdout.splitlines() if on_stdout else ():
            on_stdout(line)
        return result


class FakeReporter:
    async def refresh_credential(
        self,
        account_id: str,
        *,
        task_id: str,
        attempt: int,
        role: str,
        force: bool = False,
    ) -> AccountLease:
        raise AssertionError("refresh_credential unexpected in Claude test")


def _task(**over) -> ClaimedTask:
    return ClaimedTask.model_validate(task_json(**over))


def _lease(kind: AccountKind = AccountKind.API_KEY) -> AccountLease:
    return AccountLease(
        lease_id="lease-c",
        account_id="acct-claude",
        name="main",
        provider="anthropic",
        kind=kind,
        role="engine",
        credential={},
        proxy=ProxyDelivery(
            token="pt-claude",
            base_url="http://127.0.0.1:10256/proxy/anthropic",
        ),
    )


def _ctx(fake_exec: FakeExec, reporter: FakeReporter | None = None) -> SessionContext:
    return SessionContext(
        exec=fake_exec,
        leases={"engine": _lease()},
        workdir="/ws/inst-1",
        proxy=ProxySettings(),
        reporter=reporter,
        now=lambda: NOW,
    )


def test_claude_command_flags_and_resume() -> None:
    eng = ClaudeEngine()
    cmd1 = eng.command(Run("do task", "claude-sonnet-4-6", "/ws", effort="high"))
    assert cmd1.argv == (
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "bypassPermissions",
        "--settings",
        route_settings({}, SHELL_ENV),
        "--model",
        "claude-sonnet-4-6",
        "--effort",
        "high",
    )
    assert cmd1.stdin == "do task"
    shim = "/usr/local/lib/argus/argus-oom-priority.sh"
    assert cmd1.env == {"BASH_ENV": shim, "CLAUDE_ENV_FILE": shim}

    cmd2 = eng.command(Run("follow up", None, "/ws", session_id="sess-123"))
    assert cmd2.argv == (
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "bypassPermissions",
        "--settings",
        route_settings({}, SHELL_ENV),
        "--resume",
        "sess-123",
    )


async def test_command_line_pins_the_api_route_of_the_attempt() -> None:
    """A repository's settings `env` beats the process environment, not `--settings`."""
    guards = FakeExec(lambda *_: ExecResult(0, MANAGED_SETTINGS_FILE.read_text(), ""))
    eng = ClaudeEngine()
    env = {"ANTHROPIC_API_KEY": "pt-claude", "HTTPS_PROXY": "http://a:pw@proxy"}
    await eng.prepare(_ctx(guards), env)
    env["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:4100"  # as the custom bridge does

    argv = eng.command(Run("p", None, "/ws")).argv
    pins = json.loads(argv[argv.index("--settings") + 1])["env"]

    assert pins["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4100"
    assert pins["HTTPS_PROXY"] == "http://a:pw@proxy"
    assert pins["HTTP_PROXY"] == pins["CLAUDE_CODE_USE_VERTEX"] == ""
    assert "pt-claude" not in " ".join(argv)


async def test_require_guards_accepts_shipped_managed_settings_and_refuses_missing() -> (
    None
):
    real_settings = MANAGED_SETTINGS_FILE.read_text()
    assert registers_command_guard(json.loads(real_settings))
    assert "repeat_guard.py" in real_settings

    good = FakeExec(lambda argv, *_: ExecResult(0, real_settings, ""))
    await require_guards(_ctx(good))
    assert MANAGED_SETTINGS in good.calls[0][0][2]

    missing = FakeExec(lambda *_: ExecResult(1, "", ""))
    with pytest.raises(EngineError, match="env_guard_missing") as exc:
        await require_guards(_ctx(missing))
    assert exc.value.reason == ENVIRONMENT

    unhooked = FakeExec(
        lambda *_: ExecResult(0, json.dumps({"hooks": {"PreToolUse": []}}), "")
    )
    with pytest.raises(EngineError, match=r"does not register command_guard\.py"):
        await require_guards(_ctx(unhooked))

    bad_json = FakeExec(lambda *_: ExecResult(0, "{not-json", ""))
    with pytest.raises(EngineError, match="malformed JSON"):
        await require_guards(_ctx(bad_json))


async def test_claude_prepare_honors_command_guard_opt_out() -> None:
    missing = FakeExec(lambda *_: ExecResult(1, "", ""))
    eng = ClaudeEngine()
    await eng.prepare(_ctx(missing), {"ARGUS_COMMAND_GUARD": "0"})
    assert missing.calls == []

    with pytest.raises(EngineError, match="env_guard_missing"):
        await eng.prepare(_ctx(missing), {})


def test_command_guard_known_bad_probe_denies_and_allows_safe() -> None:
    for bad_cmd in (
        "rm -rf /",
        "git commit --no-verify -m 'x'",
        "git commit -m 'msg\n\nCo-Authored-By: Bot <bot@example.com>'",
    ):
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": bad_cmd}})
        proc = subprocess.run(
            [sys.executable, str(COMMAND_GUARD)],
            input=payload,
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout)
        decision = out["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"
        assert "Blocked by Argus command guard" in decision["permissionDecisionReason"]

    safe_payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "git status"}}
    )
    proc_ok = subprocess.run(
        [sys.executable, str(COMMAND_GUARD)],
        input=safe_payload,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc_ok.stdout.strip() == ""


async def test_claude_session_steer_quota_and_auth_rejected() -> None:
    real_settings = MANAGED_SETTINGS_FILE.read_text()
    success_events = (TRANSCRIPTS / "success-stream" / "events.jsonl").read_text()
    auth_events = (TRANSCRIPTS / "failure-auth" / "events.jsonl").read_text()

    turns = 0

    def handler(argv, env, stdin, cwd):
        nonlocal turns
        if argv[0] == "sh":
            return ExecResult(0, real_settings, "")
        turns += 1
        if turns == 1:
            return ExecResult(
                1,
                json.dumps(
                    {
                        "type": "result",
                        "is_error": True,
                        "result": "You've hit your session limit · resets 2am (UTC)",
                        "session_id": "sess-1",
                    }
                ),
                "",
            )
        if turns == 2:
            return ExecResult(0, success_events, "")
        return ExecResult(1, auth_events, "")

    ex = FakeExec(handler)
    session = EngineSession(ClaudeEngine(), _task(), model="claude-sonnet-4-6")
    session.attach(_ctx(ex, FakeReporter()))
    await session.start(_task(), {})

    d1 = await session.next_directive()
    assert d1 is not None and d1.kind == "quota"
    assert d1.quota is not None and d1.quota.until == datetime(
        2026, 10, 21, 2, 0, tzinfo=UTC
    )

    await session.apply_lease(_lease())
    d2 = await session.next_directive()
    assert d2 is not None and d2.kind == "complete"
    assert len(session.usage) == 2

    await session.inject("please double check")
    d3 = await session.next_directive()
    assert d3 is not None and d3.kind == "fail" and d3.reason == "provider_failure"
    # Second and third turns resumed on a session_id.
    cli_calls = [c[0] for c in ex.calls if c[0][0] == "claude"]
    assert "--resume" in cli_calls[1]
    assert "--resume" in cli_calls[2]


async def test_claude_turn_stdout_feeds_the_live_log_lines() -> None:
    real_settings = MANAGED_SETTINGS_FILE.read_text()
    success_events = (TRANSCRIPTS / "success-stream" / "events.jsonl").read_text()

    def handler(argv, env, stdin, cwd):
        if argv[0] == "sh":
            return ExecResult(0, real_settings, "")
        return ExecResult(0, success_events, "")

    session = EngineSession(ClaudeEngine(), _task(), model="claude-sonnet-4-6")
    session.attach(_ctx(FakeExec(handler)))
    await session.start(_task(), {})
    d = await session.next_directive()
    assert d is not None and d.kind == "complete"
    assert session.live.turns == 1 and not session.live.running
    lines = session.live.take()
    assert lines[0].startswith("claude started")
    assert lines[1:] == ["OK", "claude finished"]


async def test_integration_servers_reach_claude_by_file_and_follow_a_rotation() -> None:
    settings = MANAGED_SETTINGS_FILE.read_text()
    events = (TRANSCRIPTS / "success-stream" / "events.jsonl").read_text()
    fake = FakeExec(
        lambda argv, *_: ExecResult(0, settings if argv[0] == "sh" else events, "")
    )
    servers: dict[str, McpServerEntry] = {}
    ctx = _ctx(fake)
    ctx.mcp_servers = lambda: servers
    session = EngineSession(ClaudeEngine(), _task(), model=None)
    session.attach(ctx)

    def turns() -> list[tuple[tuple[str, ...], dict[str, str]]]:
        return [(argv, env) for argv, env, *_ in fake.calls if argv[0] == "claude"]

    def grant(n: int) -> dict[str, McpServerEntry]:
        return {
            "argus-integration-docs": McpServerEntry(
                "http", f"http://broker:7/mcp/g{n}"
            )
        }

    servers = grant(1)
    await session.start(_task(), {})
    await session.next_directive()
    servers = grant(2)
    await session.inject("go on")
    await session.next_directive()
    servers = {}
    await session.inject("once more")
    await session.next_directive()

    first, second, third = turns()
    for argv, env in (first, second):
        assert argv[argv.index("--mcp-config") + 1] == MCP_CONFIG
        # The broker is reached direct, also over a repository's own settings.
        assert env["NO_PROXY"].split(",")[-1] == "broker"
        pinned = json.loads(argv[argv.index("--settings") + 1])["env"]
        assert pinned["NO_PROXY"] == env["NO_PROXY"]
        assert "/mcp/g" not in json.dumps([argv, env])
    assert "--mcp-config" not in third[0]
    written = [c for path, c in fake.writes if path == MCP_CONFIG]
    assert [json.loads(c)["mcpServers"] for c in written] == [
        {k: {"type": v.type, "url": v.url} for k, v in s.items()}
        for s in (grant(1), grant(2), {})
    ]
