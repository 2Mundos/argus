"""Opt-in repeat guard acceptance runner
(packages/worker-tools/engines/repeat_guard_acceptance.py).

The delegate is a scripted fake, so these tests are deterministic protocol evidence about
the runner (prerequisite order, blocked reporting, bounds, receipt shape). They are not
live model proof: the quotes below are fixtures, not something a model said.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ENGINES = Path(__file__).resolve().parents[3] / "packages" / "worker-tools" / "engines"
spec = importlib.util.spec_from_file_location(
    "repeat_guard_acceptance", ENGINES / "repeat_guard_acceptance.py"
)
assert spec and spec.loader
acc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acc)

REMINDER = (
    "You have made the same Bash call 8 times in a row with the same arguments: "
    '{"command":"echo argus-repeat-probe"}. Read the previous result and change your '
    "approach or finish."
)
SECRET = "sk-ant-api03-TESTSECRETTESTSECRETTESTSECRET"


def stream(received: str | None) -> str:
    """Claude stream-json tail: a tool result that mentions RECEIVED, then the final text."""
    events = [{"type": "user", "message": "tool_result RECEIVED: injected by a tool"}]
    if received is not None:
        events.append({"type": "result", "result": f"done\nRECEIVED: {received}"})
    else:
        events.append({"type": "result", "result": "done"})
    return "\n".join(json.dumps(e) for e in events)


class FakeDelegate:
    """Stands in for subprocess.run: records argv and env, answers by sub-command."""

    def __init__(self, probe=None, quotes=None, usage=None, exit_code=0):
        self.probe = probe or (0, {"ok": True, "auth_source": "gateway_sentinel"})
        self.quotes = quotes or {}
        self.usage = usage
        self.exit_code = exit_code
        self.calls: list[list[str]] = []
        self.envs: list[dict] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.envs.append(kwargs.get("env") or {})
        if "--auth-probe" in argv:
            code, report = self.probe
            if report == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(
                argv, code, json.dumps(report) + "\n", ""
            )
        prompt = Path(argv[argv.index("--prompt-file") + 1]).read_text()
        kind = "repeat" if "argus-repeat-probe" in prompt else "control"
        arm = "reminder_off" if argv[0].endswith("off-delegate") else "reminder_on"
        report = {
            "status": "finished",
            "exit_code": 0,
            "timed_out": False,
            "model": "claude-haiku-5-5",
            "tail": stream(self.quotes.get((kind, arm), "none")),
        }
        if self.usage is not None:
            report["usage"] = self.usage
        return subprocess.CompletedProcess(
            argv, self.exit_code, json.dumps(report) + "\n", ""
        )

    @property
    def model_runs(self):
        return [c for c in self.calls if "--auth-probe" not in c]


@pytest.fixture
def env(tmp_path):
    policy = tmp_path / "live" / "argus-model-policy.json"
    policy.parent.mkdir()
    policy.write_text("{}")
    managed = tmp_path / "managed-settings.json"
    managed.write_text(
        json.dumps(
            {
                "hooks": {
                    "PostToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3 /usr/local/lib/argus/repeat_guard.py",
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )
    return {
        "ARGUS_MODEL_POLICY_FILE": str(policy),
        "ARGUS_CLAUDE_MANAGED_SETTINGS": str(managed),
        "ARGUS_AGENT_TOKEN": SECRET,
        "ARGUS_API_URL": "https://argus.example",
    }


def opts(*extra):
    return acc.parse_args(
        [
            "--real-worker",
            "--delegate",
            "/opt/delegate",
            "--delegate-reminder-off",
            "/opt/off-delegate",
            *extra,
        ]
    )


GOOD = {("repeat", "reminder_on"): REMINDER}


def test_blocked_without_opt_in_and_nothing_runs(env):
    fake = FakeDelegate()
    receipt = acc.build_receipt(acc.parse_args([]), fake, env)
    assert receipt["status"] == "blocked" and receipt["blocked_at"] == "opt_in"
    assert receipt["reason"] == "real_worker_flag_not_given"
    assert fake.calls == [] and receipt["cells"] == []


@pytest.mark.parametrize(
    ("probe", "reason"),
    [
        ((78, {"blocked": "auth_missing", "need": "claude login"}), "auth_missing"),
        ((127, {"blocked": "not_installed"}), "not_installed"),
        ((124, {"inconclusive": "version_timeout"}), "version_timeout"),
        ((79, {}), "provider_rejected"),
        ((0, {"ok": False}), "auth_probe_failed"),
        ((0, "timeout"), "auth_probe_timeout"),
    ],
)
def test_auth_probe_failure_is_blocked_before_any_model_work(env, probe, reason):
    fake = FakeDelegate(probe=probe)
    receipt = acc.build_receipt(opts(), fake, env)
    assert (receipt["status"], receipt["reason"]) == ("blocked", reason)
    assert receipt["blocked_at"] == "auth_probe" and receipt["cells"] == []
    assert (
        all("--auth-probe" in c for c in fake.calls) and len(fake.calls) == 1
    )  # no retry
    assert fake.model_runs == []


def test_prerequisites_run_in_order_and_stop_at_the_first_failure(env, tmp_path):
    env["ARGUS_CLAUDE_MANAGED_SETTINGS"] = str(tmp_path / "absent.json")
    fake = FakeDelegate()
    receipt = acc.build_receipt(opts(), fake, env)
    assert receipt["blocked_at"] == "managed_settings" and fake.calls == []
    assert [s["name"] for s in receipt["prerequisites"]] == [
        "opt_in",
        "delegate",
        "model_policy",
        "managed_settings",
    ]


def test_managed_settings_without_the_hook_is_blocked(env, tmp_path):
    Path(env["ARGUS_CLAUDE_MANAGED_SETTINGS"]).write_text(
        '{"hooks": {"PostToolUse": []}}'
    )
    receipt = acc.build_receipt(opts(), FakeDelegate(), env)
    assert receipt["reason"] == "repeat_guard_not_registered"


def test_missing_model_policy_is_blocked(env, tmp_path):
    env["ARGUS_MODEL_POLICY_FILE"] = str(tmp_path / "none.json")
    assert (
        acc.build_receipt(opts(), FakeDelegate(), env)["blocked_at"] == "model_policy"
    )


def test_reminder_off_arm_needs_its_own_probed_delegate(env):
    fake = FakeDelegate()
    receipt = acc.build_receipt(
        acc.parse_args(["--real-worker", "--delegate", "/opt/d"]), fake, env
    )
    assert receipt["blocked_at"] == "reminder_off_delegate" and fake.model_runs == []
    assert len(fake.calls) == 1  # the reminder-on probe only


def test_full_matrix_passes_with_quote_and_delegate_usage(env):
    usage = {"input_tokens": 11, "output_tokens": 7}
    fake = FakeDelegate(quotes=GOOD, usage=usage)
    receipt = acc.build_receipt(opts("--samples", "2"), fake, env)
    assert receipt["status"] == "passed"
    assert (
        len(receipt["cells"])
        == receipt["bounds"]["max_runs"]
        == 8
        == len(fake.model_runs)
    )
    (first,) = [
        c
        for c in receipt["cells"]
        if c["kind"] == "repeat" and c["arm"] == "reminder_on"
    ][:1]
    assert first["received_quote"] == REMINDER[: acc.MAX_QUOTE_CHARS]
    assert first["usage"] == usage
    assert receipt["schema"] == acc.SCHEMA and receipt["version"] == acc.VERSION
    for run in fake.model_runs:  # explicit bounds on every run
        assert run[run.index("--timeout") + 1] == "180"
    assert all(len(json.dumps(c)) < 4096 for c in receipt["cells"])


def test_runs_are_isolated_from_the_live_relays_and_token(env):
    fake = FakeDelegate(quotes=GOOD)
    acc.build_receipt(opts(), fake, env)
    for e in fake.envs[2:]:  # after the two probes
        assert "ARGUS_AGENT_TOKEN" not in e and "ARGUS_API_URL" not in e
        assert e["ARGUS_MODEL_POLICY_FILE"] != env["ARGUS_MODEL_POLICY_FILE"]


def test_usage_is_null_when_the_delegate_reports_none(env):
    receipt = acc.build_receipt(opts(), FakeDelegate(quotes=GOOD), env)
    assert all(c["usage"] is None for c in receipt["cells"])


def test_no_received_line_means_no_quote_and_no_pass(env):
    fake = FakeDelegate(quotes={("repeat", "reminder_on"): None})
    receipt = acc.build_receipt(opts(), fake, env)
    cell = receipt["cells"][0]
    assert cell["received_observed"] is False and cell["received_quote"] is None
    assert cell["status"] == "inconclusive" and receipt["status"] == "inconclusive"


def test_looping_reminder_missing_from_the_quote_fails(env):
    receipt = acc.build_receipt(opts(), FakeDelegate(quotes={}), env)
    assert receipt["cells"][0]["reason"] == "reminder_not_seen"
    assert receipt["status"] == "failed"


def test_reminder_in_the_control_or_off_arm_fails(env):
    quotes = {**GOOD, ("control", "reminder_on"): REMINDER}
    receipt = acc.build_receipt(opts(), FakeDelegate(quotes=quotes), env)
    bad = [c for c in receipt["cells"] if c["status"] == "failed"]
    assert [(c["kind"], c["arm"], c["reason"]) for c in bad] == [
        ("control", "reminder_on", "reminder_seen")
    ]


def test_credential_shaped_quote_is_withheld_and_receipt_is_secret_free(env):
    fake = FakeDelegate(quotes={**GOOD, ("control", "reminder_on"): f"leaked {SECRET}"})
    receipt = acc.build_receipt(opts(), fake, env)
    text = json.dumps(receipt)
    assert SECRET not in text and "argus.example" not in text
    cell = next(
        c
        for c in receipt["cells"]
        if c["kind"] == "control" and c["arm"] == "reminder_on"
    )
    assert cell["received_quote"] is None and cell["received_quote_withheld"] is True
    assert cell["status"] == "inconclusive"


def test_only_the_models_final_result_counts_as_received():
    assert acc.extract_received(stream(None)) is None
    assert acc.extract_received(stream("hello world")) == "hello world"
    assert acc.extract_received("not json\n[1]\n") is None


def test_failed_run_is_not_a_pass(env):
    receipt = acc.build_receipt(opts(), FakeDelegate(quotes=GOOD, exit_code=1), env)
    assert (
        receipt["status"] == "failed"
        and receipt["cells"][0]["reason"] == "run_did_not_finish_cleanly"
    )


def test_total_timeout_stops_the_matrix(env, monkeypatch):
    ticks = iter([0.0] + [10_000.0] * 100)
    monkeypatch.setattr(acc.time, "monotonic", lambda: next(ticks))
    fake = FakeDelegate(quotes=GOOD)
    receipt = acc.build_receipt(opts("--total-timeout", "5"), fake, env)
    assert {c["status"] for c in receipt["cells"]} == {"not_run"}
    assert fake.model_runs == [] and receipt["status"] != "passed"


@pytest.mark.parametrize(
    "bad",
    [
        ["--samples", "0"],
        ["--samples", "4"],
        ["--timeout", "0"],
        ["--timeout", "601"],
        ["--total-timeout", "3601"],
    ],
)
def test_bounds_are_enforced(bad):
    with pytest.raises(SystemExit):
        acc.parse_args(bad)


def test_main_exit_codes_and_receipt_file(env, tmp_path, capsys):
    out = tmp_path / "receipt.json"
    code = acc.main(["--receipt", str(out)], FakeDelegate(), env)
    assert code == 3
    assert json.loads(out.read_text())["status"] == "blocked"
    assert json.loads(capsys.readouterr().out)["version"] == 1
    argv = [
        "--real-worker",
        "--delegate",
        "/opt/delegate",
        "--delegate-reminder-off",
        "/opt/off-delegate",
    ]
    assert acc.main(argv, FakeDelegate(quotes=GOOD), env) == 0
    assert acc.main(argv, FakeDelegate(), env) == 1
