"""CursorEngine, AgyEngine, and MuseEngine adapter tests."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from argus_core.accounts import AccountKind, AccountLease, ProxyDelivery
from argus_worker.sessions.agy import AgyEngine
from argus_worker.sessions.base import SessionContext
from argus_worker.sessions.cursor import CursorEngine
from argus_worker.sessions.engine import EngineError, Run
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.failures import MUSE_AUTH_REJECTED
from argus_worker.sessions.muse import PROMPT_FILE, MuseEngine
from argus_worker.sessions.wiring import ProxySettings

ROOT = Path(__file__).resolve().parents[4]
AGY_STREAM = (
    ROOT / "packages" / "worker-tools" / "engines" / "fixtures" / "agy-stream.jsonl"
)
CURSOR_STREAM = (
    ROOT
    / "packages"
    / "worker-tools"
    / "fixtures"
    / "transcripts"
    / "cursor"
    / "success-stream"
    / "events.jsonl"
)
NOW = datetime(2026, 10, 20, 22, 6, 0, tzinfo=UTC)


def _dummy_ctx(
    provider: str, kind: AccountKind = AccountKind.API_KEY
) -> SessionContext:
    class _NoopExec:
        def allow(self, values):
            pass

        async def write_file(self, path, content, mode="600"):
            pass

        async def run(self, argv, *, env=None, stdin=None, cwd=None):
            return ExecResult(0, "", "")

    return SessionContext(
        exec=_NoopExec(),
        leases={
            "engine": AccountLease(
                lease_id="l1",
                account_id="acct-1",
                name="main",
                provider=provider,
                kind=kind,
                role="engine",
                credential={},
                proxy=ProxyDelivery(token="pt-1", base_url=None),
            )
        },
        workdir="/ws/inst-1",
        proxy=ProxySettings(
            connect_url="http://agent-1:pw@172.17.0.1:10256",
            ca_file="/etc/argus/proxy-ca.pem",
        ),
        now=lambda: NOW,
    )


def test_cursor_engine_command_and_parse() -> None:
    eng = CursorEngine()
    cmd = eng.command(Run("fix bug", "composer-2.5", "/ws/inst-1"))
    assert cmd.argv == (
        "agent",
        "-p",
        "--output-format",
        "stream-json",
        "--workspace",
        "/ws/inst-1",
        "--trust",
        "--disable-auto-update",
        "--background-shell-timeout",
        "30",
        "--force",
        "--model",
        "composer-2.5",
    )
    assert cmd.stdin == "fix bug"  # an argument over 128 KiB cannot be executed

    ok = eng.parse(ExecResult(0, CURSOR_STREAM.read_text(), ""), NOW)
    assert ok.kind == "complete"
    assert "OK." in ok.text
    assert ok.usage is not None and ok.usage["input_tokens"] == 14799

    expired = eng.parse(ExecResult(1, "", "Error: 401 proxy_credential_expired"), NOW)
    assert expired.kind == "auth"

    unavail = eng.parse(
        ExecResult(1, "", "proxy_credential_unavailable: Not resolvable yet"),
        NOW,
    )
    assert unavail.kind == "fail"
    assert unavail.reason == "account_unavailable"


def test_agy_engine_api_key_and_oauth_modes_and_parse() -> None:
    eng = AgyEngine()
    ctx_key = _dummy_ctx("google", AccountKind.API_KEY)
    eng.wiring(ctx_key.leases["engine"], ctx_key)
    cmd_key = eng.command(Run("hi", "gemini-3.1-pro", "/ws", effort="high"))
    assert cmd_key.argv == (
        "agy",
        "--settings",
        '{"modelProvider":"gemini"}',
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--model",
        "gemini-3.1-pro",
        "--effort",
        "high",
    )
    assert cmd_key.stdin == "hi"  # with `-p`, agy ignores stdin

    ctx_oauth = _dummy_ctx("google", AccountKind.SUBSCRIPTION)
    eng.wiring(ctx_oauth.leases["engine"], ctx_oauth)
    cmd_oauth = eng.command(Run("hi", "gemini-3.1-pro", "/ws"))
    assert "--settings" not in cmd_oauth.argv

    ok = eng.parse(ExecResult(0, AGY_STREAM.read_text(), ""), NOW)
    assert ok.kind == "complete"
    assert ok.text == "Checking the repository.\nAll tests pass.\n"
    assert ok.session_id == "d15d7789-7a20-4062-a652-c79b17fea52f"
    assert ok.usage is not None and ok.usage["model"] == "gemini-3.1-pro"
    assert eng.resumable is True

    resumed = eng.command(
        Run("follow up", "gemini-3.1-pro", "/ws", session_id=ok.session_id)
    )
    assert "--conversation" in resumed.argv
    conv_idx = resumed.argv.index("--conversation")
    assert resumed.argv[conv_idx + 1] == "d15d7789-7a20-4062-a652-c79b17fea52f"
    assert "--resume" not in resumed.argv

    # Fall back to init.conversation_id when the run fails before a result event.
    init_only = eng.parse(
        ExecResult(
            1,
            json.dumps(
                {
                    "event": "init",
                    "conversation_id": "conv-init-1",
                    "init": {"model": "gemini-3.1-pro"},
                }
            ),
            "boom",
        ),
        NOW,
    )
    assert init_only.kind == "fail"
    assert init_only.session_id == "conv-init-1"

    for err_out in (
        'AGY_ERROR: {"status":"UNAUTHENTICATED","error_code":401}',
        "error: Eligibility check failed: UNAUTHENTICATED (code 401)",
        "401 proxy_credential_expired",
        json.dumps(
            {
                "event": "result",
                "result": {
                    "status": "ERROR",
                    "error": "Error 403 PERMISSION_DENIED: API key not valid",
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            }
        ),
    ):
        auth = eng.parse(ExecResult(1, err_out, ""), NOW)
        assert auth.kind == "auth"

    silent_401 = eng.parse(
        ExecResult(
            0,
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "⚠ UNAUTHENTICATED: Expected OAuth 2 access token, login cookie or other valid authentication credential.",
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    },
                }
            ),
            "",
        ),
        NOW,
    )
    assert silent_401.kind == "auth"

    quota = eng.parse(
        ExecResult(
            1,
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "error": "429 RESOURCE_EXHAUSTED: You have exhausted your capacity on this model.",
                    },
                }
            ),
            "",
        ),
        NOW,
    )
    assert quota.kind == "quota"
    assert quota.quota is not None and quota.quota.code == "quota_exhausted"

    # Non-error assistant summary mentioning 402 is never treated as quota.
    not_quota = eng.parse(
        ExecResult(
            1,
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "ERROR",
                        "error": "The agent mentioned HTTP 402 RESOURCE_EXHAUSTED in its summary.",
                    },
                }
            ),
            "",
        ),
        NOW,
    )
    assert not_quota.kind == "fail"

    # agy's spent plan is a normal SUCCESS turn: the notice as the response, wrapped in
    # the runner's undelivered quote, or an empty response after the streamed notice.
    notice = (
        "Individual quota reached. Please upgrade your subscription to increase your "
        "limits. Resets in 74h28m41s."
    )

    def success(response: str) -> dict:
        return {
            "event": "result",
            "result": {"status": "SUCCESS", "response": response},
        }

    def streamed(text: str) -> dict:
        return {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "DONE",
                "text_delta": text,
            },
        }

    def stdout(*events: dict) -> str:
        return "\n".join(json.dumps(e) for e in events)

    for out in (
        stdout(success(notice)),
        stdout(success(f"<undelivered_text>{notice}</undelivered_text>")),
        stdout(streamed(notice), success("")),
        stdout(streamed(notice), {"event": "result", "result": {"status": "SUCCESS"}}),
        stdout({"event": "result", "result": {"status": "ERROR", "error": notice}}),
    ):
        spent = eng.parse(ExecResult(0, out, ""), NOW)
        assert spent.kind == "quota", out
        assert spent.quota is not None and spent.quota.code == "quota_exhausted"
        assert spent.quota.until == NOW + timedelta(hours=74, minutes=28, seconds=41)
        assert spent.quota.reset_status == "stated"

    # Prose about the notice, a real answer after it, and a 401 are not quota.
    for out, kind in (
        (
            stdout(
                success("The docs say Individual quota reached when the plan is spent.")
            ),
            "complete",
        ),
        (stdout(streamed(notice), success("Done: all tests pass.")), "complete"),
        (
            stdout(streamed("I saw Individual quota reached in the log."), success("")),
            "complete",
        ),
        (stdout(success("⚠ UNAUTHENTICATED: Expected OAuth 2 access token.")), "auth"),
    ):
        assert eng.parse(ExecResult(0, out, ""), NOW).kind == kind, out


def test_muse_engine_requires_model_uses_prompt_file_and_detects_auth() -> None:
    eng = MuseEngine()
    with pytest.raises(EngineError, match="explicit model"):
        eng.command(Run("hi", None, "/ws"))

    cmd = eng.command(Run("write tests", "muse-spark-1.3", "/ws", effort="medium"))
    assert cmd.argv[0:2] == ("sh", "-c")
    script = cmd.argv[2]
    assert f"cat > {PROMPT_FILE}" in script
    assert f"--prompt-file {PROMPT_FILE}" in script
    assert "--model muse-spark-1.3" in script
    assert "--reasoning-effort medium" in script
    assert "--disable-request-user-input" in script
    assert cmd.stdin == "write tests"

    # The last records of a real `muse exec --json` run (Muse Code 1.4.25, offline
    # against a loopback Meta API); earlier text is not the answer.
    records = [
        {"payload_type": "run.output.delta", "payload": {"text": "muse "}},
        {
            "payload_type": "run.terminal.completed",
            "payload": {"terminal": "completed", "reason": None, "text": "muse done"},
        },
        {"payload_type": "run.usage", "payload": {"calls": 1}},
    ]
    stream = "\n".join(json.dumps(r) for r in records)
    ok = eng.parse(ExecResult(0, stream, ""), NOW)
    assert ok.kind == "complete"
    assert ok.text == "muse done"
    assert ok.usage == {"measurement": "not_reported", "reason": "no_usage_output"}

    auth = eng.parse(ExecResult(1, "", MUSE_AUTH_REJECTED), NOW)
    assert auth.kind == "auth"

    fail = eng.parse(ExecResult(2, "", "boom"), NOW)
    assert fail.kind == "fail"
