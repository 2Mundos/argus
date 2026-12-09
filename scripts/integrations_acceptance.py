#!/usr/bin/env python3
"""Installed-worker acceptance for task integrations (docs/specs/integrations.spec.md 3.6).

    scripts/integrations_acceptance.py [--nanoclaw DIR | --worker [DIR]] [--codex-runner DIR] [--out FILE]

Runs the kubectl and MCP delivery end-to-end tests against disposable TLS services
(private CA, dummy credentials, a recording stand-in for the OneCLI gateway) and writes
a JSON receipt. `--nanoclaw` is an installed NanoClaw checkout (built `dist/`): the
channel, route and broker are loaded from it, so the receipt's proof is
`installed-client`; without it they come from integrations/nanoclaw and the proof is
`source-only`. `--worker` runs the same tests against the native worker's channel, route
and MCP bridge (apps/worker, `argus_worker.integrations`) in-process, with no NanoClaw
checkout: DIR is an installed worker's venv or site-packages (`uv tool install`), whose
`argus_worker` then wins over the repository source, so the proof is `installed-client`;
without DIR the repository source is loaded and the proof is `source-only`.
`--codex-runner` is that install's container/agent-runner: the installed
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
WORKER_MODULES = {
    name: f"integrations/{name}.py" for name in ("install", "route", "mcp", "types")
}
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
        "--nanoclaw", type=Path, help="installed NanoClaw checkout (built dist/)"
    )
    parser.add_argument(
        "--worker",
        nargs="?",
        const="",
        metavar="DIR",
        help="the native worker's channel instead of NanoClaw's; DIR: an installed "
        "worker's venv or site-packages (default: the repository source)",
    )
    parser.add_argument(
        "--codex-runner", type=Path, help="its container/agent-runner directory"
    )
    parser.add_argument(
        "--out", type=Path, help="receipt path (default: under the temp dir)"
    )
    args = parser.parse_args(argv)
    nanoclaw = args.nanoclaw.resolve() if args.nanoclaw else None
    native = args.worker is not None
    if native and (nanoclaw or args.codex_runner):
        print(
            "--worker takes neither --nanoclaw nor --codex-runner "
            "(the installed Codex check is NanoClaw's)",
            file=sys.stderr,
        )
        return EXIT_USAGE
    site = None
    if args.worker:
        site = worker_site(Path(args.worker).resolve())
        if site is None:
            print(f"{args.worker}: no installed argus_worker", file=sys.stderr)
            return EXIT_USAGE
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
    if native:
        env["ARGUS_ACCEPTANCE_WORKER"] = "1"
        if site:
            env["PYTHONPATH"] = os.pathsep.join(
                p for p in (str(site), env.get("PYTHONPATH")) if p
            )
    origin = worker_origin(env) if native else None
    installed = (
        bool(origin) and ROOT / "apps" / "worker" not in origin.parents
        if native
        else bool(nanoclaw)
    )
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
        "proof": "installed-client" if installed else "source-only",
        "target": "worker" if native else "nanoclaw",
        "codexProof": "installed-client" if runner else "not run",
        "image": os.environ.get("ARGUS_IMAGE_DIGEST"),
        "argus": checkout(ROOT),
        "nanoclaw": checkout(nanoclaw) if nanoclaw else None,
        "worker": {"origin": str(origin) if origin else None} if native else None,
        "modules": worker_modules(origin) if native else modules(nanoclaw),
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
