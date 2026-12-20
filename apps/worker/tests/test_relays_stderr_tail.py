"""Port of `integrations/nanoclaw/argus-stderr-tail.test.ts`."""

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from argus_worker.relays.stderr_tail import (
    STDERR_TAIL_INLINE_BYTES,
    STDERR_TAIL_MAX_BYTES,
    STDERR_TAIL_POINTER,
    ApiErrorFact,
    BoundedTail,
    SessionEvidence,
    bound_head,
    bound_tail,
    classify_generic_failure_tail,
    classify_log_tail,
    describe_api_error,
    describe_log_tail,
    inline_excerpt,
    is_oom_kill,
    last_claude_api_error,
    read_session_evidence,
    redact_session_tail,
    session_tail,
    stderr_tail_media_type,
    utf8_bytes,
)


def is_clean_suffix(cut: str, of: str) -> bool:
    return "\ufffd" not in cut and of.endswith(cut)


class TestBoundTail:
    def test_keeps_text_under_cap_whole(self) -> None:
        assert bound_tail("héllo", 64) == BoundedTail("héllo", 6, False)

    def test_keeps_text_exactly_at_cap_whole(self) -> None:
        text = ("a" * 14) + "€"  # 14 + 3 = 17 bytes
        assert bound_tail(text, 17) == BoundedTail(text, 17, False)

    def test_drops_multibyte_char_cut_at_front_without_exceeding_cap(self) -> None:
        text = ("x" * 10) + "€€€"  # 10 + 9 bytes
        cut = bound_tail(text, 8)
        assert cut == BoundedTail("€€", 6, True)

    def test_never_splits_four_byte_emoji(self) -> None:
        text = "start " + ("😀" * 10)
        for cap in range(1, 31):
            cut = bound_tail(text, cap)
            assert cut.bytes <= cap
            assert cut.bytes == utf8_bytes(cut.text)
            assert cut.bytes % 4 == 0
            assert is_clean_suffix(cut.text, text)

    def test_head_cut_also_stops_at_code_point(self) -> None:
        assert bound_head("ab😀cd", 4) == "ab"
        assert bound_head("ab😀cd", 6) == "ab😀"


class TestRedactionBeforeCap:
    def test_token_straddling_cap_boundary_is_redacted_not_leaked(self) -> None:
        secret = "sk" + "-SYNTHETICSECRET0123456789abcdef"
        text = f"{'l' * 100} {secret} done"
        cap = utf8_bytes(" done") + len(secret) - 5
        cap_then_redact = redact_session_tail(bound_tail(text, cap).text)
        assert "SECRET" in cap_then_redact
        tail = bound_tail(redact_session_tail(text), cap).text
        assert "SECRET" not in tail
        assert "0123456789" not in tail

    async def test_read_session_evidence_redacts_before_16k_cap(self) -> None:
        secret = "ghp" + "_SYNTHETICSECRETxxxxxxxxxxxxxxxx"
        filler = "f" * (STDERR_TAIL_MAX_BYTES - 20)

        async def run(args: list[str]) -> tuple[str, str]:
            if args[0] == "logs":
                return f"{secret}{filler}", ""
            return "1|false|false|/ctr-1", ""

        ev = await read_session_evidence(run, "ctr-1")
        assert not re.search(r"SYNTHETIC|SECRETx", ev.log_tail)
        assert utf8_bytes(ev.log_tail) <= STDERR_TAIL_MAX_BYTES

    def test_redacts_userinfo_proxy_bearer_and_assigned_secrets(self) -> None:
        raw = (
            "https://user:secretpass@proxy.test:8080 "
            "HTTPS_PROXY=http://u:p@127.0.0.1:9000 "
            "Authorization: Bearer tok_1234567890 "
            "password=mysecret"
        )
        scrubbed = redact_session_tail(raw)
        assert "secretpass" not in scrubbed
        assert "127.0.0.1" not in scrubbed
        assert "tok_1234567890" not in scrubbed
        assert "mysecret" not in scrubbed


class TestReadSessionEvidence:
    @staticmethod
    def _fake_docker(logs: tuple[str, str] | Exception):
        calls: list[list[str]] = []

        async def run(args: list[str]) -> tuple[str, str]:
            calls.append(args)
            if args[0] == "inspect":
                return "137|false|true|/ctr-1\n", ""
            if isinstance(logs, Exception):
                raise logs
            return logs

        return run, calls

    async def test_captures_stdout_and_stderr(self) -> None:
        run, calls = self._fake_docker(
            ("synthetic stdout line\n", "synthetic stderr: fatal\n")
        )
        ev = await read_session_evidence(run, "ctr-1")
        assert ev.exit_code == 137
        assert ev.oom_killed is True
        assert ev.container == "ctr-1"
        assert ev.log_tail == "synthetic stdout line\nsynthetic stderr: fatal"
        assert not ev.truncated
        assert ev.complete
        assert calls[1] == ["logs", "--tail", "200", "ctr-1"]
        assert is_oom_kill(ev, "ctr-1")
        assert not is_oom_kill(ev, "other")

    async def test_incomplete_when_docker_returns_tail_line_limit(self) -> None:
        run, _ = self._fake_docker(("a\nb\n", "c\n"))
        ev = await read_session_evidence(run, "x", 3)
        assert not ev.truncated
        assert not ev.complete

    async def test_truncated_and_incomplete_past_16k(self) -> None:
        big = "€" * STDERR_TAIL_MAX_BYTES
        run, _ = self._fake_docker(("", big))
        ev = await read_session_evidence(run, "x")
        assert ev.truncated
        assert not ev.complete
        assert utf8_bytes(ev.log_tail) <= STDERR_TAIL_MAX_BYTES
        assert is_clean_suffix(ev.log_tail, big)

    async def test_unreadable_log_is_empty_and_incomplete(self) -> None:
        run, _ = self._fake_docker(RuntimeError("no such container"))
        ev = await read_session_evidence(run, "x")
        assert ev == SessionEvidence(
            exit_code=137,
            log_tail="",
            truncated=False,
            complete=False,
            oom_killed=True,
            container="ctr-1",
        )


class TestInlineExcerptAndMediaType:
    def test_stays_within_2048_bytes_with_multibyte_tail(self) -> None:
        tail = "日本語のログ" * 400
        out = inline_excerpt(
            "session container c exited; last output: ", tail, " (ptr)"
        )
        assert utf8_bytes(out) <= STDERR_TAIL_INLINE_BYTES
        assert utf8_bytes(out) > 2040
        assert out.startswith("session container c exited")
        assert out.endswith(" (ptr)")
        assert "\ufffd" not in out

    def test_session_tail_and_media_type(self) -> None:
        ev = SessionEvidence(
            exit_code=1,
            log_tail="auth ghp_SYNTHETICSECRET0123456789\nhello",
            truncated=False,
            complete=True,
        )
        tail = session_tail(ev)
        assert "SYNTHETICSECRET" not in tail.text
        assert "hello" in tail.text
        mt = stderr_tail_media_type(tail)
        assert mt == (
            f"text/plain; charset=utf-8; truncated=false; complete=true; "
            f"bytes={tail.bytes}; redaction_version=1"
        )
        assert STDERR_TAIL_POINTER == " (full tail: artifact stderr-tail)"


class TestClaudeApiError:
    async def test_reads_newest_api_error_from_transcripts(
        self, tmp_path: Path
    ) -> None:
        proj = tmp_path / "proj-a"
        proj.mkdir()
        older = {
            "type": "system",
            "subtype": "api_error",
            "timestamp": "2026-10-30T12:00:01Z",
            "error": {
                "status": 500,
                "message": json.dumps({"error": {"type": "api_error"}}),
            },
        }
        newer = {
            "type": "system",
            "subtype": "api_error",
            "timestamp": "2026-10-30T12:00:05Z",
            "error": {
                "status": 401,
                "message": "401 "
                + json.dumps(
                    {
                        "error": {
                            "type": "authentication_error",
                            "message": "SECRET token leaked",
                        }
                    }
                ),
            },
        }
        (proj / "session.jsonl").write_text(
            json.dumps(older) + "\n" + json.dumps(newer) + "\n"
        )
        since = 1_793_361_600_000.0  # 2026-10-30T12:00:00Z
        os.utime(proj / "session.jsonl", (since / 1000 + 10, since / 1000 + 10))
        fact = await last_claude_api_error(tmp_path, since)
        assert fact == ApiErrorFact(401, "authentication_error")
        assert describe_api_error(fact) == "Claude API error 401 (authentication_error)"


def test_classify_log_tail_and_generic_failure_tail() -> None:
    now = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)
    base = {"kind": "failed", "reason": "the agent run failed"}

    assert describe_log_tail("  \n line 1 \n line 2 \n line 3 \n line 4 \n") == (
        "line 2 | line 3 | line 4"
    )
    assert describe_log_tail("   \n\t ") is None

    # Anthropic session limit with UTC clock time.
    anth = classify_log_tail(
        "noise\nYou've hit your session limit · resets 2am (UTC)\n",
        "anthropic",
        now,
    )
    assert anth == {
        "kind": "exhausted",
        "code": "quota_exhausted",
        "reason": "Rate limit reached (resets 2026-10-21T02:00:00.000Z)",
        "source": "log",
        "resetStatus": "stated",
        "until": "2026-10-21T02:00:00.000Z",
    }
    # Provider mismatch does not match.
    assert (
        classify_log_tail(
            "You've hit your session limit · resets 2am (UTC)", "openai", now
        )
        is None
    )

    # OpenAI Codex structured auth rejection and error-prefixed quota line.
    codex_auth = classify_log_tail(
        "[2026-10-20] Error: Could not parse your authentication token",
        "openai",
        now,
    )
    assert codex_auth is not None and codex_auth["kind"] == "auth_rejected"
    assert codex_auth["source"] == "log"
    # Plain assistant text without error prefix or envelope never matches.
    assert (
        classify_log_tail("I saw Could not parse your authentication token", "openai")
        is None
    )

    # Google Agy quota line (including undelivered wrapper).
    agy_q = classify_log_tail(
        "<undelivered_text>Individual quota reached. Resets in 2h30m.",
        "google",
        now,
    )
    assert agy_q is not None and agy_q["kind"] == "exhausted"
    assert agy_q["code"] == "quota_exhausted"
    assert agy_q["until"] == "2026-10-21T00:36:00.000Z"
    assert agy_q["source"] == "log"

    # Generic failure refinement prefers quota, then API error, then log tail.
    assert classify_generic_failure_tail(base, "", "anthropic", now=now) == base
    with_api = classify_generic_failure_tail(
        base, "last line", "anthropic", ApiErrorFact(401, "authentication_error"), now
    )
    assert with_api == {
        "kind": "failed",
        "reason": "the agent run failed (api: Claude API error 401 (authentication_error))",
    }
    with_log = classify_generic_failure_tail(base, "boom\nexit=1", "cursor", now=now)
    assert with_log == {
        "kind": "failed",
        "reason": "the agent run failed (log: boom | exit=1)",
    }
    assert (
        classify_generic_failure_tail(
            base,
            "<undelivered_text>Individual quota reached. Resets in 2h30m.",
            "google",
            ApiErrorFact(500, "api_error"),
            now,
        )
        == agy_q
    )
