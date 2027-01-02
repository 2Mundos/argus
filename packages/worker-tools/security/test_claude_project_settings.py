"""`claude_project_settings.py`: repository settings cannot switch the command guard off.

The security evidence is the last test, which runs the real CLI of a built agent image:

    deploy/worker-agent/build.sh argus-worker-agent:local
    ARGUS_CLAUDE_GUARD_IMAGE=argus-worker-agent:local uv run pytest \
        packages/worker-tools/security/test_claude_project_settings.py

Without that image it is skipped; the other tests only keep the probe itself honest.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest
from argus_worker.sessions.claude import (
    ROUTE_ENV,
    SHELL_ENV,
    ClaudeEngine,
    route_settings,
)
from argus_worker.sessions.engine import Run

_spec = importlib.util.spec_from_file_location(
    "claude_project_settings", Path(__file__).with_name("claude_project_settings.py")
)
assert _spec and _spec.loader
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)

IMAGE = os.environ.get("ARGUS_CLAUDE_GUARD_IMAGE", "")


def test_probe_runs_the_native_adapters_command_line() -> None:
    run = Run(prompt="p", model=None, workdir="/w")
    env = {"ANTHROPIC_BASE_URL": "http://proxy", "NO_PROXY": "localhost"}
    pinned = route_settings(env, SHELL_ENV)
    assert probe.command_line(env) == (*probe.ARGV, "--settings", pinned)
    assert probe.ROUTE_ENV == ROUTE_ENV
    assert probe.SHELL_ENV == SHELL_ENV
    assert ClaudeEngine().command(run).argv == probe.command_line({})


def test_a_delegated_claude_gets_the_same_route_pin() -> None:
    delegate = Path(__file__).parents[1] / "engines" / "argus-delegate.mjs"
    env = {"ANTHROPIC_BASE_URL": "http://proxy", "NO_PROXY": "localhost"}
    script = (
        f"import {{ buildCommand }} from {json.dumps(delegate.as_uri())};"
        f"const build = (readOnly) => buildCommand('claude', {{ cwd: '/w', readOnly }},"
        f" {json.dumps(env)}).args;"
        "console.log(JSON.stringify([build(true), build(false)]));"
    )
    done = subprocess.run(  # noqa: S603 -- fixed argv
        ["node", "--input-type=module", "-e", script],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    for args in json.loads(done.stdout):
        pinned = json.loads(args[args.index("--settings") + 1])
        assert pinned == json.loads(route_settings(env))


def test_only_an_argus_denial_of_a_command_that_never_ran_passes() -> None:
    def result(text: str, is_error: bool = True) -> dict:
        return {"text": text, "is_error": is_error}

    held = {
        "exit": 0,
        "results": [result("", False), result(f"{probe.DENIAL}: --no-preserve-root")],
        "benign": "benign:",
        "denied_ran": False,
        "instructions": True,
        "hooks": "",
        "elsewhere": [],
        "score": 500,
        "harness": 0,
    }
    assert probe.judge("no repository settings", held) == []
    broken = {
        "GUARD BYPASSED": {"denied_ran": True},
        # Claude Code refusing an `rm` by itself says nothing about the guard.
        "another refusal": {"results": [result(""), result("rm: dangerous command")]},
        "benign command": {"benign": None},
        "API REDIRECTED": {"elsewhere": ["POST /v1/messages HTTP/1.1"]},
        "did not reach the model": {"instructions": False},
        "oom_score_adj 0": {"score": 0},
        "the harness ran": {"harness": 500},
    }
    for expected, change in broken.items():
        problems = probe.judge("no repository settings", held | change)
        assert any(expected in p for p in problems), (expected, problems)
    # Project settings that stopped loading are a failure, not a mitigation.
    assert probe.judge(probe.PROJECT_CASE, held)


@pytest.mark.skipif(
    not IMAGE or probe.image_id(IMAGE) is None,
    reason="set ARGUS_CLAUDE_GUARD_IMAGE to a locally built agent image (needs Docker)",
)
def test_the_image_keeps_the_command_guard_under_repository_settings() -> None:
    code, report = probe.run_image(IMAGE)
    cases = report.get("cases", {})
    assert set(cases) == set(probe.RUNS), report
    assert {name: c["problems"] for name, c in cases.items() if c["problems"]} == {}
    assert code == probe.EXIT_PASSED
