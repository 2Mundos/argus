"""Antigravity `agy` (`--output-format stream-json`) as an `Engine`.

The container holds a Gemini API key sentinel or an OAuth token stub; the Credential
Proxy's path-scoped CONNECT injection supplies the real credential on the wire. The
same engine runs as a paired executor through `argus-delegate agy` (`paired.py`).
"""

from datetime import datetime

from argus_core.accounts import AccountKind, AccountLease
from argus_core.quota import classify_quota

from argus_worker.sessions import wiring
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.claude import tail
from argus_worker.sessions.engine import Command, Outcome, Run, cli_missing
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.failures import (
    agy_auth_rejected,
    agy_quota_notice,
    agy_stream_quota_notice,
    is_agy_auth_message,
    json_objects,
)
from argus_worker.sessions.usage import parse_usage
from argus_worker.sessions.wiring import Wiring


def _conversation_id(events: list[dict[str, object]]) -> str | None:
    for event in reversed(events):
        if event.get("event") == "result":
            body = event.get("result")
            if isinstance(body, dict) and isinstance(body.get("conversation_id"), str):
                cid = body["conversation_id"].strip()
                if cid:
                    return cid
            if isinstance(event.get("conversation_id"), str):
                cid = str(event["conversation_id"]).strip()
                if cid:
                    return cid
    for event in events:
        if event.get("event") == "init" and isinstance(
            event.get("conversation_id"), str
        ):
            cid = str(event["conversation_id"]).strip()
            if cid:
                return cid
    return None


class AgyEngine:
    name = "agy"
    resumable = True

    def __init__(self) -> None:
        self.api_key_mode = False

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        self.api_key_mode = lease.kind == AccountKind.API_KEY
        return wiring.agy(lease, ctx.proxy)

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        return None

    def command(self, run: Run) -> Command:
        argv = ["agy"]
        if self.api_key_mode:
            argv += ["--settings", '{"modelProvider":"gemini"}']
        argv += [
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
        if run.model:
            argv += ["--model", run.model]
        if run.effort:
            argv += ["--effort", run.effort]
        if run.session_id:
            # `--resume` / `-r` aliases were added in agy 1.5.16; `--conversation`
            # works across both 1.5.12 and 1.6.1+.
            argv += ["--conversation", run.session_id]
        # No `-p`: agy then runs its print mode on stdin. Linux caps one argument at
        # 128 KiB, and a task spec can be longer.
        return Command(tuple(argv), stdin=run.prompt)

    def parse(self, result: ExecResult, now: datetime) -> Outcome:
        if missing := cli_missing(self.name, result):
            return missing
        usage = parse_usage("agy", result.stdout)
        events = json_objects(result.stdout)
        session_id = _conversation_id(events)
        final = next((e for e in reversed(events) if e.get("event") == "result"), None)
        body = final.get("result") if final else None
        if isinstance(body, dict) and body.get("status") == "SUCCESS":
            text = body.get("response")
            if isinstance(text, str) and is_agy_auth_message(text):
                return Outcome("auth", text, session_id=session_id, usage=usage)
            # agy ends a spent plan as a normal turn: the notice is the response, or the
            # response is empty after the notice was streamed.
            notice = agy_quota_notice(text)
            if notice is None and not (isinstance(text, str) and text.strip()):
                notice = agy_stream_quota_notice(events)
            hit = classify_quota(notice, "google", now) if notice else None
            if hit is not None:
                return Outcome(
                    "quota", hit.reason, hit, session_id=session_id, usage=usage
                )
            return Outcome(
                "complete",
                text if isinstance(text, str) else "",
                session_id=session_id,
                usage=usage,
            )
        out = f"{result.stdout}\n{result.stderr}"
        text = tail(out)
        if agy_auth_rejected(out) or "proxy_credential_expired" in out:
            return Outcome("auth", text, session_id=session_id, usage=usage)
        err_msg = body.get("error") if isinstance(body, dict) else None
        for candidate in (err_msg, result.stderr):
            if isinstance(candidate, str) and candidate.strip():
                for line in candidate.splitlines():
                    hit = classify_quota(line.strip(), "google", now)
                    if hit is not None:
                        return Outcome(
                            "quota",
                            hit.reason,
                            hit,
                            session_id=session_id,
                            usage=usage,
                        )
        return Outcome(
            "fail",
            text or f"agy exited with code {result.code}",
            session_id=session_id,
            usage=usage,
        )

    async def close(self) -> None:
        return None
