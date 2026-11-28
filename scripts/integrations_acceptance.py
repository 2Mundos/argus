#!/usr/bin/env python3
"""Installed-worker acceptance for task integrations (docs/specs/integrations.spec.md 3.6).

    scripts/integrations_acceptance.py [--nanoclaw DIR] [--codex-runner DIR] [--out FILE]

Runs the kubectl and MCP delivery end-to-end tests against disposable TLS services
(private CA, dummy credentials, a recording stand-in for the OneCLI gateway) and writes
a JSON receipt. `--nanoclaw` is an installed NanoClaw checkout (built `dist/`): the
channel, route and broker are loaded from it, so the receipt's proof is
`installed-client`; without it they come from integrations/nanoclaw and the proof is
`source-only`. `--codex-runner` is that install's container/agent-runner: the installed
Codex provider consumes the session's Streamable HTTP server through the broker. Live
checks this run cannot make are listed under `pending`, never as passed.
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
# Installed module (under dist/) and its source: the channel, route, broker and the
# OneCLI session hook that keeps the broker out of the gateway.
MODULES = {
    "argus-integrations": "channels/argus-integrations.js",
    "argus-integrations-route": "channels/argus-integrations-route.js",
    "argus-integrations-mcp": "channels/argus-integrations-mcp.js",
    "argus-local-harness": "gateway-providers/argus-local-harness.js",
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


def modules(nanoclaw: Path | None) -> dict[str, dict[str, str | None]]:
    paths = {
        name: nanoclaw / "dist" / built
        if nanoclaw
        else ROOT / "integrations" / "nanoclaw" / f"{name}.ts"
        for name, built in MODULES.items()
    }
    return {name: {"path": str(p), "sha256": sha256(p)} for name, p in paths.items()}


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
        "--nanoclaw", type=Path, help="installed NanoClaw checkout (built dist/)"
    )
    parser.add_argument(
        "--codex-runner", type=Path, help="its container/agent-runner directory"
    )
    parser.add_argument(
        "--out", type=Path, help="receipt path (default: under the temp dir)"
    )
    args = parser.parse_args(argv)
    nanoclaw = args.nanoclaw.resolve() if args.nanoclaw else None
    runner = args.codex_runner.resolve() if args.codex_runner else None
    if (
        nanoclaw
        and not (nanoclaw / "dist" / "channels" / "argus-integrations.js").is_file()
    ):
        print(
            f"{nanoclaw}: no built dist/channels/argus-integrations.js", file=sys.stderr
        )
        return EXIT_USAGE
    if runner and (
        runner.parts[:2] == ("/", "app")
        or not (runner / "src" / "providers" / "codex-app-server.ts").is_file()
    ):
        print(
            f"{runner}: not an installed runner root (never the live /app)",
            file=sys.stderr,
        )
        return EXIT_USAGE

    work = Path(tempfile.mkdtemp(prefix="integrations-acceptance-"))
    out = args.out or work / "receipt.json"
    env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS}
    if nanoclaw:
        env["ARGUS_ACCEPTANCE_NANOCLAW"] = str(nanoclaw)
    codex_receipt = work / "codex-receipt.json"
    if runner:
        env["ARGUS_ACCEPTANCE_CODEX_RUNNER"] = str(runner)
        env["ARGUS_ACCEPTANCE_CODEX_RECEIPT"] = str(codex_receipt)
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
    status, reasons = verdict(tests, codex=runner is not None)
    receipt = {
        "status": status,
        "reasons": reasons,
        "proof": "installed-client" if nanoclaw else "source-only",
        "codexProof": "installed-client" if runner else "not run",
        "image": os.environ.get("ARGUS_IMAGE_DIGEST"),
        "argus": checkout(ROOT),
        "nanoclaw": checkout(nanoclaw) if nanoclaw else None,
        "modules": modules(nanoclaw),
        "runtime": {
            "node": run(["node", "--version"]),
            "bun": run(["bun", "--version"]),
            "kubectl": run(["kubectl", "version", "--client"]),
            "curl": run(["curl", "--version"]),
            "codex": run(["codex", "--version"]),
        },
        "tests": tests,
        "codex": json.loads(codex_receipt.read_text())
        if codex_receipt.is_file()
        else None,
        "pending": PENDING,
    }
    out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(f"{status}: receipt at {out}")
    return {"passed": EXIT_PASSED, "blocked": EXIT_BLOCKED}.get(status, EXIT_FAILED)


if __name__ == "__main__":
    sys.exit(main())
