"""Cursor `agent` (`agent -p --output-format stream-json`) as an `Engine`.

The container holds a sentinel `auth.json` and `cli-config.json` (HTTP/1.1); the real
access token is added on the wire by the Credential Proxy's scoped CONNECT, only for
`api2.cursor.sh` `/agent.v1.*` and `/aiserver.v1.*`. The proxy rejects a token within
five minutes of its expiry, so an expired login surfaces here as an auth rejection.
"""

from datetime import datetime

from argus_core.accounts import AccountLease

from argus_worker.sessions import wiring
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.claude import tail
from argus_worker.sessions.engine import Command, Outcome, Run, cli_missing
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.failures import auth_rejected_text, json_objects
from argus_worker.sessions.usage import parse_usage
from argus_worker.sessions.wiring import Wiring

CURSOR_HOST = "api2.cursor.sh"
CURSOR_PATHS = ("/agent.v1.*", "/aiserver.v1.*")
BACKGROUND_SHELL_TIMEOUT_S = 30


class CursorEngine:
    name = "agent"
    resumable = False

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        return wiring.cursor(lease, ctx.proxy)

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        return None

    def command(self, run: Run) -> Command:
        argv = [
            "agent",
            "-p",
            "--output-format",
            "stream-json",
            "--workspace",
            run.workdir,
            "--trust",
            # It would unpack its newest release (over 500 MB) into HOME, a small tmpfs.
            "--disable-auto-update",
            "--background-shell-timeout",
            str(BACKGROUND_SHELL_TIMEOUT_S),
            "--force",
        ]
        if run.model:
            argv += ["--model", run.model]
        # On stdin: Linux caps one argument at 128 KiB, and a task spec can be longer.
        return Command(tuple(argv), stdin=run.prompt)

    def parse(self, result: ExecResult, now: datetime) -> Outcome:
        if missing := cli_missing(self.name, result):
            return missing
        usage = parse_usage("agent", result.stdout)
        final = next(
            (
                e
                for e in reversed(json_objects(result.stdout))
                if e.get("type") == "result"
            ),
            None,
        )
        if final is not None and final.get("is_error") is False:
            text = final.get("result")
            return Outcome(
                "complete", text if isinstance(text, str) else "", usage=usage
            )
        text = final.get("result") if final else None
        text = (
            text
            if isinstance(text, str) and text
            else tail(result.stderr + result.stdout)
        )
        combined = f"{result.stderr}\n{text}"
        if "proxy_credential_unavailable" in combined:
            return Outcome("fail", text, usage=usage, reason="account_unavailable")
        if auth_rejected_text(combined):
            return Outcome("auth", text, usage=usage)
        return Outcome(
            "fail", text or f"agent exited with code {result.code}", usage=usage
        )

    async def close(self) -> None:
        return None
