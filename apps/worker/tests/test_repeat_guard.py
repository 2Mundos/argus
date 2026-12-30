"""Repeat guard hook (docs/drafts/2026-11-04.repeat-call-reminder.draft.md),
exercised through its real stdin/stdout contract."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TASK_ENV = {
    "ARGUS_TASK_ID": "t1",
    "ARGUS_ATTEMPT": "2",
    "ARGUS_RUN_KEY": "r1:t1:abc",
}

ENGINES = Path(__file__).resolve().parents[3] / "packages" / "worker-tools" / "engines"
LAYER = Path(__file__).resolve().parents[3] / "deploy" / "worker-agent" / "engines"
spec = importlib.util.spec_from_file_location(
    "repeat_guard", ENGINES / "repeat_guard.py"
)
assert spec and spec.loader
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "STATE_DIR", tmp_path / "state")
    return tmp_path / "state"


@pytest.fixture
def relay(tmp_path, monkeypatch):
    file = tmp_path / "relay" / "argus-milestones.jsonl"
    monkeypatch.setenv("ARGUS_MILESTONE_RELAY_FILE", str(file))
    for k, v in TASK_ENV.items():
        monkeypatch.setenv(k, v)
    return file


def run(monkeypatch, capsys, event: dict) -> tuple[dict | None, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert guard.main() == 0
    captured = capsys.readouterr()
    return (json.loads(captured.out) if captured.out else None), captured.err


def call(tool="Bash", tool_input=None, session="s1"):
    return {
        "hook_event_name": "PostToolUse",
        "session_id": session,
        "tool_name": tool,
        "tool_input": {"command": "ls"} if tool_input is None else tool_input,
    }


def test_thresholds_emit_only_at_3_5_8(monkeypatch, capsys):
    for n in range(1, 10):
        out, err = run(monkeypatch, capsys, call())
        if n not in (3, 5, 8):
            assert out is None and err == ""
            continue
        body = out["hookSpecificOutput"]
        assert set(body) == {"hookEventName", "additionalContext"}
        assert body["hookEventName"] == "PostToolUse"
        assert f"{n} times" in err and "Bash" in err
        if n == 3:
            assert "\n" not in body["additionalContext"]
            assert "ls" not in body["additionalContext"]
        else:
            assert "Bash" in body["additionalContext"]
            assert '{"command":"ls"}' in body["additionalContext"]


def test_arguments_are_truncated_at_500(monkeypatch, capsys):
    event = call(tool_input={"command": "x" * 2000})
    for _ in range(4):
        run(monkeypatch, capsys, event)
    out, _ = run(monkeypatch, capsys, event)
    assert out["hookSpecificOutput"]["additionalContext"].count("x") < 600


def test_key_order_does_not_matter(monkeypatch, capsys):
    run(monkeypatch, capsys, call("Edit", {"a": 1, "b": 2}))
    run(monkeypatch, capsys, call("Edit", {"b": 2, "a": 1}))
    out, _ = run(monkeypatch, capsys, call("Edit", {"b": 2, "a": 1}))
    assert out is not None


def test_different_call_resets_to_one(monkeypatch, capsys, state_dir):
    run(monkeypatch, capsys, call())
    run(monkeypatch, capsys, call())
    run(monkeypatch, capsys, call(tool_input={"command": "pwd"}))
    assert json.loads(next(state_dir.iterdir()).read_text())["count"] == 1
    run(monkeypatch, capsys, call())
    out, _ = run(monkeypatch, capsys, call())
    assert out is None  # only 2 identical since the reset


@pytest.mark.parametrize(
    "tool", ["heartbeat", "wait_for_events", "TodoWrite", "mcp__argus__heartbeat"]
)
def test_excluded_tools_never_emit_or_touch_state(monkeypatch, capsys, state_dir, tool):
    for _ in range(10):
        out, err = run(monkeypatch, capsys, call(tool))
        assert out is None and err == ""
    assert not state_dir.exists()


def test_excluded_tool_does_not_break_streak(monkeypatch, capsys):
    run(monkeypatch, capsys, call())
    run(monkeypatch, capsys, call("heartbeat"))
    run(monkeypatch, capsys, call())
    out, _ = run(monkeypatch, capsys, call())
    assert out is not None


def test_sessions_are_independent(monkeypatch, capsys):
    run(monkeypatch, capsys, call(session="a"))
    run(monkeypatch, capsys, call(session="b"))
    run(monkeypatch, capsys, call(session="a"))
    out, _ = run(monkeypatch, capsys, call(session="b"))
    assert out is None


def test_user_prompt_submit_clears_state(monkeypatch, capsys, state_dir):
    run(monkeypatch, capsys, call())
    run(monkeypatch, capsys, call())
    assert list(state_dir.iterdir())
    out, _ = run(
        monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "s1"}
    )
    assert out is None and not list(state_dir.iterdir())
    out, _ = run(monkeypatch, capsys, call())
    assert out is None  # count restarted at 1
    # clearing with no state is fine
    run(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "x"})


def test_unsafe_session_id_stays_inside_state_dir(monkeypatch, capsys, state_dir):
    run(monkeypatch, capsys, call(session="../../etc/passwd"))
    [path] = list(state_dir.iterdir())
    assert path.parent == state_dir and "/" not in path.name


@pytest.mark.parametrize("content", [None, "", "not json", "[1]", '{"count": "x"}'])
def test_missing_or_corrupt_state_counts_as_zero(
    monkeypatch, capsys, state_dir, content
):
    if content is not None:
        state_dir.mkdir()
        guard._state_path("s1").write_text(content)
    out, _ = run(monkeypatch, capsys, call())
    assert out is None
    assert json.loads(guard._state_path("s1").read_text())["count"] == 1


def test_unreadable_input_fails_open(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert guard.main() == 0
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_state_write_error_fails_open(monkeypatch, capsys, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(guard, "STATE_DIR", blocker / "sub")
    out, err = run(monkeypatch, capsys, call())
    assert out is None and err == ""


def test_hooks_are_registered():
    settings = json.loads((ENGINES / "claude-managed-settings.json").read_text())
    command = "python3 /usr/local/lib/argus/repeat_guard.py"
    entry = {"type": "command", "command": command, "timeout": 10}  # finite hook bound
    hooks = settings["hooks"]
    pre = hooks["PreToolUse"]
    assert pre[0]["matcher"] == "Bash"
    assert pre[0]["hooks"][0]["command"].endswith("command_guard.py")
    post = hooks["PostToolUse"]
    assert post[0]["matcher"] == "*"
    assert post[0]["hooks"] == [entry]
    assert hooks["UserPromptSubmit"][0]["hooks"] == [entry]


def test_image_installs_the_hook():
    assert "repeat_guard.py" in (LAYER / "Dockerfile.tools-layer").read_text()
    assert "repeat_guard.py" in (LAYER / "apply-tools-layer.sh").read_text()


def lines(file):
    return (
        [json.loads(x) for x in file.read_text().splitlines()] if file.exists() else []
    )


def test_looping_line_only_at_eight(monkeypatch, capsys, relay):
    seen = {}
    for n in range(1, 11):
        out, err = run(monkeypatch, capsys, call())
        seen[n] = len(lines(relay))
        if n in (3, 5, 8):  # reminder and stderr line are unchanged at 3, 5 and 8
            assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
            assert f"{n} times" in err
    assert [seen[n] for n in (7, 8, 9)] == [0, 1, 1]
    assert all(v == 0 for n, v in seen.items() if n < 8)
    (record,) = lines(relay)
    assert record["kind"] == "looping"
    assert record["data"] == {"tool": "Bash", "count": 8}
    assert (record["task_id"], record["attempt"], record["run_key"]) == (
        "t1",
        2,
        "r1:t1:abc",
    )
    assert set(record) == {
        "v",
        "task_id",
        "attempt",
        "run_key",
        "kind",
        "data",
        "message",
        "at",
    }
    assert record["message"] == "Looping on Bash: 8 identical calls in a row"


@pytest.mark.parametrize("missing", ["ARGUS_TASK_ID", "ARGUS_ATTEMPT", "ARGUS_RUN_KEY"])
def test_looping_line_needs_the_run_identity(monkeypatch, capsys, relay, missing):
    monkeypatch.delenv(missing)
    for _ in range(8):
        out, _err = run(monkeypatch, capsys, call())
    assert out is not None and not relay.exists()


def test_looping_line_falls_back_to_policy_dir(monkeypatch, capsys, relay, tmp_path):
    monkeypatch.delenv("ARGUS_MILESTONE_RELAY_FILE")
    monkeypatch.setenv("ARGUS_MODEL_POLICY_FILE", str(tmp_path / "grp" / "policy.json"))
    for _ in range(8):
        run(monkeypatch, capsys, call())
    assert len(lines(tmp_path / "grp" / "argus-milestones.jsonl")) == 1


def test_looping_relay_error_fails_open(monkeypatch, capsys, relay, tmp_path):
    (tmp_path / "blocked").write_text("")
    monkeypatch.setenv("ARGUS_MILESTONE_RELAY_FILE", str(tmp_path / "blocked" / "f"))
    for _ in range(8):
        out, err = run(monkeypatch, capsys, call())
    assert out is not None and "8 times" in err


def test_relay_file_is_bounded(monkeypatch, capsys, relay):
    monkeypatch.setattr(guard, "RELAY_MAX_BYTES", 600)
    for _ in range(8 * 10):  # ten streaks of eight identical calls
        run(monkeypatch, capsys, call())
    assert 1 <= len(lines(relay)) < 10
    assert relay.stat().st_size <= 600


def test_oversized_hook_input_is_ignored(monkeypatch, capsys, state_dir):
    monkeypatch.setattr(guard, "MAX_INPUT_CHARS", 50)
    out, err = run(monkeypatch, capsys, call(tool_input={"command": "x" * 200}))
    assert out is None and err == "" and not state_dir.exists()


# deterministic protocol evidence: the real hook process, the relay file and the
# delegate-side milestone validator. This is not live model proof: no model ran.

NODE = shutil.which("node")
MILESTONES = ENGINES / "milestones.mjs"


def hook_process(event: dict, env: dict, state: Path) -> subprocess.CompletedProcess:
    code = (
        "import importlib.util, sys;"
        f"s = importlib.util.spec_from_file_location('g', {str(ENGINES / 'repeat_guard.py')!r});"
        "g = importlib.util.module_from_spec(s); s.loader.exec_module(g);"
        f"g.STATE_DIR = __import__('pathlib').Path({str(state)!r});"
        "sys.exit(g.main())"
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", code],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_deterministic_protocol_evidence_hook_process_writes_one_line(tmp_path):
    relay = tmp_path / "grp" / "argus-milestones.jsonl"
    env = {
        "PATH": os.environ["PATH"],
        **TASK_ENV,
        "ARGUS_MILESTONE_RELAY_FILE": str(relay),
    }
    outputs = [
        hook_process(call(), env, tmp_path / "state") for _ in range(10)
    ]  # one streak, past the threshold
    assert all(p.returncode == 0 for p in outputs)
    assert [bool(p.stdout) for p in outputs] == [n in (3, 5, 8) for n in range(1, 11)]
    (record,) = lines(relay)
    assert (record["task_id"], record["attempt"], record["run_key"]) == (
        TASK_ENV["ARGUS_TASK_ID"],
        int(TASK_ENV["ARGUS_ATTEMPT"]),
        TASK_ENV["ARGUS_RUN_KEY"],
    )
    # the secret-free env carried no token and the record names none
    assert "token" not in relay.read_text().lower()


@pytest.mark.skipif(NODE is None, reason="node is needed to load milestones.mjs")
def test_deterministic_protocol_evidence_record_matches_delegate_validator(
    monkeypatch, capsys, relay
):
    for _ in range(8):
        run(monkeypatch, capsys, call())
    (record,) = lines(relay)
    script = (
        f"import {{ milestone, describe }} from {MILESTONES.as_uri()!r};"
        "const r = JSON.parse(process.argv[1]);"
        "const m = milestone(r.kind, r.data);"
        "process.stdout.write(JSON.stringify({ m, text: m && describe(m) }));"
    )
    done = subprocess.run(
        [NODE, "--input-type=module", "-e", script, json.dumps(record)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    checked = json.loads(done.stdout)
    assert checked["m"] == {"kind": "looping", "data": record["data"]}
    assert checked["text"] == record["message"]


@pytest.mark.parametrize(
    "env_over",
    [
        {"ARGUS_ATTEMPT": "0"},
        {"ARGUS_ATTEMPT": "-1"},
        {"ARGUS_ATTEMPT": "1.5"},
        {"ARGUS_ATTEMPT": ""},
        {"ARGUS_TASK_ID": ""},
        {"ARGUS_RUN_KEY": ""},
    ],
)
def test_deterministic_protocol_evidence_bad_identity_writes_nothing(
    monkeypatch, capsys, relay, env_over
):
    for k, v in env_over.items():
        monkeypatch.setenv(k, v)
    for _ in range(8):
        out, _err = run(monkeypatch, capsys, call())
    assert out is not None and not relay.exists()


def test_deterministic_protocol_evidence_bad_tool_name_writes_nothing(
    monkeypatch, capsys, relay
):
    for _ in range(8):
        run(monkeypatch, capsys, call("Bad Tool;rm"))
    assert not relay.exists()
