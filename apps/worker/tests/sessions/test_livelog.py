"""Live log lines of native engine turns (task live log spec 3.8)."""

import json
from pathlib import Path
from typing import Any

from argus_worker.sessions.livelog import (
    BUFFER_MAX_LINES,
    LiveLines,
    env_secrets,
)

AGY_STREAM = (
    Path(__file__).resolve().parents[4]
    / "packages"
    / "worker-tools"
    / "engines"
    / "fixtures"
    / "agy-stream.jsonl"
)

PROMPT = "SECRET PROMPT: implement the feature"
REASONING = "private chain of thought"
RAW = "line of raw tool output " * 50
GH = "ghp_" + "a" * 36


def jl(*events: dict[str, Any]) -> list[str]:
    return [json.dumps(e) for e in events]


def run(engine: str, lines: list[str], env: dict[str, str] | None = None) -> list[str]:
    live = LiveLines()
    live.begin(engine, env or {})
    for line in lines:
        live.feed(line)
    live.end()
    return live.take()


def test_claude_stream_json_becomes_short_redacted_lines() -> None:
    out = run(
        "claude",
        [
            "not json at all",
            *jl(
                {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"},
                {
                    "type": "user",
                    "message": {"content": [{"type": "text", "text": PROMPT}]},
                },
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "thinking", "thinking": REASONING},
                            {"type": "text", "text": f"Reading the code\nwith {GH}"},
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "input": {"command": "git status", "timeout": 5},
                            },
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "tool_result", "content": RAW},
                            {
                                "type": "tool_result",
                                "is_error": True,
                                "content": [{"type": "text", "text": "boom"}],
                            },
                        ]
                    },
                },
                {"type": "result", "is_error": False, "result": PROMPT},
            ),
        ],
        {"OPENAI_API_KEY": "sk-host-only-value-1234"},
    )
    assert out[:5] == [
        "claude started (claude-sonnet-5-5)",
        "Reading the code",
        "with [redacted]",
        "▸ Bash git status",
        out[4],
    ]
    assert out[4].startswith("  ↳ line of raw tool output") and len(out[4]) <= 210
    assert out[5:] == ["  ✗ error: boom", "claude finished"]
    text = "\n".join(out)
    assert PROMPT not in text and REASONING not in text and RAW not in text


def test_claude_error_result_and_turn_env_secrets_are_masked() -> None:
    secret = "canary-" + "x" * 12
    out = run(
        "claude",
        jl(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": f"key {secret}"}]},
            },
            {"type": "result", "is_error": True, "result": "rate limited"},
        ),
        {"ANTHROPIC_AUTH_TOKEN": secret},
    )
    assert out == ["key [redacted]", "claude finished with an error: rate limited"]
    assert env_secrets({"PATH": "/usr/bin", "X_TOKEN": "short"}) == ()


def test_codex_json_events_become_short_lines_without_reasoning_or_diffs() -> None:
    cmd = {"id": "i1", "type": "command_execution", "command": "make test"}
    out = run(
        "codex",
        jl(
            {"type": "thread.started", "thread_id": "t"},
            {
                "type": "item.completed",
                "item": {"id": "r", "type": "reasoning", "text": REASONING},
            },
            {"type": "item.started", "item": {**cmd, "status": "in_progress"}},
            {
                "type": "item.completed",
                "item": {
                    **cmd,
                    "status": "completed",
                    "exit_code": 0,
                    "aggregated_output": RAW,
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "i2",
                    "type": "command_execution",
                    "command": "false",
                    "status": "failed",
                    "exit_code": 1,
                    "aggregated_output": "nope",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "p",
                    "type": "file_change",
                    "status": "completed",
                    "changes": [
                        {"path": "a.py", "kind": "update", "diff": "+secret diff"}
                    ],
                },
            },
            {
                "type": "item.completed",
                "item": {"id": "m", "type": "agent_message", "text": "Done."},
            },
            {"type": "error", "message": "Reconnecting... 1/5"},
            {"type": "turn.completed", "usage": {}},
        ),
    )
    assert out[0:2] == ["codex started", "▸ shell make test"]  # shown once
    assert out[2].startswith("  ↳ line of raw tool output") and len(out[2]) <= 210
    assert out[3:] == [
        "▸ shell false",
        "  ✗ error: exit 1 nope",
        "▸ patch a.py",
        "Done.",
        "codex error (retrying): Reconnecting... 1/5",
        "codex finished",
    ]
    text = "\n".join(out)
    assert REASONING not in text and "secret diff" not in text and RAW not in text
    assert run("codex", jl({"type": "turn.failed", "error": {"message": "quota"}})) == [
        "codex finished with an error: quota"
    ]


def test_agy_stream_json_becomes_short_redacted_lines() -> None:
    fixture_lines = AGY_STREAM.read_text().splitlines()
    assert run("agy", fixture_lines) == [
        "agy started (gemini-3.1-pro)",
        "Checking the repository.",
        "All tests pass.",
        "agy finished",
    ]

    secret = "canary-" + "z" * 12
    out = run(
        "agy",
        jl(
            {"event": "init", "init": {"model": "gemini-3.1-pro"}},
            {
                "event": "step_update",
                "step_update": {"step_type": "user_input", "text_delta": PROMPT},
            },
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "state": "RUNNING",
                    "text_delta": "Part one ",
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "state": "DONE",
                    "text_delta": f"key {secret}\nTail",
                },
            },
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool_call",
                    "state": "DONE",
                    "tool_name": "run_command",
                },
            },
            {
                "event": "step_update",
                "step_update": {"step_type": "error_message", "state": "DONE"},
            },
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "Final-only line",
                },
            },
        ),
        {"GEMINI_API_KEY": secret},
    )
    assert out == [
        "agy started (gemini-3.1-pro)",
        "Part one key [redacted]",
        "agy step: run_command",
        "Tail",
        "Final-only line",
        "agy finished",
    ]
    assert PROMPT not in "\n".join(out)
    assert run(
        "agy",
        jl(
            {
                "event": "result",
                "result": {"status": "ERROR", "error": f"bad key {secret}"},
            }
        ),
        {"GEMINI_API_KEY": secret},
    ) == ["agy finished with an error: bad key [redacted]"]
    assert run("agy", jl({"type": "turn.completed"})) == []


def test_other_engines_give_no_lines_and_the_buffer_is_bounded() -> None:
    assert run("muse", jl({"type": "turn.completed"})) == []
    live = LiveLines()
    live.begin("codex", {})
    for _ in range(BUFFER_MAX_LINES + 3):
        live.feed(json.dumps({"type": "turn.completed"}))
    assert live.running and live.turns == 1 and live.pending == BUFFER_MAX_LINES
    lines = live.take()
    assert lines[0] == "… 3 lines dropped" and len(lines) == BUFFER_MAX_LINES + 1
    live.feed("{not json")  # never raises into the turn
    assert live.take() == []
