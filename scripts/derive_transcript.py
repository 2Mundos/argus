#!/usr/bin/env python3
"""Derive an engine transcript's expected.json draft with the native worker's parsers.

    scripts/derive_transcript.py <engine> <events.jsonl> [stderr.txt]

Prints what `argus_worker.sessions` and `argus_worker.relays.stderr_tail` derive from a
recording, in the shape of `expected.json` (packages/worker-tools/fixtures/transcripts/
README.md). It replaces `transcripts-derive.ts` (bun) for the engines whose parser
exists in apps/worker: claude, codex, cursor and agy, including `sessionTail.failure`
(`classify_generic_failure_tail`). Not derived here, so
`scripts/record_transcript.py --derive nanoclaw` stays the only way to draft Copilot
(the native worker does not run it).
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from argus_worker.relays.stderr_tail import (
    classify_generic_failure_tail,
    is_oom_kill,
    read_session_evidence,
    session_tail,
)
from argus_worker.sessions.failures import (
    agy_auth_rejected,
    derive_claude,
    derive_codex,
    json_objects,
)
from argus_worker.sessions.usage import parse_usage

NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)
REPLAY_CONTAINER = "argus-transcript-replay"
NATIVE_ENGINES = ("claude", "codex", "cursor", "agy")
GENERIC_NOTICE = "the agent run failed"
ENGINE_PROVIDER = {
    "claude": "anthropic",
    "codex": "openai",
    "cursor": "cursor",
    "agy": "google",
}


def _last(events: list[dict[str, Any]], pred: Any) -> dict[str, Any]:
    return next((e for e in reversed(events) if pred(e)), {})


def _present(fields: dict[str, Any]) -> dict[str, Any]:
    """The fields a JSON.stringify of the TypeScript derivation would keep (not undefined)."""
    return {k: v for k, v in fields.items() if v is not None}


def _claude(events: list[dict[str, Any]], _stdout: str) -> dict[str, Any]:
    d = derive_claude(events, NOW)
    return {
        "result": _present(
            {
                "is_error": d.is_error,
                "subtype": d.subtype,
                "terminal_reason": d.terminal_reason,
            }
        ),
        "rateLimitError": d.rate_limit_error,
        "rateLimitFailure": d.rate_limit_failure,
        "authExpiredError": d.auth_expired_error,
        "authExpiredFailure": d.auth_expired_failure,
    }


def _codex(events: list[dict[str, Any]], _stdout: str) -> dict[str, Any]:
    d = derive_codex(events)
    return {
        "turnFailed": d.turn_failed,
        "codexUsageLimitFailure": d.usage_limit_failure,
        "usage": d.usage,
    }


def _cursor(events: list[dict[str, Any]], stdout: str) -> dict[str, Any]:
    result = _last(events, lambda e: e.get("type") == "result")
    return {
        "result": _present(
            {"is_error": result.get("is_error"), "subtype": result.get("subtype")}
        ),
        "usageRecordPresent": isinstance(result.get("usage"), dict),
        "usage": parse_usage("agent", stdout),
    }


def _agy(events: list[dict[str, Any]], stdout: str) -> dict[str, Any]:
    result = _last(events, lambda e: e.get("event") == "result").get("result") or {}
    return {
        "result": _present(
            {
                "status": result.get("status"),
                "finished_reason": result.get("finished_reason"),
            }
        ),
        "authRejected": agy_auth_rejected(stdout),
        "usage": parse_usage("agy", stdout),
    }


DERIVE = {"claude": _claude, "codex": _codex, "cursor": _cursor, "agy": _agy}


async def derive_session_tail(
    stdout: str, stderr: str, provider: str | None = None
) -> dict[str, Any]:
    """The tail a replayed run leaves: read as `docker logs` streams, with no
    `docker inspect` recorded (no exit code, no OOM flag), redacted, capped and
    refined by `classify_generic_failure_tail`."""

    async def run(args: list[str]) -> tuple[str, str]:
        if args[0] == "inspect":
            raise RuntimeError("not recorded")
        return stdout, stderr

    evidence = await read_session_evidence(run, REPLAY_CONTAINER)
    tail = session_tail(evidence)
    failure = classify_generic_failure_tail(
        {"kind": "failed", "reason": GENERIC_NOTICE},
        tail.text,
        provider,
        now=NOW,
    )
    return {
        "exitCode": evidence.exit_code,
        "oomKill": is_oom_kill(evidence, REPLAY_CONTAINER),
        "bytes": tail.bytes,
        "truncated": tail.truncated,
        "failure": failure,
    }


def derive_case(engine: str, stdout: str, stderr: str = "") -> dict[str, Any]:
    """Everything expected.json holds for one case."""
    if engine not in DERIVE:
        raise ValueError(
            f"no native parser for {engine!r} (native: {', '.join(NATIVE_ENGINES)})"
        )
    events = json_objects(stdout)
    return {
        **DERIVE[engine](events, stdout),
        "sessionTail": asyncio.run(
            derive_session_tail(stdout, stderr, ENGINE_PROVIDER[engine])
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("engine", choices=NATIVE_ENGINES)
    parser.add_argument("output", type=Path)
    parser.add_argument("stderr", type=Path, nargs="?")
    args = parser.parse_args(argv)
    derived = derive_case(
        args.engine,
        args.output.read_text(),
        args.stderr.read_text() if args.stderr else "",
    )
    print(json.dumps(derived, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
