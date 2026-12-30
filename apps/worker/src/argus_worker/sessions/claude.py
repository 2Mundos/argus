"""Claude Code headless (`claude -p --output-format stream-json`) as an `Engine`.

The command guard, repeat guard and commit-attribution check are the image's managed
settings (`/etc/claude-code/managed-settings.json`): the adapter never writes them, it
refuses to run a turn when they are missing. The credential is the proxy lease token
in place of the API key or OAuth token (Mode A), or the sentinel login (Mode B).
"""

import json
from collections.abc import Mapping
from datetime import datetime

from argus_core.accounts import AccountLease
from argus_core.quota import sanitize_notice

from argus_worker.integrations.types import McpServerEntry
from argus_worker.sessions import wiring
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.engine import (
    ENVIRONMENT,
    Command,
    EngineError,
    Outcome,
    Run,
    cli_missing,
)
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.failures import claude_quota, derive_claude, json_objects
from argus_worker.sessions.usage import parse_usage
from argus_worker.sessions.wiring import HOME, SHELL_SHIM, Wiring

MANAGED_SETTINGS = "/etc/claude-code/managed-settings.json"
MCP_CONFIG = f"{HOME}/.argus-mcp.json"
GUARD_DIR = "/usr/local/lib/argus"
GUARD_FILES = ("command_guard.py", "repeat_guard.py", "commit_attribution.py")
# What decides where Claude Code sends its API calls. A repository's settings `env` beats
# the process environment, so the attempt's values go on the command line, which beats it.
ROUTE_ENV = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_UNIX_SOCKET",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_GATEWAY",
    "CLAUDE_CODE_USE_VERTEX",
    "ALL_PROXY",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "all_proxy",
    "https_proxy",
    "http_proxy",
    "no_proxy",
)


# The resource shim (agent-resource-hygiene spec 3.3). Claude Code's command shells source
# CLAUDE_ENV_FILE; their stdin is a socket, so only the shells below them read BASH_ENV.
SHELL_ENV = {"BASH_ENV": SHELL_SHIM, "CLAUDE_ENV_FILE": SHELL_SHIM}


def route_settings(
    env: Mapping[str, str], more: Mapping[str, str] | None = None
) -> str:
    """`--settings` that pin the API route to `env`, and `more` as given. An unset route
    name is pinned empty, which Claude Code and `argus-delegate` read as unset."""
    route = {name: env.get(name, "") for name in ROUTE_ENV}
    return json.dumps({"env": route | dict(more or {})})


def base_argv(env: Mapping[str, str]) -> list[str]:
    """Every turn's arguments; `harness_probe.py` proves these same ones work."""
    return [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "bypassPermissions",
        "--settings",
        route_settings(env, SHELL_ENV),
    ]


def tail(text: str, limit: int = 300) -> str:
    return sanitize_notice(" ".join(text.split())[-limit:], limit)


def registers_command_guard(settings: object) -> bool:
    """True when Claude managed settings register `command_guard.py` on PreToolUse Bash."""
    if not isinstance(settings, dict):
        return False
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    pre = hooks.get("PreToolUse")
    if not isinstance(pre, list):
        return False
    for entry in pre:
        if not isinstance(entry, dict):
            continue
        matcher = entry.get("matcher")
        if not isinstance(matcher, str) or "Bash" not in matcher.split("|"):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list) and any(
            isinstance(h, dict) and "command_guard.py" in str(h.get("command", ""))
            for h in inner
        ):
            return True
    return False


async def require_guards(ctx: SessionContext) -> None:
    """The guards are baked into the image; a missing or unhooked one fails the attempt."""
    paths = [MANAGED_SETTINGS, *(f"{GUARD_DIR}/{f}" for f in GUARD_FILES)]
    checks = " && ".join(f"test -r {p}" for p in paths)
    result = await ctx.exec.run(["sh", "-c", f"{checks} && cat {MANAGED_SETTINGS}"])
    if result.code != 0:
        raise EngineError(
            ENVIRONMENT,
            "env_guard_missing: the image lacks the Claude managed settings or a guard",
        )
    try:
        doc = json.loads(result.stdout)
    except ValueError as err:
        raise EngineError(
            ENVIRONMENT,
            "env_guard_missing: Claude managed settings is malformed JSON",
        ) from err
    if not registers_command_guard(doc):
        raise EngineError(
            ENVIRONMENT,
            "env_guard_missing: Claude managed settings does not register command_guard.py on Bash",
        )


def claude_outcome(
    result: ExecResult, now: datetime, usage_engine: str = "claude"
) -> Outcome:
    events = json_objects(result.stdout)
    o = derive_claude(events, now)
    usage = parse_usage(usage_engine, result.stdout)
    if o.auth_expired_failure is not None:
        # The provider's own words, beside the SDK's fixed label.
        text = ": ".join(
            x for x in (o.auth_expired_error, tail(o.result_text or "")) if x
        )
        return Outcome("auth", text, session_id=o.session_id, usage=usage)
    hit = claude_quota(o, now)
    if hit is not None:
        return Outcome("quota", hit.reason, hit, o.session_id, usage)
    if o.is_error is False:
        return Outcome(
            "complete", o.result_text or "", session_id=o.session_id, usage=usage
        )
    text = o.result_text if o.is_error else None
    return Outcome(
        "fail",
        text
        or tail(result.stderr)
        or f"claude exited with code {result.code} without a result",
        session_id=o.session_id,
        usage=usage,
    )


class ClaudeEngine:
    name = "claude"
    resumable = True

    def __init__(self) -> None:
        self._env: Mapping[str, str] = {}
        self._mcp = False

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        return wiring.claude(lease, ctx.proxy)

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        self._env = env  # by reference: the bridge adds its URL after this
        if env.get("ARGUS_COMMAND_GUARD", "").lower() not in ("0", "off"):
            await require_guards(ctx)

    async def mcp(
        self, ctx: SessionContext, servers: Mapping[str, McpServerEntry]
    ) -> None:
        entries = {k: {"type": v.type, "url": v.url} for k, v in servers.items()}
        await ctx.exec.write_file(MCP_CONFIG, json.dumps({"mcpServers": entries}))
        self._mcp = bool(servers)

    def command(self, run: Run) -> Command:
        argv = base_argv(self._env)
        if self._mcp:
            argv += ["--mcp-config", MCP_CONFIG]
        if run.model:
            argv += ["--model", run.model]
        if run.effort:
            argv += ["--effort", run.effort]
        if run.session_id:
            argv += ["--resume", run.session_id]
        return Command(tuple(argv), stdin=run.prompt, env=dict(SHELL_ENV))

    def parse(self, result: ExecResult, now: datetime) -> Outcome:
        return cli_missing(self.name, result) or claude_outcome(result, now)

    async def close(self) -> None:
        return None
