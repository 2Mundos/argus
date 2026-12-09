"""Pure logic for the Codex security acceptance runner (no docker, root, or network)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

ACCEPTANCE = (
    Path(__file__).resolve().parents[3]
    / "packages"
    / "worker-tools"
    / "security"
    / "acceptance.py"
)
spec = importlib.util.spec_from_file_location("codex_security_acceptance", ACCEPTANCE)
assert spec and spec.loader
acc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acc)

DIGEST = f"sha256:{'c' * 64}"
STATUS = (
    "Uid:\t1000\t1000\t1000\t1000\n"
    "CapEff:\t0000000000000000\n"
    "NoNewPrivs:\t1\n"
    "Seccomp:\t2\n"
)

# Minimal TS fixture mirroring installed-provider-preflight.ts constants/rules.
TS_MATCHING = """
export const FORBIDDEN = ["--dangerously-bypass-hook-trust", "bypass_hook_trust"] as const;
export const EXPECTED_CAP_EFF = "0000000000000000";
export function isolationBlockers(iso: Isolation): string[] {
  const blockers: string[] = [];
  if (!iso.bwrap.path) blockers.push("bwrap is not on PATH");
  if (iso.capEff !== EXPECTED_CAP_EFF)
    blockers.push(`CapEff is ${iso.capEff ?? "unknown"}, expected ${EXPECTED_CAP_EFF}`);
  if (iso.noNewPrivs !== 1) blockers.push(`NoNewPrivs is ${iso.noNewPrivs ?? "unknown"}, not 1`);
  if (iso.seccomp !== 2) blockers.push(`no seccomp filter (Seccomp ${iso.seccomp ?? "unknown"})`);
  if (!iso.imageDigest || !/^sha256:[0-9a-f]{64}$/.test(iso.imageDigest))
    blockers.push("image digest unknown");
  if (iso.uid === null) blockers.push("uid unknown");
  else if (iso.uid === 0) blockers.push("running as uid 0");
  return blockers;
}
"""

TS_WRONG_CAP = TS_MATCHING.replace(
    'EXPECTED_CAP_EFF = "0000000000000000"',
    'EXPECTED_CAP_EFF = "ffffffffffffffff"',
)

TS_MISSING_FORBIDDEN = """
export const EXPECTED_CAP_EFF = "0000000000000000";
export function isolationBlockers(iso: Isolation): string[] {
  if (!iso.bwrap.path) return ["bwrap"];
  if (iso.capEff !== EXPECTED_CAP_EFF) return ["CapEff"];
  if (iso.noNewPrivs !== 1) return ["NoNewPrivs"];
  if (iso.seccomp !== 2) return ["seccomp"];
  if (!iso.imageDigest) return ["imageDigest"];
  if (iso.uid === 0) return ["uid"];
  return [];
}
"""


class FakeProbe(acc.Probe):
    def __init__(
        self,
        *,
        files: dict[str, str] | None = None,
        which: dict[str, str | None] | None = None,
        runs: dict[tuple[str, tuple[str, ...]], str | None] | None = None,
        env: dict[str, str | None] | None = None,
    ) -> None:
        self._files = {
            "/proc/self/status": STATUS,
            "/proc/self/attr/current": "argus-codex-worker (enforce)\n",
            **(files or {}),
        }
        self._which = {
            "bwrap": "/usr/bin/bwrap",
            "docker": "/usr/bin/docker",
            "apparmor_parser": "/usr/sbin/apparmor_parser",
            "bun": "/usr/bin/bun",
            "python3": "/usr/bin/python3",
            "codex": "/usr/bin/codex",
            "jq": "/usr/bin/jq",
            **(which or {}),
        }
        self._runs = runs or {}
        self._env = {"ARGUS_IMAGE_DIGEST": DIGEST, **(env or {})}

    def read_file(self, path: str) -> str | None:
        return self._files.get(path)

    def which(self, name: str) -> str | None:
        return self._which.get(name)

    def run(self, file: str, args: list[str]) -> str | None:
        key = (file, tuple(args))
        if key in self._runs:
            return self._runs[key]
        if file.endswith("bwrap") and args == ["--version"]:
            return "bubblewrap 0.11.0\n"
        if file.endswith("codex") and args == ["--version"]:
            return "codex-cli 0.162.1\n"
        if file.endswith("bun") and args == ["--version"]:
            return "1.2.0\n"
        if "docker" in file and args[:1] == ["info"]:
            return '["name=apparmor","name=seccomp"]\n'
        return "ok\n"

    @property
    def env(self) -> dict[str, str | None]:
        return self._env


def confined_probe(**kwargs: Any) -> FakeProbe:
    return FakeProbe(**kwargs)


def test_confined_environment_has_no_blocking_reasons() -> None:
    probe = confined_probe()
    iso = acc.measure_isolation(probe)
    assert acc.isolation_blockers(iso) == []
    assert acc.blocking_reasons(iso, probe) == []
    assert iso["uid"] == 1000
    assert iso["capEff"] == acc.EXPECTED_CAP_EFF
    assert iso["noNewPrivs"] == 1
    assert iso["seccomp"] == 2
    assert iso["bwrap"]["path"] == "/usr/bin/bwrap"
    assert iso["imageDigest"] == DIGEST


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (
            lambda: confined_probe(which={"bwrap": None}),
            "bwrap is not on PATH",
        ),
        (
            lambda: confined_probe(
                files={
                    "/proc/self/status": STATUS.replace(
                        "CapEff:\t0000000000000000", "CapEff:\t00000000a80425fb"
                    )
                }
            ),
            "CapEff is 00000000a80425fb",
        ),
        (
            lambda: confined_probe(
                files={
                    "/proc/self/status": STATUS.replace(
                        "NoNewPrivs:\t1", "NoNewPrivs:\t0"
                    )
                }
            ),
            "NoNewPrivs is 0",
        ),
        (
            lambda: confined_probe(
                files={
                    "/proc/self/status": STATUS.replace("Seccomp:\t2", "Seccomp:\t0")
                }
            ),
            "no seccomp filter",
        ),
        (
            lambda: confined_probe(
                files={
                    "/proc/self/status": STATUS.replace(
                        "Uid:\t1000\t1000\t1000\t1000", "Uid:\t0\t0\t0\t0"
                    )
                }
            ),
            "uid 0",
        ),
        (
            lambda: confined_probe(env={"ARGUS_IMAGE_DIGEST": None}),
            "image digest unknown",
        ),
        (
            lambda: confined_probe(env={"ARGUS_IMAGE_DIGEST": "latest"}),
            "image digest unknown",
        ),
    ],
)
def test_each_isolation_deviation_yields_reason(mutate, reason: str) -> None:
    probe = mutate()
    iso = acc.measure_isolation(probe)
    joined = "; ".join(acc.isolation_blockers(iso))
    assert reason in joined


def test_missing_docker_and_apparmor_parser_are_blockers() -> None:
    probe = confined_probe(which={"docker": None, "apparmor_parser": None})
    iso = acc.measure_isolation(probe)
    reasons = acc.blocking_reasons(iso, probe)
    assert "docker is not on PATH" in reasons
    assert "apparmor_parser is not on PATH" in reasons


def test_live_app_runner_root_is_refused() -> None:
    assert acc.live_runtime_refused("/app") is not None
    assert acc.live_runtime_refused("/app/src") is not None
    assert acc.live_runtime_refused("/application") is None
    assert "never the live /app" in (acc.live_runtime_refused("/app") or "")


def test_blocked_status_and_exit_when_blockers_exist() -> None:
    checks = [
        acc.classify_check(
            check_id="bun-codex-hook-trust",
            layer="deterministic",
            exit_code=0,
            scheduled=True,
            detail="deterministic: ok",
        ),
        acc.classify_check(
            check_id="installed-provider-e2e",
            layer="runtime",
            exit_code=None,
            scheduled=False,
            executed=False,
            detail="not scheduled",
        ),
    ]
    blockers = ["bwrap is not on PATH"]
    status, reasons = acc.verdict(blockers=blockers, checks=checks, offline=False)
    assert status == "blocked"
    assert reasons == blockers
    assert acc.EXIT_BLOCKED == 3
    # Runtime must not be scheduled when blocked: pending, never passed.
    assert checks[1]["status"] == "pending"
    assert checks[1]["status"] != "passed"


def test_runtime_never_passed_on_deterministic_evidence() -> None:
    sneaky = [
        {
            "id": "installed-provider-e2e",
            "layer": "runtime",
            "status": "passed",
            "detail": "deterministic suites were green",
            "executed": False,
        },
        {
            "id": "sandbox-probe",
            "layer": "runtime",
            "status": "passed",
            "detail": "offline validate-offline.sh ok",
            # missing executed => treated as not executed
        },
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "passed",
            "detail": "claimed without running",
            "executed": False,
        },
    ]
    fixed = acc.never_runtime_passed_on_deterministic(sneaky)
    assert all(c["status"] == "pending" for c in fixed)
    assert (
        "runtime check not executed; deterministic evidence only" in fixed[0]["detail"]
    )
    assert (
        "local-runtime check not executed; deterministic evidence only"
        in fixed[2]["detail"]
    )
    # A truly executed runtime check keeps passed.
    real = [
        {
            "id": "sandbox-probe",
            "layer": "runtime",
            "status": "passed",
            "detail": "runtime: ALL-AS-EXPECTED",
            "executed": True,
        },
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "passed",
            "detail": "local-runtime: pass",
            "executed": True,
        },
    ]
    fixed_real = acc.never_runtime_passed_on_deterministic(real)
    assert all(c["status"] == "passed" for c in fixed_real)


def test_classify_check_runtime_pass_requires_executed() -> None:
    row = acc.classify_check(
        check_id="sandbox-probe",
        layer="runtime",
        exit_code=0,
        scheduled=True,
        executed=False,
        detail="would pass without execution",
    )
    assert row["status"] == "pending"
    assert "runtime check not executed" in row["detail"]
    assert row["executed"] is False


def test_classify_check_local_runtime_pass_requires_executed() -> None:
    row = acc.classify_check(
        check_id="hook-trust-e2e",
        layer="local-runtime",
        exit_code=0,
        scheduled=True,
        executed=False,
        detail="would pass without execution",
    )
    assert row["status"] == "pending"
    assert "local-runtime check not executed" in row["detail"]
    assert row["executed"] is False


def test_receipt_bounding_truncates_and_redacts() -> None:
    long = "x" * 5000
    truncated = acc.bound_output(long)
    assert len(truncated) < len(long)
    assert "truncated" in truncated

    auth = "Authorization: Bearer SECRETTOKEN123\nProxy-Authorization: Basic abc==\n"
    redacted = acc.redact(auth)
    assert "SECRETTOKEN123" not in redacted
    assert "abc==" not in redacted
    assert "<redacted>" in redacted

    url = "https://user:pass@example.com/path"
    assert "user:pass" not in acc.redact(url)
    assert "<redacted>@" in acc.redact(url)

    receipt = acc.bound_receipt(
        {
            "status": "failed",
            "reasons": [auth],
            "checks": [
                {
                    "id": "x",
                    "layer": "deterministic",
                    "status": "failed",
                    "detail": long + "\nAuthorization: Bearer LEAK",
                }
            ]
            + [
                {
                    "id": f"pad-{i}",
                    "layer": "deterministic",
                    "status": "passed",
                    "detail": "ok",
                }
                for i in range(40)
            ],
        }
    )
    assert len(receipt["checks"]) <= acc.MAX_CHECKS
    assert receipt["checks_truncated"] is True
    assert receipt["checks_original_count"] == 41
    detail = receipt["checks"][0]["detail"]
    assert "LEAK" not in detail
    assert "truncated" in detail or len(detail) <= acc.OUTPUT_CAP + 80


def test_checks_truncated_absent_when_under_cap() -> None:
    receipt = acc.bound_receipt(
        {
            "status": "passed",
            "checks": [
                {
                    "id": "one",
                    "layer": "deterministic",
                    "status": "passed",
                    "detail": "ok",
                }
            ],
        }
    )
    assert "checks_truncated" not in receipt
    assert "checks_original_count" not in receipt


def test_verdict_failed_when_any_check_failed() -> None:
    checks = [
        {
            "id": "bun-codex-hook-trust",
            "layer": "deterministic",
            "status": "failed",
            "detail": "boom",
        }
    ]
    status, reasons = acc.verdict(blockers=[], checks=checks, offline=True)
    assert status == "failed"
    assert reasons == ["bun-codex-hook-trust"]


def test_offline_pass_with_pending_runtime_never_claims_runtime_safety() -> None:
    checks = [
        {
            "id": "bun-codex-hook-trust",
            "layer": "deterministic",
            "status": "passed",
            "detail": "deterministic: ok",
            "executed": True,
        },
        {
            "id": "digest-artifacts",
            "layer": "deterministic",
            "status": "passed",
            "detail": "deterministic: digests ok",
            "executed": True,
        },
        {
            "id": "installed-provider-e2e",
            "layer": "runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
        {
            "id": "sandbox-probe",
            "layer": "runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "pending",
            "detail": acc.HOOK_TRUST_E2E_ACTION,
            "executed": False,
        },
    ]
    status, _reasons = acc.verdict(blockers=[], checks=checks, offline=True)
    assert status == "passed"
    pending = acc.pending_for(checks, [], offline=True)
    assert pending
    assert {p["id"] for p in pending} >= {
        "installed-provider-e2e",
        "sandbox-probe",
        "hook-trust-e2e",
    }
    hook_pending = next(p for p in pending if p["id"] == "hook-trust-e2e")
    assert hook_pending["operator_action"] == acc.HOOK_TRUST_E2E_ACTION
    assert hook_pending["layer"] == "local-runtime"
    evidence = acc.evidence_for(checks, offline=True)
    assert any("do not prove runtime safety" in e for e in evidence)
    assert any("no runtime proof" in e for e in evidence)
    # Runtime / local-runtime rows must not flip to passed from offline evidence.
    assert all(
        c["status"] != "passed" or c["layer"] not in ("runtime", "local-runtime")
        for c in acc.never_runtime_passed_on_deterministic(checks)
    )


def test_ignores_worker_env_flags_claiming_isolation() -> None:
    probe = confined_probe(
        which={"bwrap": None},
        env={
            "ARGUS_IMAGE_DIGEST": DIGEST,
            "ARGUS_ASSUME_ISOLATED": "1",
            "ARGUS_BWRAP": "/usr/bin/bwrap",
            "CapEff": "0000000000000000",
        },
        files={"/proc/self/status": STATUS},
    )
    iso = acc.measure_isolation(probe)
    assert iso["bwrap"]["path"] is None
    assert "bwrap is not on PATH" in acc.isolation_blockers(iso)


def test_cli_digest_overrides_empty_env() -> None:
    probe = confined_probe(env={"ARGUS_IMAGE_DIGEST": None})
    iso = acc.measure_isolation(probe, image_digest=DIGEST)
    assert iso["imageDigest"] == DIGEST
    assert acc.isolation_blockers(iso) == []


# --- D1: observed agreement ---


def test_agreement_match_true_with_fixture_ts() -> None:
    agreement = acc.observe_preflight_agreement(text=TS_MATCHING)
    assert agreement["match"] is True
    assert agreement["missing"] == []
    assert agreement["expected_cap_eff"]["ts"] == acc.EXPECTED_CAP_EFF
    assert agreement["expected_cap_eff"]["python"] == acc.EXPECTED_CAP_EFF
    assert agreement["forbidden"]["ts"] == list(acc.FORBIDDEN)
    assert agreement["forbidden"]["python"] == list(acc.FORBIDDEN)
    assert all(agreement["rules_present"].values())
    assert agreement["ts_sha256"]


def test_agreement_match_false_wrong_cap_eff() -> None:
    agreement = acc.observe_preflight_agreement(text=TS_WRONG_CAP)
    assert agreement["match"] is False
    assert agreement["expected_cap_eff"]["ts"] == "ffffffffffffffff"
    assert agreement["expected_cap_eff"]["python"] == acc.EXPECTED_CAP_EFF


def test_agreement_match_false_missing_forbidden() -> None:
    agreement = acc.observe_preflight_agreement(text=TS_MISSING_FORBIDDEN)
    assert agreement["match"] is False
    assert "FORBIDDEN" in agreement["missing"]


def test_agreement_match_false_unreadable() -> None:
    agreement = acc.observe_preflight_agreement(
        Path("/nonexistent/installed-provider-preflight.ts")
    )
    assert agreement["match"] is False
    assert agreement["missing"]
    assert "read failed" in agreement["missing"][0]


def test_agreement_against_real_preflight_file() -> None:
    agreement = acc.observe_preflight_agreement(acc.PREFLIGHT_TS)
    assert agreement["match"] is True, agreement
    assert agreement["missing"] == []


# --- D2: image ref + digest provenance ---


def test_sandbox_probe_pending_without_image_ref() -> None:
    checks = acc.run_runtime(
        nanoclaw=Path("."),
        runner_root=None,
        image_ref=None,
        image_digest=DIGEST,
        schedule=True,
        docker_present=True,
    )
    probe = next(c for c in checks if c["id"] == "sandbox-probe")
    assert probe["status"] == "pending"
    assert probe["executed"] is False
    assert "--image" in probe["detail"]


def test_sandbox_probe_digest_mismatch_fails_without_running_probe(
    tmp_path: Path,
) -> None:
    image_ref = "argus-nanoclaw-agent:test"
    wrong = f"sha256:{'d' * 64}"
    inspect_out = f'["{image_ref}@sha256:{"a" * 64}"]\n'

    def fake_run(cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None):
        if cmd[:3] == ["docker", "image", "inspect"]:
            return 0, inspect_out
        # Probe must not be reached.
        raise AssertionError(f"unexpected command: {cmd}")

    with mock.patch.object(acc, "_run", side_effect=fake_run):
        row = acc.run_sandbox_probe(image_ref=image_ref, image_digest=wrong)
    assert row["status"] == "failed"
    assert row["executed"] is True
    assert "provenance mismatch" in row["detail"]
    assert wrong in row["detail"]


def test_sandbox_probe_inspect_failure_is_failed() -> None:
    def fake_run(cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None):
        if cmd[:3] == ["docker", "image", "inspect"]:
            return None, "docker not found"
        raise AssertionError(f"unexpected command: {cmd}")

    with mock.patch.object(acc, "_run", side_effect=fake_run):
        row = acc.run_sandbox_probe(
            image_ref="argus-nanoclaw-agent:test", image_digest=DIGEST
        )
    assert row["status"] == "failed"
    assert "docker image inspect could not run" in row["detail"]


# --- D3: missing pytest -> pending ---


def test_pytest_missing_is_pending() -> None:
    digests = {
        "profiles": {"apparmor": "sha256:aa", "seccomp": "sha256:bb"},
        "provider": {
            "sha256": None,
            "overlaySha256": None,
            "overlaySourceSha256": "sha256:cc",
        },
        "codexVersion": None,
        "image": None,
        "argusHead": None,
    }
    with (
        mock.patch.object(acc, "_pytest_importable", return_value=False),
        mock.patch.object(
            acc,
            "parse_provenance_hashes",
            return_value={
                "apparmor": "aa",
                "seccomp": "bb",
                "missing": [],
            },
        ),
        mock.patch.object(acc, "_run", return_value=(0, "ok")),
    ):
        checks = acc.run_deterministic(
            nanoclaw=Path("."),
            tools={"bun": None, "apparmor_parser": None, "jq": None},
            digests=digests,
            runner_root=None,
            agreement={
                "match": True,
                "missing": [],
                "rule_set": "installed-provider-preflight.ts",
                "ts_sha256": "sha256:" + "0" * 64,
                "expected_cap_eff": {
                    "ts": acc.EXPECTED_CAP_EFF,
                    "python": acc.EXPECTED_CAP_EFF,
                },
                "forbidden": {
                    "ts": list(acc.FORBIDDEN),
                    "python": list(acc.FORBIDDEN),
                },
                "rules_present": dict.fromkeys(acc.RULE_MARKERS, True),
            },
        )
    # Override profiles-match by ensuring digests align — may still fail on real files.
    # Focus on pytest row.
    pytest_row = next(c for c in checks if c["id"] == "pytest-patch-codex-hook-trust")
    assert pytest_row["status"] == "pending"
    assert pytest_row["executed"] is False
    assert "pytest is not importable" in pytest_row["detail"]
    assert "make codex-security-acceptance" in pytest_row["detail"]


# --- D4: runtime field null vs outcome ---


def test_runtime_outcome_null_when_not_executed() -> None:
    checks = [
        {
            "id": "sandbox-probe",
            "layer": "runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
        {
            "id": "installed-provider-e2e",
            "layer": "runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
    ]
    assert acc.runtime_outcome(checks, "sandbox-probe") is None
    assert acc.runtime_outcome(checks, "installed-provider-e2e") is None
    assert acc.runtime_outcome(checks, "hook-trust-e2e") is None


def test_runtime_outcome_object_when_executed() -> None:
    checks = [
        {
            "id": "sandbox-probe",
            "layer": "runtime",
            "status": "failed",
            "detail": "runtime: boom",
            "executed": True,
        },
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "passed",
            "detail": "local-runtime: pass",
            "executed": True,
        },
    ]
    out = acc.runtime_outcome(checks, "sandbox-probe")
    assert out == {"status": "failed", "detail": "runtime: boom"}
    hook = acc.runtime_outcome(checks, "hook-trust-e2e")
    assert hook == {"status": "passed", "detail": "local-runtime: pass"}


# --- D6: provider-source and profiles-match-provenance ---


def test_provider_source_pending_without_runner_root() -> None:
    digests = {
        "profiles": {
            "apparmor": acc.sha256_path(acc.SECURITY / "argus-codex-worker.apparmor"),
            "seccomp": acc.sha256_path(
                acc.SECURITY / "argus-codex-worker.seccomp.json"
            ),
        },
        "provider": {
            "sha256": None,
            "overlaySha256": None,
            "overlaySourceSha256": "sha256:cc",
        },
        "codexVersion": None,
        "image": None,
        "argusHead": None,
    }
    with mock.patch.object(acc, "_pytest_importable", return_value=False):
        checks = acc.run_deterministic(
            nanoclaw=Path("."),
            tools={"bun": None, "apparmor_parser": None, "jq": None},
            digests=digests,
            runner_root=None,
            agreement={"match": True, "missing": []},
        )
    row = next(c for c in checks if c["id"] == "provider-source")
    assert row["status"] == "pending"
    assert "--runner-root" in row["detail"]


def test_provider_source_pass_and_fail(tmp_path: Path) -> None:
    providers = tmp_path / "src" / "providers"
    providers.mkdir(parents=True)
    good = (
        "import x\nfrom './codex-hook-trust.js';\nawait establishCodexHookTrust(cfg);\n"
    )
    (providers / "codex-app-server.ts").write_text(good, encoding="utf-8")
    assert acc.provider_source_problems(good) == []

    bad = "spawn('--dangerously-bypass-hook-trust');\n"
    assert "contains --dangerously-bypass-hook-trust" in acc.provider_source_problems(
        bad
    )
    assert "does not import codex-hook-trust" in acc.provider_source_problems(bad)
    assert "does not call establishCodexHookTrust" in acc.provider_source_problems(bad)

    digests = {
        "profiles": {
            "apparmor": acc.sha256_path(acc.SECURITY / "argus-codex-worker.apparmor"),
            "seccomp": acc.sha256_path(
                acc.SECURITY / "argus-codex-worker.seccomp.json"
            ),
        },
        "provider": {
            "sha256": None,
            "overlaySha256": None,
            "overlaySourceSha256": "sha256:cc",
        },
        "codexVersion": None,
        "image": None,
        "argusHead": None,
    }
    with mock.patch.object(acc, "_pytest_importable", return_value=False):
        checks = acc.run_deterministic(
            nanoclaw=Path("."),
            tools={"bun": None, "apparmor_parser": None, "jq": None},
            digests=digests,
            runner_root=tmp_path,
            agreement={"match": True, "missing": []},
        )
    row = next(c for c in checks if c["id"] == "provider-source")
    assert row["status"] == "passed"
    assert "providerSourceProblems" in row["detail"]

    (providers / "codex-app-server.ts").write_text(bad, encoding="utf-8")
    with mock.patch.object(acc, "_pytest_importable", return_value=False):
        checks_fail = acc.run_deterministic(
            nanoclaw=Path("."),
            tools={"bun": None, "apparmor_parser": None, "jq": None},
            digests=digests,
            runner_root=tmp_path,
            agreement={"match": True, "missing": []},
        )
    row_fail = next(c for c in checks_fail if c["id"] == "provider-source")
    assert row_fail["status"] == "failed"


def test_profiles_match_provenance_pass() -> None:
    digests = {
        "profiles": {
            "apparmor": acc.sha256_path(acc.SECURITY / "argus-codex-worker.apparmor"),
            "seccomp": acc.sha256_path(
                acc.SECURITY / "argus-codex-worker.seccomp.json"
            ),
        },
        "provider": {
            "sha256": None,
            "overlaySha256": None,
            "overlaySourceSha256": "sha256:cc",
        },
        "codexVersion": None,
        "image": None,
        "argusHead": None,
    }
    with mock.patch.object(acc, "_pytest_importable", return_value=False):
        checks = acc.run_deterministic(
            nanoclaw=Path("."),
            tools={"bun": None, "apparmor_parser": None, "jq": None},
            digests=digests,
            runner_root=None,
            agreement={"match": True, "missing": []},
        )
    row = next(c for c in checks if c["id"] == "profiles-match-provenance")
    assert row["status"] == "passed", row["detail"]


def test_profiles_match_provenance_fail_on_mismatch() -> None:
    digests = {
        "profiles": {
            "apparmor": f"sha256:{'1' * 64}",
            "seccomp": f"sha256:{'2' * 64}",
        },
        "provider": {
            "sha256": None,
            "overlaySha256": None,
            "overlaySourceSha256": "sha256:cc",
        },
        "codexVersion": None,
        "image": None,
        "argusHead": None,
    }
    with mock.patch.object(acc, "_pytest_importable", return_value=False):
        checks = acc.run_deterministic(
            nanoclaw=Path("."),
            tools={"bun": None, "apparmor_parser": None, "jq": None},
            digests=digests,
            runner_root=None,
            agreement={"match": True, "missing": []},
        )
    row = next(c for c in checks if c["id"] == "profiles-match-provenance")
    assert row["status"] == "failed"
    assert "mismatch" in row["detail"]
    assert "apparmor" in row["detail"]
    assert "seccomp" in row["detail"]


def test_profiles_match_provenance_fail_unparseable() -> None:
    digests = {
        "profiles": {"apparmor": "sha256:aa", "seccomp": "sha256:bb"},
        "provider": {
            "sha256": None,
            "overlaySha256": None,
            "overlaySourceSha256": "sha256:cc",
        },
        "codexVersion": None,
        "image": None,
        "argusHead": None,
    }
    with (
        mock.patch.object(acc, "_pytest_importable", return_value=False),
        mock.patch.object(
            acc,
            "parse_provenance_hashes",
            return_value={
                "apparmor": None,
                "seccomp": None,
                "missing": ["Artifacts (sha256 at time of writing) section"],
            },
        ),
    ):
        checks = acc.run_deterministic(
            nanoclaw=Path("."),
            tools={"bun": None, "apparmor_parser": None, "jq": None},
            digests=digests,
            runner_root=None,
            agreement={"match": True, "missing": []},
        )
    row = next(c for c in checks if c["id"] == "profiles-match-provenance")
    assert row["status"] == "failed"
    assert "unparseable" in row["detail"]
    assert "Artifacts" in row["detail"]


def test_parse_provenance_hashes_from_real_file() -> None:
    text = (acc.SECURITY / "PROVENANCE.md").read_text(encoding="utf-8")
    parsed = acc.parse_provenance_hashes(text)
    assert parsed["missing"] == []
    assert parsed["apparmor"] and len(parsed["apparmor"]) == 64
    assert parsed["seccomp"] and len(parsed["seccomp"]) == 64


# --- R1: hook-trust-e2e local-runtime ---


def test_hook_trust_e2e_pass_deny_outcome() -> None:
    payload = {
        "okTxt": True,
        "negativeMarker": False,
        "trustBefore": ["untrusted"],
        "codexVersion": "codex-cli 0.162.1",
    }
    row = acc.classify_hook_trust_e2e(exit_code=0, text=json.dumps(payload))
    assert row["id"] == "hook-trust-e2e"
    assert row["layer"] == "local-runtime"
    assert row["status"] == "passed"
    assert row["executed"] is True
    assert "okTxt" in row["detail"]


def test_hook_trust_e2e_negative_marker_fails() -> None:
    payload = {"okTxt": True, "negativeMarker": True}
    row = acc.classify_hook_trust_e2e(exit_code=1, text=json.dumps(payload))
    assert row["status"] == "failed"
    assert row["executed"] is True
    assert "negativeMarker true: the guard did not deny" in row["detail"]


def test_hook_trust_e2e_ok_txt_false_fails() -> None:
    payload = {"okTxt": False, "negativeMarker": False}
    row = acc.classify_hook_trust_e2e(exit_code=1, text=json.dumps(payload))
    assert row["status"] == "failed"
    assert "okTxt false: the permitted command did not run" in row["detail"]


def test_hook_trust_e2e_nonzero_exit_fails() -> None:
    row = acc.classify_hook_trust_e2e(exit_code=1, text="not json at all")
    assert row["status"] == "failed"
    assert row["executed"] is True
    assert "could not parse JSON stdout" in row["detail"] or "exit 1" in row["detail"]


def test_hook_trust_e2e_pending_when_offline_or_tools_missing() -> None:
    offline = acc.run_hook_trust_e2e(
        nanoclaw=Path("."),
        schedule=False,
        tools={"codex": "codex-cli 0.162.1", "bun": "1.2.0"},
    )
    assert offline["status"] == "pending"
    assert offline["executed"] is False
    assert offline["detail"] == acc.HOOK_TRUST_E2E_ACTION

    no_codex = acc.run_hook_trust_e2e(
        nanoclaw=Path("."),
        schedule=True,
        tools={"codex": None, "bun": "1.2.0"},
    )
    assert no_codex["status"] == "pending"
    assert no_codex["executed"] is False
    assert no_codex["detail"] == acc.HOOK_TRUST_E2E_ACTION

    no_bun = acc.run_hook_trust_e2e(
        nanoclaw=Path("."),
        schedule=True,
        tools={"codex": "codex-cli 0.162.1", "bun": None},
    )
    assert no_bun["status"] == "pending"
    assert no_bun["detail"] == acc.HOOK_TRUST_E2E_ACTION

    checks = [offline, no_codex]
    pending = acc.pending_for(checks, [], offline=True)
    hook = next(p for p in pending if p["id"] == "hook-trust-e2e")
    assert hook["operator_action"] == acc.HOOK_TRUST_E2E_ACTION
    assert hook["layer"] == "local-runtime"


def test_local_runtime_passed_without_executed_forced_pending() -> None:
    sneaky = [
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "passed",
            "detail": "fake",
            "executed": False,
        }
    ]
    fixed = acc.never_runtime_passed_on_deterministic(sneaky)
    assert fixed[0]["status"] == "pending"
    assert fixed[0]["executed"] is False


def test_receipt_hook_trust_e2e_null_vs_outcome() -> None:
    pending_checks = [
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "pending",
            "detail": acc.HOOK_TRUST_E2E_ACTION,
            "executed": False,
        },
        {
            "id": "sandbox-probe",
            "layer": "runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
        {
            "id": "installed-provider-e2e",
            "layer": "runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
    ]
    receipt = acc.build_receipt(
        status="passed",
        reasons=[],
        isolation={"uid": 1000},
        agreement={"match": True},
        image=None,
        image_ref=None,
        provider={},
        profiles={},
        checks=pending_checks,
        pending=acc.pending_for(pending_checks, [], offline=True),
        evidence=acc.evidence_for(pending_checks, offline=True),
        tools={"codex": None, "bun": None, "docker": None, "apparmor_parser": None},
        argus={"head": None, "dirty": None},
        offline=True,
    )
    assert receipt["runtime"]["hookTrustE2e"] is None
    assert receipt["runtime"]["sandboxProbe"] is None
    assert receipt["runtime"]["installedProviderE2e"] is None

    ran = [
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "passed",
            "detail": "local-runtime: pass",
            "executed": True,
        },
        {
            "id": "sandbox-probe",
            "layer": "runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
        {
            "id": "installed-provider-e2e",
            "layer": "runtime",
            "status": "pending",
            "detail": "not scheduled",
            "executed": False,
        },
    ]
    receipt_ran = acc.build_receipt(
        status="blocked",
        reasons=["docker is not on PATH"],
        isolation={"uid": 1000},
        agreement={"match": True},
        image=None,
        image_ref=None,
        provider={},
        profiles={},
        checks=ran,
        pending=acc.pending_for(ran, ["docker is not on PATH"], offline=False),
        evidence=acc.evidence_for(ran, offline=False),
        tools={
            "codex": "codex-cli 0.162.1",
            "bun": "1.2.0",
            "docker": None,
            "apparmor_parser": None,
        },
        argus={"head": None, "dirty": None},
        offline=False,
    )
    assert receipt_ran["runtime"]["hookTrustE2e"] == {
        "status": "passed",
        "detail": "local-runtime: pass",
    }
    assert any(
        "does not prove the installed provider" in e for e in receipt_ran["evidence"]
    )
    assert any(
        "does not prove the sandbox profile" in e for e in receipt_ran["evidence"]
    )
    assert "hook-trust-e2e" not in {p["id"] for p in receipt_ran["pending"]}


def test_failed_local_runtime_is_failed_verdict() -> None:
    checks = [
        {
            "id": "hook-trust-e2e",
            "layer": "local-runtime",
            "status": "failed",
            "detail": "negativeMarker true: the guard did not deny",
            "executed": True,
        }
    ]
    status, reasons = acc.verdict(
        blockers=["docker is not on PATH"],
        checks=checks,
        offline=False,
    )
    assert status == "failed"
    assert reasons == ["hook-trust-e2e"]
