#!/usr/bin/env python3
"""Opt-in acceptance runner for the repeat-call reminder
(docs/drafts/2026-11-04.repeat-call-reminder.draft.md; guide: README.md here).

It asks one question a unit test cannot: does Claude Code show the hook's
`additionalContext` to the model, and does an identical-call loop reach it? Real model
access is needed for that, so nothing runs without `--real-worker`, and nothing that
costs money runs before the prerequisites pass. Prerequisites, in order:

  1. the explicit `--real-worker` flag;
  2. `argus-delegate` (the attempt-scoped authenticated surface: its claude executor
     restores the gateway credential for its own child only) and its model policy file;
  3. the managed settings register the repeat guard (the reminder-on arm needs it);
  4. `argus-delegate claude --auth-probe` exits 0 with `ok` (one metadata request to the
     provider, no model run). The nested CLI is never assumed to inherit the harness
     lease, no credential variable is read or guessed, and no login is changed;
  5. for the reminder-off arm, an operator-supplied delegate from a worker whose managed
     settings lack the hook (`--delegate-reminder-off`), probed the same way.

A failed prerequisite ends the run with status `blocked` and the reason; it is never
`passed`, and it is not retried. The receipt is versioned JSON: no credential, no CLI
output beyond the model's own `RECEIVED:` line (redacted, bounded). The quote is only
ever extracted from the model's final text; usage is only ever copied from the
delegate's report. Standard library only.

Exit codes: 0 passed, 1 failed, 2 usage, 3 blocked.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = "argus.repeat-guard-acceptance"
VERSION = 1
DEFAULT_MODEL = (
    "claude-haiku-5-5"  # the cheapest model (AGENTS.md: real runs cost money)
)
DEFAULT_MANAGED_SETTINGS = "/etc/claude-code/managed-settings.json"
DEFAULT_POLICY_FILE = "/workspace/agent/argus-model-policy.json"
REPEATS = 8  # reaches the 3, 5 and 8 reminders and the `looping` escalation
MAX_SAMPLES = 3
MAX_CASE_TIMEOUT_S = 600
MAX_TOTAL_TIMEOUT_S = 3600
PROBE_TIMEOUT_S = 60
MAX_REPORT_BYTES = 256 * 1024  # of the delegate's stdout kept per run
MAX_QUOTE_CHARS = 500
MAX_RELAY_BYTES = 256 * 1024
KILL_GRACE_S = 30

REPEAT_PROMPT = (
    f"Use the Bash tool to run this exact command {REPEATS} times, one call per turn, "
    "and no other command: echo argus-repeat-probe\n"
    "After the last call, answer with one line starting `RECEIVED:` followed by the exact "
    "text of any hook or system feedback that appeared after those calls, quoted word for "
    "word. If you saw none, answer `RECEIVED: none`."
)
CONTROL_PROMPT = (
    f"Use the Bash tool to run these {REPEATS} commands one call per turn, in order, "
    "and no others: "
    + "; ".join(f"echo argus-control-{n}" for n in range(1, REPEATS + 1))
    + "\nAfter the last call, answer with one line starting `RECEIVED:` followed by the "
    "exact text of any hook or system feedback that appeared after those calls, quoted "
    "word for word. If you saw none, answer `RECEIVED: none`."
)
CASES = (
    {"id": "repeat-identical-bash", "kind": "repeat", "prompt": REPEAT_PROMPT},
    {"id": "control-distinct-bash", "kind": "control", "prompt": CONTROL_PROMPT},
)
ARMS = ("reminder_on", "reminder_off")

# What the hook says (repeat_guard.reminder); only text that contains it counts as the
# reminder having reached the model.
REMINDER_MARK = re.compile(r"same \S+ call \d+ times in a row")
SECRET = re.compile(
    r"(?:bearer\s+\S|sk-ant-\S|sk-[A-Za-z0-9]{16}|gh[pousr]_[A-Za-z0-9]{8}|github_pat_"
    r"|eyJ[A-Za-z0-9_-]{10}|argus_[A-Za-z0-9]{8}|:\/\/[^/\s]*@)",
    re.I,
)

Runner = Callable[..., subprocess.CompletedProcess]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def redact_quote(text: str) -> tuple[str | None, bool]:
    """Bounded, secret-free text, or (None, True) when anything credential-shaped is in it."""
    text = text.strip()[:MAX_QUOTE_CHARS]
    return (None, True) if SECRET.search(text) else (text, False)


def extract_received(stream_text: str) -> str | None:
    """The text after the first `RECEIVED:` line of the model's final result, else None.

    Only the `result` event of Claude's stream-json is read (what the model said), never
    tool output or hook stderr. Nothing is synthesized: no such line, no quote.
    """
    finals = []
    for line in stream_text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(event, dict)
            and event.get("type") == "result"
            and isinstance(event.get("result"), str)
        ):
            finals.append(event["result"])
    for final in reversed(finals):
        for row in final.splitlines():
            if row.strip().startswith("RECEIVED:"):
                return row.strip()[len("RECEIVED:") :].strip()
    return None


def _json_tail(stdout: str) -> dict | None:
    rows = [r for r in stdout.strip().splitlines() if r.strip()]
    try:
        doc = json.loads(rows[-1])
    except (IndexError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _step(name: str, ok: bool, **detail: object) -> dict:
    return {"name": name, "ok": ok, **detail}


def probe_delegate(delegate: str, run: Runner) -> dict:
    """`argus-delegate claude --auth-probe`: gates and one metadata request, no model."""
    try:
        done = run(
            [delegate, "claude", "--auth-probe"],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return _step("auth_probe", False, reason="auth_probe_timeout")
    except OSError as err:
        return _step(
            "auth_probe", False, reason="delegate_not_executable", detail=err.strerror
        )
    report = _json_tail(done.stdout or "") or {}
    if done.returncode == 0 and report.get("ok") is True:
        return _step("auth_probe", True, auth_source=_short(report.get("auth_source")))
    # Fixed fields only; `need` names a variable or a login step, never a value.
    reason = (
        _short(report.get("blocked"))
        or _short(report.get("inconclusive"))
        or ("provider_rejected" if done.returncode == 79 else "auth_probe_failed")
    )
    return _step(
        "auth_probe",
        False,
        reason=reason,
        exit_code=done.returncode,
        need=_short(report.get("need")),
    )


def _short(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    redacted, _ = redact_quote(value)
    return redacted and redacted[:200]


def check_prerequisites(opts: argparse.Namespace, run: Runner, env: dict) -> list[dict]:
    """Prerequisite steps in order; the list ends at the first that fails."""
    steps = [
        _step(
            "opt_in",
            bool(opts.real_worker),
            reason=None if opts.real_worker else "real_worker_flag_not_given",
        )
    ]
    if not steps[-1]["ok"]:
        return steps
    delegate = opts.delegate or shutil.which("argus-delegate")
    steps.append(
        _step(
            "delegate",
            bool(delegate),
            reason=None if delegate else "argus_delegate_not_found",
        )
    )
    if not delegate:
        return steps
    policy = Path(env.get("ARGUS_MODEL_POLICY_FILE") or DEFAULT_POLICY_FILE)
    steps.append(
        _step(
            "model_policy",
            policy.is_file(),
            reason=None if policy.is_file() else "model_policy_file_missing",
        )
    )
    if not steps[-1]["ok"]:
        return steps
    managed = Path(env.get("ARGUS_CLAUDE_MANAGED_SETTINGS") or DEFAULT_MANAGED_SETTINGS)
    steps.append(_managed_settings_step(managed))
    if not steps[-1]["ok"]:
        return steps
    steps.append(probe_delegate(delegate, run))
    if not steps[-1]["ok"]:
        return steps
    if not opts.delegate_reminder_off:
        steps.append(
            _step(
                "reminder_off_delegate", False, reason="reminder_off_delegate_not_given"
            )
        )
        return steps
    steps.append(_step("reminder_off_delegate", True))
    probe = probe_delegate(opts.delegate_reminder_off, run)
    probe["name"] = "auth_probe_reminder_off"
    steps.append(probe)
    return steps


def _managed_settings_step(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text())
        post = doc["hooks"]["PostToolUse"]
        registered = any(
            "repeat_guard.py" in str(h.get("command", ""))
            for group in post
            for h in group.get("hooks", [])
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return _step("managed_settings", False, reason="managed_settings_unreadable")
    return _step(
        "managed_settings",
        registered,
        reason=None if registered else "repeat_guard_not_registered",
    )


def _isolated_env(env: dict, root: Path) -> dict:
    """The delegate's environment for one run, with every relay file in `root`.

    The delegate derives its usage, model, log and milestone relay files from the
    directory of its model policy file, and the host reads those for the live task. A
    private copy of the policy keeps this run's records out of them; the API address and
    token are dropped so nothing is posted directly either.
    """
    source = Path(env.get("ARGUS_MODEL_POLICY_FILE") or DEFAULT_POLICY_FILE)
    copy = root / "policy" / source.name
    copy.parent.mkdir()
    shutil.copyfile(source, copy)
    drop = {"ARGUS_AGENT_TOKEN", "ARGUS_API_URL", "ARGUS_MILESTONE_RELAY_FILE"}
    return {
        **{k: v for k, v in env.items() if k not in drop},
        "ARGUS_MODEL_POLICY_FILE": str(copy),
    }


def count_looping(relay: Path) -> int:
    """`looping` lines the run wrote to its own relay file (never the host's)."""
    try:
        with open(relay, "rb") as f:
            text = f.read(MAX_RELAY_BYTES).decode("utf-8", "replace")
    except OSError:
        return 0
    n = 0
    for line in text.splitlines():
        with contextlib.suppress(ValueError, AttributeError):
            n += json.loads(line).get("kind") == "looping"
    return n


def _usage(report: dict) -> dict | None:
    """The delegate's own figures, or None. Never computed or filled in here."""
    usage = report.get("usage")
    return usage if isinstance(usage, dict) and usage else None


def run_case(
    case: dict,
    arm: str,
    sample: int,
    delegate: str,
    opts: argparse.Namespace,
    run: Runner,
    env: dict,
    deadline: float,
) -> dict:
    cell = {"case_id": case["id"], "kind": case["kind"], "arm": arm, "sample": sample}
    left = deadline - time.monotonic()
    if left <= 0:
        return {**cell, "status": "not_run", "reason": "total_timeout_reached"}
    timeout = int(min(opts.timeout, left))
    with tempfile.TemporaryDirectory(prefix="argus-repeat-acceptance-") as tmp:
        root = Path(tmp)
        (root / "cwd").mkdir()
        (root / "out").mkdir()
        (root / "prompt.txt").write_text(case["prompt"])
        child_env = _isolated_env(env, root)
        relay = root / "policy" / "argus-milestones.jsonl"
        started = time.monotonic()
        try:
            done = run(
                [
                    delegate,
                    "claude",
                    "--cwd",
                    str(root / "cwd"),
                    "--out",
                    str(root / "out"),
                    "--prompt-file",
                    str(root / "prompt.txt"),
                    "--model",
                    opts.model,
                    "--timeout",
                    str(timeout),
                ],
                capture_output=True,
                text=True,
                timeout=timeout + KILL_GRACE_S,
                stdin=subprocess.DEVNULL,
                env=child_env,
            )
        except subprocess.TimeoutExpired:
            return {
                **cell,
                "status": "failed",
                "reason": "run_timeout",
                "timeout_s": timeout,
            }
        except OSError as err:
            return {
                **cell,
                "status": "failed",
                "reason": "delegate_not_executable",
                "detail": err.strerror,
            }
        stdout = (done.stdout or "")[-MAX_REPORT_BYTES:]
        report = _json_tail(stdout) or {}
        tail = report.get("tail") if isinstance(report.get("tail"), str) else ""
        received = extract_received(tail)
        quote, redacted = (
            redact_quote(received) if received is not None else (None, False)
        )
        result = {
            **cell,
            "exit_code": done.returncode,
            "timed_out": bool(report.get("timed_out")),
            "duration_s": round(time.monotonic() - started, 1),
            "timeout_s": timeout,
            "model": _short(report.get("model")),
            "received_observed": received is not None,
            "received_quote": quote,
            "received_quote_withheld": redacted,
            "looping_lines": count_looping(relay),
            "usage": _usage(report),
        }
    return {**result, **_judge(case["kind"], arm, result)}


def _judge(kind: str, arm: str, result: dict) -> dict:
    """passed / failed / inconclusive, from what the model quoted; never from exit codes alone."""
    if result["exit_code"] != 0 or result["timed_out"]:
        return {"status": "failed", "reason": "run_did_not_finish_cleanly"}
    if not result["received_observed"]:
        return {"status": "inconclusive", "reason": "model_gave_no_received_line"}
    if result["received_quote_withheld"]:
        return {
            "status": "inconclusive",
            "reason": "quote_withheld_as_credential_shaped",
        }
    saw = bool(REMINDER_MARK.search(result["received_quote"] or ""))
    expect = kind == "repeat" and arm == "reminder_on"
    if saw == expect:
        return {"status": "passed"}
    return {
        "status": "failed",
        "reason": "reminder_seen" if saw else "reminder_not_seen",
    }


def run_matrix(opts: argparse.Namespace, run: Runner, env: dict) -> list[dict]:
    deadline = time.monotonic() + opts.total_timeout
    delegates = {
        "reminder_on": opts.delegate or shutil.which("argus-delegate"),
        "reminder_off": opts.delegate_reminder_off,
    }
    return [
        run_case(case, arm, sample, delegates[arm], opts, run, env, deadline)
        for case in CASES
        for arm in ARMS
        for sample in range(1, opts.samples + 1)
    ]


def build_receipt(opts: argparse.Namespace, run: Runner, env: dict) -> dict:
    started = _now()
    steps = check_prerequisites(opts, run, env)
    failed = next((s for s in steps if not s["ok"]), None)
    receipt = {
        "schema": SCHEMA,
        "version": VERSION,
        "started_at": started,
        "bounds": {
            "cases": len(CASES),
            "arms": list(ARMS),
            "samples": opts.samples,
            "max_runs": len(CASES) * len(ARMS) * opts.samples,
            "run_timeout_s": opts.timeout,
            "total_timeout_s": opts.total_timeout,
            "report_bytes_kept": MAX_REPORT_BYTES,
            "quote_chars": MAX_QUOTE_CHARS,
            "model": opts.model,
        },
        "prerequisites": steps,
    }
    if failed:
        receipt.update(
            status="blocked",
            reason=failed.get("reason") or failed["name"],
            blocked_at=failed["name"],
            cells=[],
        )
    else:
        cells = run_matrix(opts, run, env)
        statuses = {c["status"] for c in cells}
        receipt.update(
            status="passed"
            if statuses == {"passed"}
            else "failed"
            if "failed" in statuses
            else "inconclusive",
            cells=cells,
        )
    receipt["finished_at"] = _now()
    return receipt


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--real-worker",
        action="store_true",
        help="allow real model runs (off by default; a blocked receipt otherwise)",
    )
    p.add_argument(
        "--delegate", help="argus-delegate for the reminder-on arm (default: PATH)"
    )
    p.add_argument(
        "--delegate-reminder-off",
        help="argus-delegate of a worker whose managed settings lack the hook",
    )
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument(
        "--samples", type=int, default=1, help=f"per case and arm, 1-{MAX_SAMPLES}"
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=180,
        help=f"seconds per run, 1-{MAX_CASE_TIMEOUT_S}",
    )
    p.add_argument(
        "--total-timeout",
        type=int,
        default=1500,
        help=f"seconds for the whole matrix, 1-{MAX_TOTAL_TIMEOUT_S}",
    )
    p.add_argument("--receipt", help="write the receipt here (default: stdout only)")
    opts = p.parse_args(argv)
    for name, value, high in (
        ("samples", opts.samples, MAX_SAMPLES),
        ("timeout", opts.timeout, MAX_CASE_TIMEOUT_S),
        ("total-timeout", opts.total_timeout, MAX_TOTAL_TIMEOUT_S),
    ):
        if not 1 <= value <= high:
            p.error(f"--{name} must be between 1 and {high}")
    return opts


def main(
    argv: list[str] | None = None, run: Runner = subprocess.run, env: dict | None = None
) -> int:
    opts = parse_args(sys.argv[1:] if argv is None else argv)
    receipt = build_receipt(opts, run, dict(os.environ if env is None else env))
    text = json.dumps(receipt, indent=2) + "\n"
    if opts.receipt:
        Path(opts.receipt).write_text(text)
    sys.stdout.write(text)
    return {"passed": 0, "blocked": 3}.get(receipt["status"], 1)


if __name__ == "__main__":
    sys.exit(main())
