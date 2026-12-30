"""Codex (`codex exec --json`) as an `Engine`, with the bwrap sandbox and hook trust.

The seccomp and AppArmor profiles are applied to the container at start (`runner`,
`packages/worker-tools/security/`); a Codex turn refuses to run unless the container
carries the bwrap marker. The command guard is a `PreToolUse` hook in
`~/.codex/hooks.json` that Codex skips unless it is trusted, so the adapter trusts
exactly that hook through `codex app-server` (`hooks/list`, `config/batchWrite`) and
fails closed before the first turn (codex-hook-trust spec).
"""

import asyncio
import json
import posixpath
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from argus_core.accounts import AccountLease
from argus_core.quota import QuotaHit, auth_expired_output, sanitize_notice

from argus_worker.integrations.install import MCP_SERVER_PREFIX
from argus_worker.integrations.types import McpServerEntry
from argus_worker.runner import DockerProcess
from argus_worker.sessions import wiring
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.claude import tail
from argus_worker.sessions.engine import (
    ENVIRONMENT,
    Command,
    EngineError,
    Outcome,
    Run,
    cli_missing,
)
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.failures import (
    codex_quota,
    codex_turn_failure_text,
    derive_codex,
    json_objects,
)
from argus_worker.sessions.usage import parse_usage
from argus_worker.sessions.wiring import HOME, SHELL_SHIM, File, Wiring

GUARD_SCRIPT = "/usr/local/lib/argus/command_guard.py"
GUARD_COMMAND = f"python3 {GUARD_SCRIPT}"
GUARD_TIMEOUT_S = 10
GUARD_MATCHER = "Bash"  # Codex names its shell tool "Bash" for hook matchers
HOOKS_PATH = f"{HOME}/.codex/hooks.json"
CONFIG_PATH = f"{HOME}/.codex/config.toml"
MCP_TABLE = re.compile(rf'\s*\[mcp_servers\."?{re.escape(MCP_SERVER_PREFIX)}')
HASH = re.compile(r"sha256:[0-9a-f]{64}")
AUTH_REJECTED = re.compile(r"unexpected status (?:401|403)\b|\b401 Unauthorized", re.I)
# The resource shim (agent-resource-hygiene spec 3.3): Codex's command shells read
# BASH_ENV. A repository's `.codex/config.toml` shell policy could drop it; `-c` beats
# that file, and its `include_only` would filter out even a pinned `set`.
SHELL_ENV = {"BASH_ENV": SHELL_SHIM}
SHELL_PINS = (
    "-c",
    f'shell_environment_policy.set.BASH_ENV="{SHELL_SHIM}"',
    "-c",
    "shell_environment_policy.include_only=[]",
)


def _toml_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _validate_bridge_root(path: str, workdir: str) -> str:
    """Confirm the extra writable root is a narrow bridge directory, never `.git`,
    a parent of `workdir`, or another workspace."""
    if (
        not path
        or not path.startswith("/")
        or any(c in path for c in ("\x00", "\n", "\r"))
    ):
        raise EngineError(
            ENVIRONMENT, f"env_guard_missing: invalid Codex writable root: {path!r}"
        )
    norm = posixpath.normpath(path)
    if norm != path.rstrip("/") and path != "/":
        raise EngineError(
            ENVIRONMENT,
            f"env_guard_missing: non-normalized Codex writable root: {path!r}",
        )
    parts = [p for p in norm.split("/") if p]
    if not parts or ".." in parts or ".git" in parts:
        raise EngineError(
            ENVIRONMENT, f"env_guard_missing: forbidden Codex writable root: {path!r}"
        )
    work_norm = posixpath.normpath(workdir) if workdir.startswith("/") else ""
    if work_norm and (
        norm == work_norm
        or work_norm.startswith(norm + "/")
        or norm.startswith(work_norm + "/")
    ):
        raise EngineError(
            ENVIRONMENT,
            f"env_guard_missing: Codex writable root overlaps workspace: {path!r}",
        )
    return norm


def sandbox_config_toml(
    *, repo_writable: bool, git_bridge_dir: str | None = None, workdir: str = ""
) -> str:
    """Codex `config.toml` sandbox block for both initial and resumed sessions.

    Read-only tasks pin `sandbox_mode = "read-only"` with no extra writable roots.
    `repository:write` tasks pin `sandbox_mode = "workspace-write"` (keeping `.git`
    read-only and network restricted) and, when offered, add only the narrow host
    git-bridge directory as a writable root.
    """
    if not repo_writable:
        return 'sandbox_mode = "read-only"\n'
    lines = ['sandbox_mode = "workspace-write"']
    if git_bridge_dir:
        safe = _validate_bridge_root(git_bridge_dir, workdir)
        lines += [
            "",
            "[sandbox_workspace_write]",
            f'writable_roots = ["{_toml_str(safe)}"]',
        ]
    return "\n".join(lines) + "\n"


def with_mcp_servers(config: str, servers: Mapping[str, McpServerEntry]) -> str:
    """`config` with its `argus-integration-*` MCP servers replaced by `servers`. Every
    other table stays, the hook trust Codex wrote included."""
    kept: list[str] = []
    ours = False
    for line in config.splitlines():
        if line.lstrip().startswith("["):
            ours = bool(MCP_TABLE.match(line))
        if not ours:
            kept.append(line)
    for name, entry in servers.items():
        kept += [
            "",
            f'[mcp_servers."{_toml_str(name)}"]',
            f'url = "{_toml_str(entry.url)}"',
            # `codex exec` has nobody to approve a call, and refuses those that would
            # ask. The broker enforces the integration's tool policy.
            'default_tools_approval_mode = "approve"',
        ]
    return "\n".join(kept).rstrip() + "\n"


def hooks_json() -> str:
    return json.dumps(
        {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": GUARD_MATCHER,
                        "hooks": [
                            {
                                "type": "command",
                                "command": GUARD_COMMAND,
                                "timeout": GUARD_TIMEOUT_S,
                            }
                        ],
                    }
                ]
            }
        }
    )


def trust_error(text: str) -> EngineError:
    return EngineError(ENVIRONMENT, f"env_guard_missing: Codex hook trust: {text}")


INITIALIZE = {
    "id": 1,
    "method": "initialize",
    "params": {"clientInfo": {"name": "argus-worker", "version": "0"}},
}
RPC_TIMEOUT_S = 60.0  # the whole exchange: handshake and one request
EXIT_GRACE_S = 2.0  # how long a finished app-server gets to exit after stdin closes


async def _response(proc: DockerProcess, want: int, method: str) -> dict[str, Any]:
    """The JSON-RPC result object for id `want`. Blank lines, other ids and
    notifications are skipped; non-JSON lines are skipped and counted."""
    noise = 0
    while (line := await proc.read_line()) is not None:
        text = line.strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except ValueError:
            if re.search(rf'"id"\s*:\s*{want}\b', text):
                raise trust_error(f"{method} returned a malformed response") from None
            noise += 1
            continue
        if not isinstance(msg, dict):
            noise += 1
            continue
        mid = msg.get("id")
        if type(mid) is not int or mid != want or "method" in msg:
            continue
        if "error" in msg:
            err = msg["error"]
            detail = err.get("message") if isinstance(err, dict) else err
            raise trust_error(f"{method} failed: {tail(str(detail), 200)}")
        result = msg.get("result")
        if not isinstance(result, dict):
            raise trust_error(f"{method} returned a result that is not an object")
        return result
    code = await proc.wait()
    stderr = tail(proc.stderr_tail())
    raise trust_error(
        f"{method} returned no response (exit {code}"
        + (f", {noise} non-JSON lines ignored" if noise else "")
        + (f", stderr: {stderr}" if stderr else "")
        + ")"
    )


async def rpc(
    ctx: SessionContext, env: dict[str, str], method: str, params: dict[str, Any]
) -> Any:
    """One app-server session, stdin held open until the answer: `initialize` (id 1),
    wait for its response, `initialized`, the request (id 2), wait for its response.
    Codex exits when stdin closes, so closing it early loses the answer. Bounded by
    `RPC_TIMEOUT_S`; the child is always stopped and reaped, also on cancellation."""
    proc = await ctx.exec.start(
        ["codex", "app-server", "--listen", "stdio://"], env=env
    )
    clean = False
    try:
        try:
            async with asyncio.timeout(RPC_TIMEOUT_S):
                await proc.send(json.dumps(INITIALIZE))
                await _response(proc, 1, "initialize")
                await proc.send(json.dumps({"method": "initialized"}))
                await proc.send(
                    json.dumps({"id": 2, "method": method, "params": params})
                )
                result = await _response(proc, 2, method)
                clean = True
                return result
        except TimeoutError:
            stderr = tail(proc.stderr_tail())
            raise trust_error(
                f"{method} timed out after {RPC_TIMEOUT_S:g}s"
                + (f" (stderr: {stderr})" if stderr else "")
            ) from None
    finally:
        await proc.stop(grace=EXIT_GRACE_S if clean else 0.0)


def _listed(result: Any, cwd: str) -> list[dict[str, Any]]:
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        raise trust_error("hooks/list returned no data")
    entry = next((d for d in data if isinstance(d, dict) and d.get("cwd") == cwd), None)
    entry = entry or (data[0] if data else None)
    if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
        raise trust_error("hooks/list returned no hooks array")
    if entry.get("errors"):
        raise trust_error(
            f"hooks/list reported errors: {json.dumps(entry['errors'])[:300]}"
        )
    return [h for h in entry["hooks"] if isinstance(h, dict)]


def _is_guard(hook: dict[str, Any]) -> bool:
    return (
        hook.get("eventName") == "preToolUse"
        and hook.get("command") == GUARD_COMMAND
        and hook.get("matcher") == GUARD_MATCHER
        and hook.get("source") == "user"
        and hook.get("sourcePath") == HOOKS_PATH
    )


async def establish_hook_trust(
    ctx: SessionContext, env: dict[str, str], cwd: str
) -> None:
    """Trust the guard hook by the hash Codex computed, then read it back. Raises
    unless the hook is listed, enabled and `trusted` (no thread starts otherwise)."""
    probe = await ctx.exec.run(["test", "-r", GUARD_SCRIPT])
    if probe.code != 0:
        raise trust_error(f"{GUARD_SCRIPT} is missing from this image")
    hooks = _listed(await rpc(ctx, env, "hooks/list", {"cwds": [cwd]}), cwd)
    guard = next((h for h in hooks if _is_guard(h)), None)
    if guard is None:
        raise trust_error(f"the guard hook is not registered in {HOOKS_PATH}")
    if not guard.get("enabled"):
        raise trust_error("the guard hook is disabled")
    status = guard.get("trustStatus")
    if status != "trusted":
        if status not in ("untrusted", "modified"):
            raise trust_error(f"the guard hook has trust status {status!r}")
        digest = guard.get("currentHash")
        if not isinstance(digest, str) or not HASH.fullmatch(digest):
            raise trust_error("the guard hook has an unusable hash")
        await rpc(
            ctx,
            env,
            "config/batchWrite",
            {
                "edits": [
                    {
                        "keyPath": "hooks.state",
                        "mergeStrategy": "upsert",
                        "value": {guard["key"]: {"trusted_hash": digest}},
                    }
                ],
                "reloadUserConfig": True,
            },
        )
    after = next(
        (
            h
            for h in _listed(await rpc(ctx, env, "hooks/list", {"cwds": [cwd]}), cwd)
            if _is_guard(h)
        ),
        None,
    )
    if (
        after is None
        or not after.get("enabled")
        or after.get("trustStatus") != "trusted"
    ):
        shown = after.get("trustStatus") if after else "not listed"
        raise trust_error(
            f"the guard hook is {shown} after trusting; refusing to start a thread"
        )


async def require_bwrap(ctx: SessionContext) -> None:
    result = await ctx.exec.run(["sh", "-c", 'test "$ARGUS_CODEX_SANDBOX" = bwrap'])
    if result.code != 0:
        raise EngineError(
            ENVIRONMENT,
            "env_guard_missing: Codex needs the bwrap sandbox profile on the container "
            "(set ARGUS_WORKER_CODEX_BWRAP=1 with the seccomp and AppArmor profiles)",
        )


class CodexEngine:
    name = "codex"
    resumable = True

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        w = wiring.codex(lease, ctx.proxy)
        sandbox_block = sandbox_config_toml(
            repo_writable=ctx.repo_writable,
            git_bridge_dir=ctx.git_bridge_dir if ctx.repo_writable else None,
            workdir=ctx.workdir,
        )
        updated = False
        for i, f in enumerate(w.files):
            if f.path == CONFIG_PATH:
                prefix = f.content if f.content.endswith("\n") else f.content + "\n"
                w.files[i] = File(f.path, prefix + sandbox_block, f.mode)
                updated = True
                break
        if not updated:
            w.files.append(File(CONFIG_PATH, sandbox_block))
        w.files.append(File(HOOKS_PATH, hooks_json()))
        return w

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        await require_bwrap(ctx)
        await establish_hook_trust(ctx, env, ctx.workdir)

    async def mcp(
        self, ctx: SessionContext, servers: Mapping[str, McpServerEntry]
    ) -> None:
        read = await ctx.exec.run(["cat", CONFIG_PATH])
        if read.code != 0:
            raise EngineError(ENVIRONMENT, f"worker_env: {CONFIG_PATH} is unreadable")
        await ctx.exec.write_file(CONFIG_PATH, with_mcp_servers(read.stdout, servers))

    def command(self, run: Run) -> Command:
        sandbox = "workspace-write" if run.repo_writable else "read-only"
        shared = ["--json", "--skip-git-repo-check", *SHELL_PINS]
        if run.model:
            shared += ["-m", run.model]
        if run.effort:
            shared += ["-c", f'model_reasoning_effort="{run.effort}"']
        if run.session_id:
            return Command(
                (
                    "codex",
                    "exec",
                    "resume",
                    *shared,
                    "-c",
                    f'sandbox_mode="{sandbox}"',
                    run.session_id,
                    "-",
                ),
                stdin=run.prompt,
                env=dict(SHELL_ENV),
            )
        return Command(
            (
                "codex",
                "exec",
                *shared,
                "-C",
                run.workdir,
                "-s",
                sandbox,
                "-",
            ),
            stdin=run.prompt,
            env=dict(SHELL_ENV),
        )

    def parse(self, result: ExecResult, now: datetime) -> Outcome:
        if missing := cli_missing(self.name, result):
            return missing
        events = json_objects(result.stdout)
        o = derive_codex(events)
        usage = parse_usage("codex", result.stdout)
        hit = codex_quota(o, now)
        if hit is not None:
            return Outcome("quota", hit.reason, hit, o.thread_id, usage)
        if o.turn_failed or (result.code != 0 and o.last_message is None):
            text = codex_turn_failure_text(
                o, events, stderr=result.stderr, exit_code=result.code
            )
            # Only what the CLI said of its own turn: `text` also quotes the model and
            # the commands it ran, whose 401 is not this login's.
            said = o.error or result.stderr
            if auth_expired_output(said) is not None:
                exp = QuotaHit(sanitize_notice(text), None, "auth_expired")
                return Outcome("quota", exp.reason, exp, o.thread_id, usage)
            kind = "auth" if AUTH_REJECTED.search(said) else "fail"
            return Outcome(kind, text, session_id=o.thread_id, usage=usage)
        return Outcome(
            "complete", o.last_message or "", session_id=o.thread_id, usage=usage
        )

    async def close(self) -> None:
        return None
