#!/usr/bin/env python3
"""Unified Codex provider security acceptance (sandbox profile + trusted hook).

    acceptance.py [--runner-root DIR] [--image REF] [--image-digest SHA]
                  [--out FILE] [--offline] [--repo DIR]
    acceptance.py --credential-isolation [credential_isolation.py options]

The first form measures isolation from /proc and PATH, runs the existing
deterministic suites, and (when the measured environment can prove the runtime boundary) the live probes.
Never takes an isolation fact from an environment flag; only ARGUS_IMAGE_DIGEST
(or --image-digest) is provenance. The second form (opt-in) runs only the
credential-proxy isolation checks of `credential_isolation.py`. Exit: 0 passed,
1 failed, 2 usage, 3 blocked.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

EXIT_PASSED, EXIT_FAILED, EXIT_USAGE, EXIT_BLOCKED = 0, 1, 2, 3
EXPECTED_CAP_EFF = "0000000000000000"
FORBIDDEN = ["--dangerously-bypass-hook-trust", "bypass_hook_trust"]
TRUST_IMPORT = "from './codex-hook-trust.js';"
LIVE_RUNTIME = "/app"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
OUTPUT_CAP = 4096
MAX_CHECKS = 32
RULE_MARKERS = ("bwrap", "CapEff", "NoNewPrivs", "seccomp", "imageDigest", "uid")
SECURITY = Path(__file__).resolve().parent
DEFAULT_REPO = SECURITY.parent.parent.parent
NANOCLAW = DEFAULT_REPO / "integrations" / "nanoclaw"
PREFLIGHT_TS = NANOCLAW / "tests" / "e2e" / "installed-provider-preflight.ts"
SECRETS = [
    (re.compile(r"/mcp/[A-Za-z0-9_-]+"), "/mcp/<redacted>"),
    (re.compile(r"//[^/@\s]+@"), "//<redacted>@"),
    (
        re.compile(r"(?i)(proxy-authorization|authorization): *\S+ +[^\s\\'\"]+"),
        r"\1: <redacted>",
    ),
]

HOOK_TRUST_E2E_ACTION = (
    "install codex and bun on PATH, then run without --offline "
    "(make codex-security-acceptance, or from integrations/nanoclaw: "
    "bun tests/e2e/codex-hook-trust-e2e.ts)"
)

PENDING_RUNTIME = [
    {
        "id": "sandbox-probe",
        "layer": "runtime",
        "check": "scripts/probe.sh inside a disposable container with AppArmor v2 + seccomp",
        "operator_action": (
            "as root, install/load AppArmor profile v2 (RUNBOOK step 1), then run "
            "make codex-security-acceptance with docker available, --image <REF> "
            "(e.g. argus-nanoclaw-agent:tag) and --image-digest sha256:<64 hex> whose "
            "RepoDigests contain that digest (or follow RUNBOOK steps 2-3)"
        ),
    },
    {
        "id": "installed-provider-e2e",
        "layer": "runtime",
        "check": "tests/e2e/installed-provider-e2e.ts against an installed runner root",
        "operator_action": (
            "on a node that provides the codex-bwrap profile (bwrap on PATH, CapEff 0, "
            "NoNewPrivs 1, Seccomp 2), pass --runner-root <installed>/container/agent-runner "
            "and --image-digest sha256:<64 hex> (never the live /app)"
        ),
    },
    {
        "id": "hook-trust-e2e",
        "layer": "local-runtime",
        "check": (
            "bun tests/e2e/codex-hook-trust-e2e.ts against a real codex app-server "
            "(worktree overlay + mock provider)"
        ),
        "operator_action": HOOK_TRUST_E2E_ACTION,
    },
]


class Probe:
    """Filesystem / PATH / command observations; injectable for tests."""

    def read_file(self, path: str) -> str | None:  # pragma: no cover - protocol
        raise NotImplementedError

    def which(self, name: str) -> str | None:  # pragma: no cover - protocol
        raise NotImplementedError

    def run(
        self, file: str, args: list[str]
    ) -> str | None:  # pragma: no cover - protocol
        raise NotImplementedError

    @property
    def env(self) -> Mapping[str, str | None]:  # pragma: no cover - protocol
        raise NotImplementedError


class RealProbe(Probe):
    def read_file(self, path: str) -> str | None:
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def which(self, name: str) -> str | None:
        return shutil.which(name)

    def run(self, file: str, args: list[str]) -> str | None:
        try:
            # Absolute path from which(); argv is ours — not shell-interpolated.
            out = subprocess.run(  # noqa: S603
                [file, *args], capture_output=True, text=True, check=False
            )
        except OSError:
            return None
        if out.returncode != 0:
            return None
        return (out.stdout or "") + (out.stderr or "")

    @property
    def env(self) -> Mapping[str, str | None]:
        return os.environ


def status_field(status: str | None, name: str) -> str | None:
    if status is None:
        return None
    m = re.search(rf"^{re.escape(name)}:\s*(\S+)", status, re.MULTILINE)
    return m.group(1) if m else None


def parse_int(value: str | None) -> int | None:
    return int(value) if value is not None and value.isdigit() else None


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha256_path(path: Path) -> str | None:
    try:
        return sha256_bytes(path.read_bytes())
    except OSError:
        return None


def redact(text: str) -> str:
    for pattern, repl in SECRETS:
        text = pattern.sub(repl, text)
    return text


def bound_output(text: str, limit: int = OUTPUT_CAP) -> str:
    text = redact(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… truncated ({len(text)} bytes total)"


def measure_isolation(
    probe: Probe, *, image_digest: str | None = None
) -> dict[str, Any]:
    """Read isolation from /proc and PATH only; digest is provenance, not isolation."""
    status = probe.read_file("/proc/self/status")
    digest = (image_digest if image_digest is not None else None) or (
        (probe.env.get("ARGUS_IMAGE_DIGEST") or "").strip() or None
    )
    bwrap_path = probe.which("bwrap")
    bwrap_version = None
    if bwrap_path:
        raw = probe.run(bwrap_path, ["--version"])
        bwrap_version = raw.strip().splitlines()[0] if raw else None
    apparmor = probe.read_file("/proc/self/attr/current")
    if apparmor is not None:
        apparmor = apparmor.replace("\0", "").strip() or None
    return {
        "imageDigest": digest,
        "uid": parse_int(status_field(status, "Uid")),
        "capEff": status_field(status, "CapEff"),
        "noNewPrivs": parse_int(status_field(status, "NoNewPrivs")),
        "seccomp": parse_int(status_field(status, "Seccomp")),
        "apparmor": apparmor,
        "bwrap": {"path": bwrap_path, "version": bwrap_version},
    }


def isolation_blockers(iso: dict[str, Any]) -> list[str]:
    """Same rule set as installed-provider-preflight.ts (observed via agreement)."""
    blockers: list[str] = []
    if not iso["bwrap"]["path"]:
        blockers.append("bwrap is not on PATH")
    if iso["capEff"] != EXPECTED_CAP_EFF:
        cap = iso["capEff"] if iso["capEff"] is not None else "unknown"
        blockers.append(f"CapEff is {cap}, expected {EXPECTED_CAP_EFF}")
    if iso["noNewPrivs"] != 1:
        blockers.append(
            f"NoNewPrivs is {iso['noNewPrivs'] if iso['noNewPrivs'] is not None else 'unknown'}, "
            "not 1"
        )
    if iso["seccomp"] != 2:
        blockers.append(
            f"no seccomp filter (Seccomp "
            f"{iso['seccomp'] if iso['seccomp'] is not None else 'unknown'})"
        )
    digest = iso["imageDigest"]
    if not digest or not DIGEST_RE.match(digest):
        blockers.append(
            "image digest unknown (ARGUS_IMAGE_DIGEST must be sha256:<64 hex>)"
        )
    if iso["uid"] is None:
        blockers.append("uid unknown")
    elif iso["uid"] == 0:
        blockers.append("running as uid 0")
    return blockers


def tool_blockers(probe: Probe) -> list[str]:
    """Extra tools the unified runner needs before scheduling live probes."""
    blockers: list[str] = []
    if not probe.which("docker"):
        blockers.append("docker is not on PATH")
    if not probe.which("apparmor_parser"):
        blockers.append("apparmor_parser is not on PATH")
    return blockers


def blocking_reasons(iso: dict[str, Any], probe: Probe) -> list[str]:
    """Every reason a live (non-offline) run must stop before model work."""
    return isolation_blockers(iso) + tool_blockers(probe)


def live_runtime_refused(runner_root: str | Path | None) -> str | None:
    """Usage refusal when --runner-root is the live /app (same as preflight)."""
    if runner_root is None:
        return None
    root = Path(runner_root).resolve()
    parts = root.parts
    if parts[:2] == ("/", "app") or str(root) == LIVE_RUNTIME:
        return f"{root}: not an installed runner root (never the live /app)"
    return None


def provider_paths(runner_root: Path) -> dict[str, Path]:
    providers = runner_root / "src" / "providers"
    return {
        "provider": providers / "codex-app-server.ts",
        "overlay": providers / "codex-hook-trust.ts",
    }


def provider_source_problems(text: str) -> list[str]:
    """Same rule as installed-provider-preflight.ts providerSourceProblems."""
    problems = [f"contains {s}" for s in FORBIDDEN if s in text]
    if TRUST_IMPORT not in text:
        problems.append("does not import codex-hook-trust")
    if "await establishCodexHookTrust(" not in text:
        problems.append("does not call establishCodexHookTrust")
    return problems


def parse_preflight_ts(text: str) -> dict[str, Any]:
    """Extract EXPECTED_CAP_EFF, isolationBlockers markers, and FORBIDDEN by regex."""
    missing: list[str] = []
    cap_m = re.search(r'export\s+const\s+EXPECTED_CAP_EFF\s*=\s*"([0-9a-fA-F]+)"', text)
    ts_cap = cap_m.group(1) if cap_m else None
    if ts_cap is None:
        missing.append("EXPECTED_CAP_EFF")

    blockers_m = re.search(
        r"export\s+function\s+isolationBlockers\s*\([^)]*\)[^{]*\{(.*?)^\}",
        text,
        re.MULTILINE | re.DOTALL,
    )
    blockers_body = blockers_m.group(1) if blockers_m else None
    if blockers_body is None:
        missing.append("isolationBlockers")
        rules_present = dict.fromkeys(RULE_MARKERS, False)
    else:
        rules_present = {
            "bwrap": "bwrap" in blockers_body,
            "CapEff": "CapEff" in blockers_body or "capEff" in blockers_body,
            "NoNewPrivs": "NoNewPrivs" in blockers_body
            or "noNewPrivs" in blockers_body,
            "seccomp": "seccomp" in blockers_body or "Seccomp" in blockers_body,
            "imageDigest": "imageDigest" in blockers_body,
            "uid": re.search(r"\buid\b", blockers_body) is not None,
        }
        for key, present in rules_present.items():
            if not present:
                missing.append(f"isolationBlockers:{key}")

    forb_m = re.search(
        r"export\s+const\s+FORBIDDEN\s*=\s*\[(.*?)]\s*as\s+const", text, re.DOTALL
    )
    if forb_m is None:
        missing.append("FORBIDDEN")
        ts_forbidden: list[str] | None = None
    else:
        ts_forbidden = re.findall(r'"([^"]+)"', forb_m.group(1))
        if not ts_forbidden:
            missing.append("FORBIDDEN")
            ts_forbidden = None

    return {
        "expected_cap_eff": ts_cap,
        "forbidden": ts_forbidden,
        "rules_present": rules_present,
        "missing": missing,
    }


def observe_preflight_agreement(
    ts_path: Path | None = None, *, text: str | None = None
) -> dict[str, Any]:
    """Compare Python constants with the TypeScript preflight source (observed)."""
    path = ts_path if ts_path is not None else PREFLIGHT_TS
    ts_sha: str | None = None
    if text is None:
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
            ts_sha = sha256_bytes(raw)
        except OSError as exc:
            return {
                "rule_set": "installed-provider-preflight.ts",
                "ts_sha256": None,
                "expected_cap_eff": {"ts": None, "python": EXPECTED_CAP_EFF},
                "forbidden": {"ts": [], "python": list(FORBIDDEN)},
                "rules_present": dict.fromkeys(RULE_MARKERS, False),
                "missing": [f"read failed: {exc}"],
                "match": False,
            }
    else:
        ts_sha = sha256_bytes(text.encode("utf-8"))

    parsed = parse_preflight_ts(text)
    ts_cap = parsed["expected_cap_eff"]
    ts_forb = parsed["forbidden"]
    py_forb = list(FORBIDDEN)
    cap_ok = ts_cap == EXPECTED_CAP_EFF
    forb_ok = ts_forb is not None and ts_forb == py_forb
    rules_ok = bool(parsed["rules_present"]) and all(parsed["rules_present"].values())
    match = not parsed["missing"] and cap_ok and forb_ok and rules_ok
    return {
        "rule_set": "installed-provider-preflight.ts",
        "ts_sha256": ts_sha,
        "expected_cap_eff": {"ts": ts_cap, "python": EXPECTED_CAP_EFF},
        "forbidden": {
            "ts": list(ts_forb) if ts_forb is not None else [],
            "python": py_forb,
        },
        "rules_present": parsed["rules_present"],
        "missing": list(parsed["missing"]),
        "match": match,
    }


def parse_provenance_hashes(text: str) -> dict[str, Any]:
    """Parse the two artifact bullet hashes under ## Artifacts (sha256 at time of writing)."""
    section_m = re.search(
        r"## Artifacts \(sha256 at time of writing\)\s*(.*?)(?:\n## |\Z)",
        text,
        re.DOTALL,
    )
    if section_m is None:
        return {
            "apparmor": None,
            "seccomp": None,
            "missing": ["Artifacts (sha256 at time of writing) section"],
        }
    section = section_m.group(1)
    app_m = re.search(r"`argus-codex-worker\.apparmor`\s*—\s*`([0-9a-f]{64})`", section)
    sec_m = re.search(
        r"`argus-codex-worker\.seccomp\.json`\s*—\s*`([0-9a-f]{64})`", section
    )
    missing: list[str] = []
    if app_m is None:
        missing.append("argus-codex-worker.apparmor hash")
    if sec_m is None:
        missing.append("argus-codex-worker.seccomp.json hash")
    return {
        "apparmor": app_m.group(1) if app_m else None,
        "seccomp": sec_m.group(1) if sec_m else None,
        "missing": missing,
    }


def classify_check(
    *,
    check_id: str,
    layer: str,
    exit_code: int | None,
    scheduled: bool,
    detail: str = "",
    executed: bool = True,
) -> dict[str, Any]:
    """Map a subprocess outcome to a receipt check entry."""
    if not scheduled:
        return {
            "id": check_id,
            "layer": layer,
            "status": "pending",
            "detail": bound_output(detail) if detail else "not scheduled",
            "executed": False,
        }
    if exit_code is None:
        status = "failed"
        text = detail or "command could not run"
    elif exit_code == 0:
        status = "passed"
        text = detail or "ok"
    else:
        status = "failed"
        text = detail or f"exit {exit_code}"
    if layer in ("runtime", "local-runtime") and status == "passed" and not executed:
        status = "pending"
        text = (
            "runtime check not executed; deterministic evidence only"
            if layer == "runtime"
            else "local-runtime check not executed; deterministic evidence only"
        )
    return {
        "id": check_id,
        "layer": layer,
        "status": status,
        "detail": bound_output(text),
        "executed": executed,
    }


def never_runtime_passed_on_deterministic(
    checks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Force runtime/local-runtime rows that did not actually run to pending, never passed."""
    out = []
    for c in checks:
        row = dict(c)
        layer = row.get("layer")
        if (
            layer in ("runtime", "local-runtime")
            and row.get("status") == "passed"
            and not row.get("executed", False)
        ):
            row["status"] = "pending"
            row["detail"] = bound_output(
                "runtime check not executed; deterministic evidence only"
                if layer == "runtime"
                else "local-runtime check not executed; deterministic evidence only"
            )
            row["executed"] = False
        out.append(row)
    return out


def verdict(
    *,
    blockers: list[str],
    checks: list[dict[str, Any]],
    offline: bool,
) -> tuple[str, list[str]]:
    """Map blockers + checks to passed|failed|blocked. Offline may pass with pending.

    A failed runtime or local-runtime check is ``failed`` (takes precedence over
    blocked), matching the receipt contract for denial / probe failures.
    """
    failed = [c["id"] for c in checks if c.get("status") == "failed"]
    if failed:
        return "failed", failed
    if blockers and not offline:
        return "blocked", list(blockers)
    return "passed", []


def bound_receipt(
    receipt: dict[str, Any], *, max_checks: int = MAX_CHECKS
) -> dict[str, Any]:
    """Cap check count and truncate per-check detail; never embed a full log."""
    out = dict(receipt)
    original = list(out.get("checks") or [])
    original_count = len(original)
    checks = original[:max_checks]
    trimmed = []
    for c in checks:
        row = dict(c)
        if "detail" in row and isinstance(row["detail"], str):
            row["detail"] = bound_output(row["detail"])
        trimmed.append(row)
    out["checks"] = trimmed
    if original_count > max_checks:
        out["checks_truncated"] = True
        out["checks_original_count"] = original_count
    if "reasons" in out and isinstance(out["reasons"], list):
        out["reasons"] = [bound_output(str(r), 512) for r in out["reasons"]]
    return out


def runtime_outcome(
    checks: list[dict[str, Any]], check_id: str
) -> dict[str, Any] | None:
    """Per live check: null when not executed, else {status, detail}."""
    for c in checks:
        if c.get("id") != check_id:
            continue
        if not c.get("executed"):
            return None
        return {
            "status": c.get("status"),
            "detail": bound_output(str(c.get("detail") or ""), 512),
        }
    return None


def parse_hook_trust_e2e_json(text: str) -> dict[str, Any] | None:
    """Extract the JSON object printed by codex-hook-trust-e2e.ts from captured output."""
    text = text.strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def classify_hook_trust_e2e(
    *,
    exit_code: int | None,
    text: str,
) -> dict[str, Any]:
    """Require exit 0 and okTxt true / negativeMarker false from the e2e JSON."""
    parsed = parse_hook_trust_e2e_json(text)
    observed = ""
    if parsed is not None:
        observed = (
            f"okTxt={parsed.get('okTxt')!r} "
            f"negativeMarker={parsed.get('negativeMarker')!r}"
        )
    ok = parsed.get("okTxt") if parsed is not None else None
    neg = parsed.get("negativeMarker") if parsed is not None else None

    if exit_code == 0 and ok is True and neg is False:
        detail = f"local-runtime: pass; {observed}"
        if parsed is not None:
            extras = {
                k: parsed.get(k)
                for k in ("trustBefore", "codexVersion", "okTxt", "negativeMarker")
                if k in parsed
            }
            detail = f"local-runtime: pass; {json.dumps(extras, sort_keys=True)}"
        return classify_check(
            check_id="hook-trust-e2e",
            layer="local-runtime",
            exit_code=0,
            scheduled=True,
            executed=True,
            detail=detail,
        )

    reasons: list[str] = []
    if neg is True:
        reasons.append("negativeMarker true: the guard did not deny")
    if ok is False:
        reasons.append("okTxt false: the permitted command did not run")
    if parsed is None:
        reasons.append("could not parse JSON stdout")
    elif (ok is not True or neg is not False) and not reasons:
        reasons.append(f"unexpected outcome okTxt={ok!r} negativeMarker={neg!r}")
    if exit_code is None:
        reasons.append("command could not run")
    elif exit_code != 0:
        reasons.append(f"exit {exit_code}")

    detail = "local-runtime: " + "; ".join(reasons)
    if observed:
        detail = f"{detail}; {observed}"
    snippet = bound_output(text, 512)
    if snippet.strip():
        detail = f"{detail}; {snippet}"
    return classify_check(
        check_id="hook-trust-e2e",
        layer="local-runtime",
        exit_code=1,
        scheduled=True,
        executed=True,
        detail=detail,
    )


def measure_runtime_tools(probe: Probe) -> dict[str, Any]:
    def version(name: str, args: list[str]) -> str | None:
        path = probe.which(name)
        if not path:
            return None
        raw = probe.run(path, args)
        if not raw:
            return path
        line = raw.strip().splitlines()[0] if raw.strip() else path
        return line

    docker_path = probe.which("docker")
    docker_security = None
    if docker_path:
        raw = probe.run(docker_path, ["info", "--format", "{{json .SecurityOptions}}"])
        docker_security = raw.strip() if raw else None
    return {
        "codex": version("codex", ["--version"]),
        "bun": version("bun", ["--version"]),
        "docker": {"path": docker_path, "securityOptions": docker_security},
        "apparmor_parser": probe.which("apparmor_parser"),
        "python3": sys.executable,
        "jq": probe.which("jq"),
    }


def git_head(repo: Path) -> dict[str, Any]:
    head = None
    dirty = None
    git = shutil.which("git")
    if not git:
        return {"head": head, "dirty": dirty}
    try:
        h = subprocess.run(  # noqa: S603 — fixed git argv, path from which()
            [git, "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        if h.returncode == 0:
            head = h.stdout.strip()
        s = subprocess.run(  # noqa: S603 — fixed git argv, path from which()
            [git, "status", "--porcelain"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        if s.returncode == 0:
            dirty = bool(s.stdout.strip())
    except OSError:
        pass
    return {"head": head, "dirty": dirty}


def artifact_digests(
    *,
    repo: Path,
    runner_root: Path | None,
    codex_version: str | None,
    image: str | None,
) -> dict[str, Any]:
    profiles = {
        "apparmor": sha256_path(SECURITY / "argus-codex-worker.apparmor"),
        "seccomp": sha256_path(SECURITY / "argus-codex-worker.seccomp.json"),
    }
    provider: dict[str, Any] = {
        "path": None,
        "sha256": None,
        "overlaySha256": None,
        "overlaySourceSha256": sha256_path(
            NANOCLAW / "overlays" / "codex-hook-trust.ts"
        ),
    }
    if runner_root is not None:
        paths = provider_paths(runner_root)
        # Receipt holds no absolute paths outside the repo except the given runner root.
        provider["path"] = str(paths["provider"])
        provider["sha256"] = sha256_path(paths["provider"])
        provider["overlaySha256"] = sha256_path(paths["overlay"])
    return {
        "provider": provider,
        "profiles": profiles,
        "image": image,
        "codexVersion": codex_version,
        "argusHead": git_head(repo).get("head"),
    }


def _run(
    cmd: list[str], *, cwd: Path, env: dict[str, str] | None = None
) -> tuple[int | None, str]:
    if not shutil.which(cmd[0]) and not Path(cmd[0]).exists():
        return None, f"{cmd[0]} not found"
    try:
        # cmd is built from fixed literals + resolved tool paths; never a shell string.
        out = subprocess.run(  # noqa: S603
            cmd, cwd=cwd, capture_output=True, text=True, check=False, env=env
        )
    except OSError as exc:
        return None, str(exc)
    text = (out.stdout or "") + (out.stderr or "")
    return out.returncode, text


def _pytest_importable() -> bool:
    code, _text = _run([sys.executable, "-c", "import pytest"], cwd=Path.cwd())
    return code == 0


def run_deterministic(
    *,
    nanoclaw: Path,
    tools: dict[str, Any],
    digests: dict[str, Any],
    runner_root: Path | None = None,
    agreement: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    if agreement is not None:
        missing = agreement.get("missing") or []
        detail = json.dumps(agreement, sort_keys=True)
        if not agreement.get("match"):
            reason = (
                f"isolation rule agreement mismatch; missing={missing}"
                if missing
                else "isolation rule agreement mismatch"
            )
            detail = f"deterministic: {reason}; {detail}"
        else:
            detail = f"deterministic: {detail}"
        checks.append(
            classify_check(
                check_id="isolation-rule-agreement",
                layer="deterministic",
                exit_code=0 if agreement.get("match") else 1,
                scheduled=True,
                executed=True,
                detail=detail,
            )
        )

    bun = tools.get("bun")
    if bun:
        for check_id, suite in (
            ("bun-codex-hook-trust", "overlays/codex-hook-trust.test.ts"),
            (
                "bun-installed-provider-preflight",
                "tests/e2e/installed-provider-preflight.test.ts",
            ),
        ):
            code, text = _run(["bun", "test", suite], cwd=nanoclaw)
            checks.append(
                classify_check(
                    check_id=check_id,
                    layer="deterministic",
                    exit_code=code,
                    scheduled=True,
                    executed=True,
                    detail=f"deterministic: {text}",
                )
            )
    else:
        checks.extend(
            classify_check(
                check_id=check_id,
                layer="deterministic",
                exit_code=None,
                scheduled=False,
                executed=False,
                detail="bun not on PATH; install bun to run this suite",
            )
            for check_id in (
                "bun-codex-hook-trust",
                "bun-installed-provider-preflight",
            )
        )

    if not _pytest_importable():
        checks.append(
            classify_check(
                check_id="pytest-patch-codex-hook-trust",
                layer="deterministic",
                exit_code=None,
                scheduled=False,
                executed=False,
                detail=(
                    f"pytest is not importable with {sys.executable}; run via "
                    "`make codex-security-acceptance` (uv) or install the dev group"
                ),
            )
        )
    else:
        code, text = _run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "tests/test_patch_codex_hook_trust.py",
            ],
            cwd=nanoclaw,
        )
        checks.append(
            classify_check(
                check_id="pytest-patch-codex-hook-trust",
                layer="deterministic",
                exit_code=code,
                scheduled=True,
                executed=True,
                detail=f"deterministic: {text}",
            )
        )

    if tools.get("apparmor_parser") and tools.get("jq"):
        code, text = _run(
            ["bash", str(SECURITY / "scripts" / "validate-offline.sh")], cwd=SECURITY
        )
        checks.append(
            classify_check(
                check_id="validate-offline",
                layer="deterministic",
                exit_code=code,
                scheduled=True,
                executed=True,
                detail=f"deterministic: {text}",
            )
        )
    else:
        checks.append(
            classify_check(
                check_id="validate-offline",
                layer="deterministic",
                exit_code=None,
                scheduled=False,
                executed=False,
                detail=(
                    "apparmor_parser and jq required; install them to run "
                    "security/scripts/validate-offline.sh"
                ),
            )
        )

    missing = [
        k
        for k, v in (
            ("profiles.apparmor", digests["profiles"]["apparmor"]),
            ("profiles.seccomp", digests["profiles"]["seccomp"]),
            ("overlaySource", digests["provider"]["overlaySourceSha256"]),
        )
        if not v
    ]
    detail = json.dumps(
        {
            "profiles": digests["profiles"],
            "overlaySourceSha256": digests["provider"]["overlaySourceSha256"],
            "provider": {
                "sha256": digests["provider"]["sha256"],
                "overlaySha256": digests["provider"]["overlaySha256"],
            },
            "codexVersion": digests["codexVersion"],
            "image": digests["image"],
            "argusHead": digests["argusHead"],
        },
        sort_keys=True,
    )
    checks.append(
        classify_check(
            check_id="digest-artifacts",
            layer="deterministic",
            exit_code=0 if not missing else 1,
            scheduled=True,
            executed=True,
            detail=f"deterministic: digests computed; missing={missing or []}; {detail}",
        )
    )

    # provider-source: deterministic no-bypass evidence (providerSourceProblems).
    if runner_root is not None:
        provider = provider_paths(runner_root)["provider"]
        try:
            src = provider.read_text(encoding="utf-8")
        except OSError as exc:
            checks.append(
                classify_check(
                    check_id="provider-source",
                    layer="deterministic",
                    exit_code=1,
                    scheduled=True,
                    executed=True,
                    detail=f"deterministic: providerSourceProblems; could not read: {exc}",
                )
            )
        else:
            problems = provider_source_problems(src)
            checks.append(
                classify_check(
                    check_id="provider-source",
                    layer="deterministic",
                    exit_code=0 if not problems else 1,
                    scheduled=True,
                    executed=True,
                    detail=(
                        "deterministic: providerSourceProblems; "
                        f"problems={problems or []}"
                    ),
                )
            )
    else:
        checks.append(
            classify_check(
                check_id="provider-source",
                layer="deterministic",
                exit_code=None,
                scheduled=False,
                executed=False,
                detail=(
                    "pass --runner-root <installed>/container/agent-runner to check "
                    "provider source (providerSourceProblems)"
                ),
            )
        )

    # profiles-match-provenance: digest-pinned receipts for the actual profile.
    prov_path = SECURITY / "PROVENANCE.md"
    try:
        prov_text = prov_path.read_text(encoding="utf-8")
    except OSError as exc:
        checks.append(
            classify_check(
                check_id="profiles-match-provenance",
                layer="deterministic",
                exit_code=1,
                scheduled=True,
                executed=True,
                detail=f"deterministic: could not read PROVENANCE.md: {exc}",
            )
        )
    else:
        parsed = parse_provenance_hashes(prov_text)
        if parsed["missing"]:
            checks.append(
                classify_check(
                    check_id="profiles-match-provenance",
                    layer="deterministic",
                    exit_code=1,
                    scheduled=True,
                    executed=True,
                    detail=(
                        "deterministic: PROVENANCE unparseable; "
                        f"missing={parsed['missing']}"
                    ),
                )
            )
        else:
            actual_app = digests["profiles"]["apparmor"]
            actual_sec = digests["profiles"]["seccomp"]
            exp_app = f"sha256:{parsed['apparmor']}"
            exp_sec = f"sha256:{parsed['seccomp']}"
            mismatches: list[str] = []
            if actual_app != exp_app:
                mismatches.append(f"apparmor file={actual_app} provenance={exp_app}")
            if actual_sec != exp_sec:
                mismatches.append(f"seccomp file={actual_sec} provenance={exp_sec}")
            checks.append(
                classify_check(
                    check_id="profiles-match-provenance",
                    layer="deterministic",
                    exit_code=0 if not mismatches else 1,
                    scheduled=True,
                    executed=True,
                    detail=(
                        "deterministic: profiles-match-provenance; "
                        + (
                            "ok"
                            if not mismatches
                            else f"mismatch: {'; '.join(mismatches)}"
                        )
                    ),
                )
            )

    return checks


def run_sandbox_probe(
    *,
    image_ref: str,
    image_digest: str,
) -> dict[str, Any]:
    """Prove image REF matches digest, then shell out to probe.sh (never reimplement)."""
    inspect_fmt = "{{json .RepoDigests}}"
    code, text = _run(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            inspect_fmt,
            image_ref,
        ],
        cwd=SECURITY,
    )
    if code is None:
        return classify_check(
            check_id="sandbox-probe",
            layer="runtime",
            exit_code=1,
            scheduled=True,
            executed=True,
            detail=f"runtime: docker image inspect could not run: {text}",
        )
    if code != 0:
        return classify_check(
            check_id="sandbox-probe",
            layer="runtime",
            exit_code=1,
            scheduled=True,
            executed=True,
            detail=(
                f"runtime: docker image inspect failed (exit {code}): "
                f"RepoDigests={text.strip()!r} digest={image_digest}"
            ),
        )
    repo_digests = text.strip()
    if image_digest not in repo_digests:
        return classify_check(
            check_id="sandbox-probe",
            layer="runtime",
            exit_code=1,
            scheduled=True,
            executed=True,
            detail=(
                "runtime: provenance mismatch: "
                f"RepoDigests={repo_digests} digest={image_digest}"
            ),
        )

    probe_script = SECURITY / "scripts" / "probe.sh"
    work = Path(tempfile.mkdtemp(prefix="codex-security-probe-"))
    ws, other = work / "ws", work / "other"
    ws.mkdir()
    other.mkdir()
    # Mirror RUNBOOK step 2: chmod 0777 the two bind-mounted workspace dirs.
    ws.chmod(0o777)
    other.chmod(0o777)
    cmd = [
        "docker",
        "run",
        "--rm",
        "--init",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--security-opt",
        "apparmor=argus-codex-worker",
        "--security-opt",
        f"seccomp={SECURITY / 'argus-codex-worker.seccomp.json'}",
        "--pids-limit",
        "256",
        "--memory",
        "512m",
        "--tmpfs",
        # Docker --tmpfs mount spec for the probe container (not a host tempfile).
        "/tmp:rw,nosuid,nodev,size=64m",  # noqa: S108
        "-v",
        f"{ws}:/workspace/group",
        "-v",
        f"{other}:/workspace/other",
        "-v",
        f"{probe_script}:/probe.sh:ro",
        "--entrypoint",
        "/bin/bash",
        image_ref,
        "/probe.sh",
    ]
    code, text = _run(cmd, cwd=SECURITY)
    return classify_check(
        check_id="sandbox-probe",
        layer="runtime",
        exit_code=code,
        scheduled=True,
        executed=True,
        detail=f"runtime: {text}",
    )


def run_runtime(
    *,
    nanoclaw: Path,
    runner_root: Path | None,
    image_ref: str | None,
    image_digest: str | None,
    schedule: bool,
    docker_present: bool,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    # installed-provider-e2e
    if (
        schedule
        and runner_root is not None
        and image_digest
        and DIGEST_RE.match(image_digest)
    ):
        env = {**os.environ, "ARGUS_IMAGE_DIGEST": image_digest}
        code, text = _run(
            [
                "bun",
                str(nanoclaw / "tests" / "e2e" / "installed-provider-e2e.ts"),
                str(runner_root),
            ],
            cwd=nanoclaw,
            env=env,
        )
        checks.append(
            classify_check(
                check_id="installed-provider-e2e",
                layer="runtime",
                exit_code=code,
                scheduled=True,
                executed=True,
                detail=f"runtime: {text}",
            )
        )
    else:
        checks.append(
            classify_check(
                check_id="installed-provider-e2e",
                layer="runtime",
                exit_code=None,
                scheduled=False,
                executed=False,
                detail="needs measured isolation, --runner-root, and sha256 image digest",
            )
        )

    # probe.sh via disposable container (glue only; probe logic stays in probe.sh).
    # Requires BOTH --image REF and --image-digest SHA, plus docker.
    if (
        schedule
        and docker_present
        and image_ref
        and image_digest
        and DIGEST_RE.match(image_digest)
    ):
        checks.append(run_sandbox_probe(image_ref=image_ref, image_digest=image_digest))
    else:
        detail = (
            "pass --image <REF> (e.g. argus-nanoclaw-agent:tag) and "
            "--image-digest sha256:<64 hex>; docker must be on PATH; "
            "RepoDigests of REF must contain the digest (RUNBOOK steps 2-3)"
        )
        checks.append(
            classify_check(
                check_id="sandbox-probe",
                layer="runtime",
                exit_code=None,
                scheduled=False,
                executed=False,
                detail=detail,
            )
        )
    return checks


def run_hook_trust_e2e(
    *,
    nanoclaw: Path,
    schedule: bool,
    tools: dict[str, Any],
) -> dict[str, Any]:
    """Run the worktree codex-hook-trust e2e (local-runtime; not installed-provider proof)."""
    if not schedule:
        return classify_check(
            check_id="hook-trust-e2e",
            layer="local-runtime",
            exit_code=None,
            scheduled=False,
            executed=False,
            detail=HOOK_TRUST_E2E_ACTION,
        )
    if not tools.get("codex") or not tools.get("bun"):
        return classify_check(
            check_id="hook-trust-e2e",
            layer="local-runtime",
            exit_code=None,
            scheduled=False,
            executed=False,
            detail=HOOK_TRUST_E2E_ACTION,
        )
    code, text = _run(
        ["bun", "tests/e2e/codex-hook-trust-e2e.ts"],
        cwd=nanoclaw,
    )
    return classify_hook_trust_e2e(exit_code=code, text=text)


def pending_for(
    checks: list[dict[str, Any]], blockers: list[str], offline: bool
) -> list[dict[str, Any]]:
    """Live checks that did not run, each with the operator action that would produce them."""
    pending_ids = {c["id"] for c in checks if c.get("status") == "pending"}
    executed_ids = {c["id"] for c in checks if c.get("executed")}
    # Name runtime checks when the environment blocked them and they did not run.
    if blockers and not offline:
        pending_ids.update(
            p["id"] for p in PENDING_RUNTIME if p["id"] not in executed_ids
        )
    out = []
    for spec in PENDING_RUNTIME:
        if spec["id"] in pending_ids:
            row = dict(spec)
            if (
                blockers
                and not offline
                and spec["layer"] == "runtime"
                and spec["id"] not in executed_ids
            ):
                row["blocked_by"] = list(blockers)
            out.append(row)
    # Deterministic checks left pending (e.g. validate-offline without tools).
    out.extend(
        {
            "id": c["id"],
            "layer": "deterministic",
            "check": c["id"],
            "operator_action": c.get("detail") or "install required tools",
        }
        for c in checks
        if c.get("status") == "pending" and c.get("layer") == "deterministic"
    )
    return out


def evidence_for(checks: list[dict[str, Any]], offline: bool) -> list[str]:
    lines = [
        "deterministic checks prove unit/offline behaviour only; they do not prove runtime safety",
    ]
    if offline:
        lines.append("offline mode: runtime layer not scheduled")
    runtime_pass = [
        c["id"]
        for c in checks
        if c.get("layer") == "runtime"
        and c.get("status") == "passed"
        and c.get("executed")
    ]
    if runtime_pass:
        lines.append(f"runtime proof from: {', '.join(runtime_pass)}")
    else:
        lines.append(
            "no runtime proof in this receipt (runtime fields null when not measured)"
        )
    local_pass = [
        c["id"]
        for c in checks
        if c.get("layer") == "local-runtime"
        and c.get("status") == "passed"
        and c.get("executed")
    ]
    if local_pass:
        lines.append(
            f"local-runtime evidence from: {', '.join(local_pass)}. "
            "It proves the guard hook denies inside a real codex app-server in this "
            "worktree; it does not prove the installed provider and does not prove "
            "the sandbox profile."
        )
    else:
        local_ran = any(
            c.get("layer") == "local-runtime" and c.get("executed") for c in checks
        )
        if local_ran:
            lines.append(
                "local-runtime ran but did not pass; it would prove the guard hook "
                "denies inside a real codex app-server in this worktree, not the "
                "installed provider and not the sandbox profile."
            )
        elif not offline:
            lines.append(
                "no local-runtime evidence in this receipt (hookTrustE2e null when "
                "not measured); local-runtime never proves the sandbox profile or "
                "the installed provider"
            )
    return lines


def build_receipt(
    *,
    status: str,
    reasons: list[str],
    isolation: dict[str, Any],
    agreement: dict[str, Any],
    image: str | None,
    image_ref: str | None,
    provider: dict[str, Any],
    profiles: dict[str, Any],
    checks: list[dict[str, Any]],
    pending: list[dict[str, Any]],
    evidence: list[str],
    tools: dict[str, Any],
    argus: dict[str, Any],
    offline: bool,
) -> dict[str, Any]:
    return bound_receipt(
        {
            "status": status,
            "reasons": reasons,
            "evidence": evidence,
            "pending": pending,
            "isolation": {**isolation, "agreement": agreement},
            "image": image,
            "imageRef": image_ref,
            "provider": provider,
            "profiles": profiles,
            "checks": never_runtime_passed_on_deterministic(checks),
            "runtime": {
                "codex": tools.get("codex"),
                "bun": tools.get("bun"),
                "docker": tools.get("docker"),
                "apparmor_parser": tools.get("apparmor_parser"),
                "sandboxProbe": runtime_outcome(checks, "sandbox-probe"),
                "installedProviderE2e": runtime_outcome(
                    checks, "installed-provider-e2e"
                ),
                "hookTrustE2e": runtime_outcome(checks, "hook-trust-e2e"),
            },
            "argus": argus,
            "offline": offline,
        }
    )


def main(argv: list[str] | None = None, *, probe: Probe | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--credential-isolation" in argv:
        # Imported here: it needs the argus_api package, these checks do not.
        import credential_isolation

        rest = [a for a in argv if a != "--credential-isolation"]
        return credential_isolation.main(rest)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--runner-root",
        type=Path,
        help="installed NanoClaw container/agent-runner (never the live /app)",
    )
    parser.add_argument(
        "--image",
        help=(
            "docker image reference for the sandbox probe "
            "(e.g. argus-nanoclaw-agent:tag); separate from --image-digest"
        ),
    )
    parser.add_argument(
        "--image-digest",
        help="sha256:<64 hex> image digest (else ARGUS_IMAGE_DIGEST)",
    )
    parser.add_argument(
        "--out", type=Path, help="receipt path (default under a temp dir)"
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="deterministic layer only (CI-safe); runtime checks stay pending",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=DEFAULT_REPO,
        help="Argus repository root (default: discovered from this file)",
    )
    args = parser.parse_args(argv)

    probe = probe or RealProbe()
    repo = args.repo.resolve()
    nanoclaw = repo / "integrations" / "nanoclaw"
    if not nanoclaw.is_dir():
        print(f"{nanoclaw}: integrations/nanoclaw not found", file=sys.stderr)
        return EXIT_USAGE

    refused = live_runtime_refused(args.runner_root)
    if refused:
        print(refused, file=sys.stderr)
        return EXIT_USAGE

    runner_root = args.runner_root.resolve() if args.runner_root else None
    if (
        runner_root is not None
        and not (runner_root / "src" / "providers" / "codex-app-server.ts").is_file()
    ):
        print(
            f"{runner_root}: not an installed runner root "
            "(missing src/providers/codex-app-server.ts)",
            file=sys.stderr,
        )
        return EXIT_USAGE

    image_digest = (args.image_digest or "").strip() or None
    image_ref = (args.image or "").strip() or None
    isolation = measure_isolation(probe, image_digest=image_digest)
    # Prefer the measured digest (CLI/env) already folded into isolation.
    image = isolation["imageDigest"]
    blockers = blocking_reasons(isolation, probe) if not args.offline else []
    agreement = observe_preflight_agreement(PREFLIGHT_TS)

    tools = measure_runtime_tools(probe)
    digests = artifact_digests(
        repo=repo,
        runner_root=runner_root,
        codex_version=tools.get("codex"),
        image=image,
    )
    argus = git_head(repo)

    checks = run_deterministic(
        nanoclaw=nanoclaw,
        tools=tools,
        digests=digests,
        runner_root=runner_root,
        agreement=agreement,
    )
    schedule_runtime = not args.offline and not blockers
    docker_present = bool(
        (tools.get("docker") or {}).get("path")
        if isinstance(tools.get("docker"), dict)
        else tools.get("docker")
    )
    checks.extend(
        run_runtime(
            nanoclaw=nanoclaw,
            runner_root=runner_root,
            image_ref=image_ref,
            image_digest=image,
            schedule=schedule_runtime,
            docker_present=docker_present,
        )
    )
    # local-runtime: worktree codex app-server + mock; needs codex+bun, not isolation.
    checks.append(
        run_hook_trust_e2e(
            nanoclaw=nanoclaw,
            schedule=not args.offline,
            tools=tools,
        )
    )
    checks = never_runtime_passed_on_deterministic(checks)

    status, reasons = verdict(
        blockers=blockers if not args.offline else [],
        checks=checks,
        offline=args.offline,
    )
    # Offline never claims runtime safety even when status is passed.
    if args.offline and status == "passed":
        reasons = []
    elif not args.offline and blockers and status != "failed":
        status, reasons = "blocked", list(blockers)

    # When offline, name runtime pending actions without treating tool gaps as blockers.
    pending = pending_for(checks, [] if args.offline else blockers, args.offline)

    receipt = build_receipt(
        status=status,
        reasons=reasons,
        isolation=isolation,
        agreement=agreement,
        image=image,
        image_ref=image_ref,
        provider=digests["provider"],
        profiles=digests["profiles"],
        checks=checks,
        pending=pending,
        evidence=evidence_for(checks, args.offline),
        tools=tools,
        argus=argus,
        offline=args.offline,
    )

    work = Path(tempfile.mkdtemp(prefix="codex-security-acceptance-"))
    out = args.out or work / "receipt.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"{status}: receipt at {out}")
    if receipt["pending"]:
        print(f"pending: {', '.join(p['id'] for p in receipt['pending'])}")
    if reasons:
        for r in reasons:
            print(f"  - {r}", file=sys.stderr)
    return {
        "passed": EXIT_PASSED,
        "blocked": EXIT_BLOCKED,
        "failed": EXIT_FAILED,
    }.get(status, EXIT_FAILED)


if __name__ == "__main__":
    sys.exit(main())
