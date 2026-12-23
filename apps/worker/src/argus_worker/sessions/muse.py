"""Meta Muse (`muse exec --json`) as an `Engine`.

The container holds the `META_API_KEY` sentinel; the Credential Proxy's scoped
CONNECT injection supplies the real key on the wire. Muse needs an explicit model.
The prompt goes through a file (`promptVia: file` in `argus-delegate`).
"""

import shlex
from datetime import datetime

from argus_core.accounts import AccountLease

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
from argus_worker.sessions.failures import json_objects, muse_auth_rejected
from argus_worker.sessions.usage import parse_usage
from argus_worker.sessions.wiring import HOME, Wiring

PROMPT_FILE = f"{HOME}/tmp/muse-prompt.txt"  # noqa: S108 - container tmpfs


def exec_argv(workdir: str, model: str) -> list[str]:
    """The headless run every turn uses. Muse's own approval and Bubblewrap sandbox stay
    on; `harness_probe.py` checks these same arguments can run a shell command."""
    return [
        "muse",
        "exec",
        "--json",
        "--workspace",
        workdir,
        "--model",
        model,
        "--disable-request-user-input",
    ]


def final_text(stdout: str) -> str:
    """The answer in the run's last `run.terminal.*` record (Muse 1.4.25), or ""."""
    for event in reversed(json_objects(stdout)):
        payload = event.get("payload")
        if str(event.get("payload_type", "")).startswith("run.terminal."):
            text = payload.get("text") if isinstance(payload, dict) else None
            return text if isinstance(text, str) else ""
    return ""


class MuseEngine:
    name = "muse"
    resumable = False

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        return wiring.muse(lease, ctx.proxy)

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        return None

    def command(self, run: Run) -> Command:
        if not run.model:
            raise EngineError(ENVIRONMENT, "muse needs an explicit model")
        argv = exec_argv(run.workdir, run.model)
        if run.effort:
            argv += ["--reasoning-effort", run.effort]
        argv += ["--prompt-file", PROMPT_FILE]
        home_tmp = shlex.quote(f"{HOME}/tmp")  # noqa: S108
        script = f"mkdir -p {home_tmp} && cat > {PROMPT_FILE} && {shlex.join(argv)}"
        return Command(("sh", "-c", script), stdin=run.prompt)

    def parse(self, result: ExecResult, now: datetime) -> Outcome:
        if missing := cli_missing(self.name, result):
            return missing
        usage = parse_usage("muse", result.stdout)
        out = f"{result.stdout}\n{result.stderr}"
        if muse_auth_rejected(out):
            return Outcome("auth", tail(out), usage=usage)
        if result.code != 0:
            return Outcome(
                "fail", tail(out) or f"muse exited with code {result.code}", usage=usage
            )
        text = final_text(result.stdout) or tail(result.stdout)
        return Outcome("complete", text, usage=usage)

    async def close(self) -> None:
        return None
