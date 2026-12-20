"""Parity tests against the shared NanoClaw and core fixtures."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from argus_core.quota import classify_quota
from argus_worker.sessions.agy import AgyEngine
from argus_worker.sessions.claude import claude_outcome
from argus_worker.sessions.codex import CodexEngine
from argus_worker.sessions.cursor import CursorEngine
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.failures import (
    agy_auth_rejected,
    claude_quota,
    codex_turn_failure_text,
    codex_usage_limit_failure,
    derive_claude,
    derive_codex,
    json_objects,
)
from argus_worker.sessions.usage import parse_usage

ROOT = Path(__file__).resolve().parents[4]
TRANSCRIPTS = ROOT / "packages" / "worker-tools" / "fixtures" / "transcripts"
ENGINE_FIXTURES = ROOT / "packages" / "worker-tools" / "engines" / "fixtures"
QUOTA_FIXTURE = ROOT / "packages" / "core" / "tests" / "fixtures" / "quota-notices.json"

NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)


def _read_transcript(engine: str, case: str) -> tuple[str, str, dict]:
    d = TRANSCRIPTS / engine / case
    events = (d / "events.jsonl").read_text() if (d / "events.jsonl").exists() else ""
    stderr = (d / "stderr.txt").read_text() if (d / "stderr.txt").exists() else ""
    expected = json.loads((d / "expected.json").read_text())
    return events, stderr, expected


@pytest.mark.parametrize(
    "case",
    [
        "failure-auth",
        "failure-network",
        "failure-oom",
        "success-result",
        "success-stream",
    ],
)
def test_claude_transcripts_match_expected_json(case: str) -> None:
    events_text, stderr, expected = _read_transcript("claude", case)
    derived = derive_claude(json_objects(events_text), NOW)
    exp_res = expected["result"]
    assert derived.is_error == exp_res.get("is_error")
    assert derived.subtype == exp_res.get("subtype")
    assert derived.terminal_reason == exp_res.get("terminal_reason")
    assert derived.rate_limit_error == expected["rateLimitError"]
    assert derived.rate_limit_failure == expected["rateLimitFailure"]
    assert derived.auth_expired_error == expected["authExpiredError"]
    assert derived.auth_expired_failure == expected["authExpiredFailure"]

    outcome = claude_outcome(
        ExecResult(0 if case.startswith("success") else 1, events_text, stderr), NOW
    )
    if case == "failure-auth":
        assert outcome.kind == "auth"
    elif case.startswith("success"):
        assert outcome.kind == "complete"
    else:
        assert outcome.kind == "fail"
        assert outcome.quota is None


def test_codex_failure_unauth_transcript_matches_expected_json() -> None:
    events_text, stderr, expected = _read_transcript("codex", "failure-unauth")
    derived = derive_codex(json_objects(events_text))
    assert derived.turn_failed is expected["turnFailed"]
    assert derived.usage_limit_failure == expected["codexUsageLimitFailure"]
    assert derived.usage == expected["usage"]

    outcome = CodexEngine().parse(ExecResult(1, events_text, stderr), NOW)
    assert outcome.kind == "auth"
    assert outcome.quota is None


def test_codex_turn_failure_includes_redacted_assistant_message_and_command() -> None:
    events = [
        {"type": "thread.started", "thread_id": "th-1"},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "Running tests now."},
        },
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "git push",
                "exit_code": 1,
                "aggregated_output": "error: denied\nBearer sk-secret-token-abc123",
            },
        },
        {"type": "turn.failed", "error": {"message": "turn aborted"}},
    ]
    derived = derive_codex(events)
    text = codex_turn_failure_text(derived, events)
    assert "Last assistant message: Running tests now." in text
    assert "Failing command: git push (exit 1):" in text
    assert "denied" in text
    assert "sk-secret" not in text
    assert "[redacted]" in text
    assert text.endswith("turn aborted")


def test_cursor_success_stream_transcript_matches_expected_json() -> None:
    events_text, stderr, expected = _read_transcript("cursor", "success-stream")
    usage = parse_usage("agent", events_text)
    assert usage == expected["usage"]

    outcome = CursorEngine().parse(ExecResult(0, events_text, stderr), NOW)
    assert outcome.kind == "complete"
    assert outcome.usage == expected["usage"]


@pytest.mark.parametrize("case", ["success-stream", "failure-auth"])
def test_agy_transcripts_match_expected_json(case: str) -> None:
    events_text, stderr, expected = _read_transcript("agy", case)
    assert agy_auth_rejected(events_text) is expected["authRejected"]
    usage = parse_usage("agy", events_text)
    assert usage == expected["usage"]

    events = json_objects(events_text)
    result = next(
        (e.get("result") for e in reversed(events) if e.get("event") == "result"),
        {},
    )
    assert isinstance(result, dict)
    for key, val in expected["result"].items():
        assert result.get(key) == val

    outcome = AgyEngine().parse(
        ExecResult(0 if case.startswith("success") else 3, events_text, stderr), NOW
    )
    if case == "failure-auth":
        assert outcome.kind == "auth"
    else:
        assert outcome.kind == "complete"
    assert outcome.usage == expected["usage"]


def test_shared_quota_notices_fixture_parity() -> None:
    cases = json.loads(QUOTA_FIXTURE.read_text())
    for c in cases:
        provider = c["provider"]
        notice = c["notice"]
        at = (
            datetime.fromisoformat(c["now"].replace("Z", "+00:00"))
            if "now" in c
            else NOW
        )
        hit = classify_quota(notice, provider, at)
        assert (hit is not None) is c["exhausted"], f"{provider}: {notice}"
        if c["exhausted"]:
            assert hit is not None
            if "until" in c:
                expected_until = (
                    datetime.fromisoformat(c["until"].replace("Z", "+00:00"))
                    if c["until"] is not None
                    else None
                )
                assert hit.until == expected_until
            if "reset_status" in c:
                assert hit.reset_status == c["reset_status"]

        if provider == "openai":
            is_auth_expired = "401 token_expired" in notice
            codex_failure = codex_usage_limit_failure(notice)
            assert (codex_failure is not None) is (
                c["exhausted"] and not is_auth_expired
            )


def test_claude_rate_limit_utc_reset_parity() -> None:
    events = [
        {
            "type": "result",
            "is_error": True,
            "result": "You've hit your session limit · resets 2am (UTC)",
        }
    ]
    o = derive_claude(events, NOW)
    assert o.rate_limit_failure == {
        "provider": "claude",
        "kind": "rate_limit",
        "resets_at": "2026-10-21T02:00:00.000Z",
    }
    hit = claude_quota(o, NOW)
    assert hit is not None
    assert hit.until == datetime(2026, 10, 21, 2, 0, tzinfo=UTC)
    assert hit.reset_status == "stated"

    sdk_only = [
        {"type": "assistant", "error": "rate_limit"},
        {"type": "result", "is_error": True, "result": "API Error: 429 private"},
    ]
    o2 = derive_claude(sdk_only, NOW)
    assert o2.rate_limit_error == "Rate limit reached"
    assert o2.rate_limit_failure == {"provider": "claude", "kind": "rate_limit"}
    assert claude_quota(o2, NOW) is not None


def test_usage_parsing_parity_with_worker_tools_fixtures() -> None:
    claude_real = (ENGINE_FIXTURES / "claude-result.json").read_text()
    assert parse_usage("claude", claude_real) == {
        "measurement": "measured",
        "input_tokens": 61637,
        "output_tokens": 18073,
        "cached_input_tokens": 1156589,
        "cost_usd": 0.5325657,
        "model": "claude-sonnet-5-5",
        "turns": 22,
    }

    agy_real = (ENGINE_FIXTURES / "agy-stream.jsonl").read_text()
    assert parse_usage("agy", agy_real) == {
        "measurement": "measured",
        "input_tokens": 900,
        "output_tokens": 60,
        "cached_input_tokens": 300,
        "cost_usd": None,
        "model": "gemini-3.1-pro",
        "turns": 1,
    }

    dsh_real = (ENGINE_FIXTURES / "dsh-headless.jsonl").read_text()
    assert parse_usage("dsh", dsh_real) == {
        "measurement": "measured",
        "input_tokens": 5390,
        "output_tokens": 2,
        "cached_input_tokens": 0,
        "cost_usd": None,
        "model": None,
        "turns": 1,
    }

    dsh_missing = (ENGINE_FIXTURES / "dsh-missing-credential.jsonl").read_text()
    assert parse_usage("dsh", dsh_missing)["measurement"] == "not_reported"

    assert parse_usage("muse", '{"result":"ok"}') == {
        "measurement": "not_reported",
        "reason": "no_usage_output",
    }
    assert parse_usage("copilot", "OK") == {
        "measurement": "not_reported",
        "reason": "no_usage_output",
    }
