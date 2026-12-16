#!/usr/bin/env python3
"""Installed-worker acceptance for task integrations (docs/specs/integrations.spec.md 3.6).

    scripts/integrations_acceptance.py [--worker [DIR]] [--out FILE]

Runs the kubectl and MCP delivery end-to-end tests against disposable TLS services
(private CA, dummy credentials) using the native worker's channel, route, and MCP
bridge (`argus_worker.integrations`) in-process and writes a JSON receipt.
DIR is an installed worker's venv or site-packages (`uv tool install`), whose
`argus_worker` then wins over the repository source, so the proof is
`installed-client`; without DIR the repository source is loaded and the proof is
`source-only`. Live checks this run cannot make are listed under `pending`, never
as passed.
Exit: 0 passed, 1 failed, 2 usage, 3 blocked (the core tests were skipped).
"""

import argparse
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TESTS = [
    "apps/api/tests/test_integration_kubectl_e2e.py",
    "apps/api/tests/test_integration_mcp_e2e.py",
]
WORKER_MODULES = {
    name: f"integrations/{name}.py" for name in ("install", "route", "mcp", "types")
}
# A grant path or proxy credential in a failure message never reaches the receipt.
SECRETS = [
    (re.compile(r"/mcp/[A-Za-z0-9_-]+"), "/mcp/<redacted>"),
    (re.compile(r"//[^/@\s]+@"), "//<redacted>@"),
    (
        re.compile(r"(?i)(proxy-authorization|authorization): *\S+ +[^\s\\'\"]+"),
        r"\1: <redacted>",
    ),
]
CODEX_TEST = "test_installed_codex_consumes_the_session_through_the_broker"
PROXY_VARS = [
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
]
EXIT_PASSED, EXIT_FAILED, EXIT_USAGE, EXIT_BLOCKED = 0, 1, 2, 3
PENDING = [
    {
        "id": "socket-sibling-session",
        "check": "a real session container started by the socket host on the dedicated network",
        "operator_action": "run on a disposable host with a Docker socket and the dedicated "
        "integration network; this run uses the host process and its egress route",
    },
    {
        "id": "real-cluster",
        "check": "kubectl through the route against a real API server",
        "operator_action": "supply a throwaway cluster context (ARGUS_K8S_CONTEXT, e.g. kind)",
    },
    {
        "id": "real-upstream-mcp",
        "check": "a broker receipt from a real MCP upstream",
        "operator_action": "supply an authorized integration and its MCP credential "
        "through the gateway; never through chat",
    },
    {
        "id": "real-engine-turn",
        "check": "a real Claude or Codex model turn calling the integration tool",
        "operator_action": "run one cheapest-model task on an installed worker with an "
        "MCP integration delivered",
    },
    {
        "id": "onecli-gateway-logs",
        "check": "the real OneCLI gateway log holds no broker URL or credential",
        "operator_action": "after real-engine-turn, search the gateway log for the broker "
        "host and port",
    },
]


def sha256(path: Path) -> str | None:
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def run(cmd: list[str], cwd: Path | None = None) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    return (
        (out.stdout or out.stderr).strip().splitlines()[0]
        if out.returncode == 0
        else None
    )


def checkout(path: Path) -> dict[str, Any]:
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "path": str(path),
        "head": run(["git", "rev-parse", "HEAD"], cwd=path),
        "dirty": bool(status.stdout.strip()) if status.returncode == 0 else None,
    }


def worker_site(path: Path) -> Path | None:
    """The site-packages of an installed worker given as a venv, or the directory itself."""
    found = sorted(path.glob("lib/python*/site-packages"))
    return found[0] if found else path if (path / "argus_worker").is_dir() else None


def worker_origin(env: dict[str, str]) -> Path | None:
    """Where `argus_worker` loads from under `env`: what the tests will run."""
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import argus_worker, sys; print(argus_worker.__file__)",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    lines = probe.stdout.strip().splitlines()
    return Path(lines[-1]).parent if probe.returncode == 0 and lines else None


def worker_modules(origin: Path | None) -> dict[str, dict[str, str | None]]:
    paths = {
        name: origin / rel if origin else None for name, rel in WORKER_MODULES.items()
    }
    return {
        f"argus-worker-{name}": {
            "path": str(p) if p else None,
            "sha256": sha256(p) if p else None,
        }
        for name, p in paths.items()
    }


def results(junit: Path) -> list[dict[str, Any]]:
    """One entry per test case: its name, outcome, and the skip or failure text."""
    out = []
    for case in ET.parse(junit).iter("testcase"):
        outcome, detail = "passed", None
        for tag in ("failure", "error", "skipped"):
            node = case.find(tag)
            if node is not None:
                outcome = "skipped" if tag == "skipped" else "failed"
                text = node.get("message") or (node.text or "").strip()[:500]
                detail = functools.reduce(lambda t, r: r[0].sub(r[1], t), SECRETS, text)
                break
        out.append(
            {"test": f"{case.get('classname')}::{case.get('name')}", "outcome": outcome}
        )
        if detail:
            out[-1]["detail"] = detail
    return out


def verdict(tests: list[dict[str, Any]], codex: bool) -> tuple[str, list[str]]:
    """passed, failed, or blocked when a core test (or the requested Codex run) was skipped."""
    failed = [t["test"] for t in tests if t["outcome"] == "failed"]
    if failed or not tests:
        return "failed", failed or ["no test ran"]
    skipped = [
        t["test"]
        for t in tests
        if t["outcome"] == "skipped" and (codex or not t["test"].endswith(CODEX_TEST))
    ]
    return ("blocked", skipped) if skipped else ("passed", [])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--worker",
        nargs="?",
        const="",
        metavar="DIR",
        help="an installed worker's venv or site-packages (default: the repository source)",
    )
    parser.add_argument(
        "--out", type=Path, help="receipt path (default: under the temp dir)"
    )
    args = parser.parse_args(argv)
    site = None
    if args.worker:
        site = worker_site(Path(args.worker).resolve())
        if site is None:
            print(f"{args.worker}: no installed argus_worker", file=sys.stderr)
            return EXIT_USAGE

    work = Path(tempfile.mkdtemp(prefix="integrations-acceptance-"))
    out = args.out or work / "receipt.json"
    env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS}
    env["ARGUS_ACCEPTANCE_WORKER"] = "1"
    if site:
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(site), env.get("PYTHONPATH")) if p
        )
    origin = worker_origin(env)
    installed = bool(origin) and ROOT / "apps" / "worker" not in origin.parents
    junit = work / "junit.xml"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-rs",
            f"--junitxml={junit}",
            *TESTS,
        ],
        cwd=ROOT,
        env=env,
        check=False,
    )
    tests = results(junit) if junit.is_file() else []
    status, reasons = verdict(tests, codex=False)
    receipt = {
        "status": status,
        "reasons": reasons,
        "proof": "installed-client" if installed else "source-only",
        "target": "worker",
        "image": os.environ.get("ARGUS_IMAGE_DIGEST"),
        "argus": checkout(ROOT),
        "worker": {"origin": str(origin) if origin else None},
        "modules": worker_modules(origin),
        "runtime": {
            "node": run(["node", "--version"]),
            "kubectl": run(["kubectl", "version", "--client"]),
            "curl": run(["curl", "--version"]),
            "codex": run(["codex", "--version"]),
        },
        "tests": tests,
        "pending": PENDING,
    }
    out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(f"{status}: receipt at {out}")
    return {"passed": EXIT_PASSED, "blocked": EXIT_BLOCKED}.get(status, EXIT_FAILED)


if __name__ == "__main__":
    sys.exit(main())
