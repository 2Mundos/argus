"""Real delivery-toolchain parity regressions across Argus change paths.

Exercises the real `scripts/check_changed.py`, `Makefile` targets (`check-changed`,
`secret-scan`, full-check fallback), `gitleaks`, `uv`, `pnpm`, `argus-task commit`,
and bridged `argus-task deliver` via `GitBridgeRelay` against a disposable git
repository and fake forge across:
  - docs-only diff
  - Python change
  - dashboard change
  - full-check fallback (lockfile/manifest change + missing merge base)
  - negative missing-tool cases (`gitleaks` missing, `pnpm` missing) failing closed
    before publication
  - a repository `.githooks/pre-push` inside a kernel-enforced sandbox (task helpers 3.14)
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from argus_worker.delivery import GitIdentity
from argus_worker.relays.git_bridge import (
    GIT_BRIDGE_ENV,
    GitBridgeRelay,
    git_bridge_path,
    reset_git_bridge,
)
from argus_worker.workspace.checkout import (
    WORKER_GIT_HOOKS_PATH,
    prepare_task_workspace,
    task_branch,
)
from argus_worker.workspace.git import default_git, git_with_env
from worker_support import SECCOMP_LANDLOCK_EXEC

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
ARGUS_TASK_MJS = REPO_ROOT / "packages" / "worker-tools" / "argus-task.mjs"
CHECK_CHANGED_PY = REPO_ROOT / "scripts" / "check_changed.py"
GITLEAKS_TOML = REPO_ROOT / ".gitleaks.toml"
IDENTITY = GitIdentity("Argus Bot", "bot@example.invalid")
REPO_URL = "https://github.com/acme/argus-fixture"


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["COREPACK_ENABLE_DOWNLOAD_PROMPT"] = "0"
    if extra:
        env |= extra
    return env


def _git_sync(cwd: Path, *args: str) -> str:
    env = _clean_env(
        {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Seed",
            "GIT_AUTHOR_EMAIL": "seed@example.invalid",
            "GIT_COMMITTER_NAME": "Seed",
            "GIT_COMMITTER_EMAIL": "seed@example.invalid",
        }
    )
    return subprocess.run(
        ["/usr/bin/git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _path_without(tmp_path: Path, excluded: set[str]) -> str:
    """Build a restricted PATH exposing real system/venv tools except `excluded`."""
    out = tmp_path / f"bin-without-{'-'.join(sorted(excluded))}"
    out.mkdir(parents=True, exist_ok=True)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        p = Path(entry)
        if not p.is_dir():
            continue
        try:
            items = list(p.iterdir())
        except OSError:
            continue
        for item in items:
            if item.name in excluded:
                continue
            dst = out / item.name
            if not dst.exists():
                try:
                    dst.symlink_to(item)
                except OSError:
                    continue
    return str(out)


def _seed_disposable_argus_repo(
    tmp_path: Path, task_id: str, hook: str | None = None
) -> tuple[Path, Path, Path]:
    """Create a disposable git repo shaped like Argus with real `scripts/check_changed.py`,
    real `Makefile` check targets, real `uv` + `pnpm` wiring, and a bare remote."""
    seed = tmp_path / f"seed-{task_id[:8]}"
    seed.mkdir(parents=True)
    _git_sync(seed, "init", "-q", "-b", "main")

    # Real scripts/check_changed.py + lightweight valid repo gate scripts.
    (seed / "scripts").mkdir()
    shutil.copy2(CHECK_CHANGED_PY, seed / "scripts" / "check_changed.py")
    (seed / "scripts" / "check_paths.py").write_text(
        'import sys\n\nif "--json" in sys.argv:\n    print("[]")\n'
    )
    (seed / "scripts" / "validate_docs.py").write_text('print("docs ok")\n')
    (seed / "scripts" / "check_specs.py").write_text('print("specs ok")\n')
    shutil.copy2(GITLEAKS_TOML, seed / ".gitleaks.toml")

    # Minimal Python workspace files (uses the already-synced repo .venv via UV_PROJECT_ENVIRONMENT).
    (seed / ".gitignore").write_text(
        "__pycache__/\n.pytest_cache/\n.ruff_cache/\nnode_modules/\n"
    )
    (seed / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        "[tool.ruff]\nline-length = 88\n"
        '[tool.ruff.lint]\nselect = ["E4", "E7", "E9", "F", "B", "I", "UP", "SIM", "RUF"]\n'
        '[tool.ty.src]\ninclude = ["apps/worker/src"]\n'
        '[tool.pytest.ini_options]\npythonpath = ["apps/worker/src"]\n'
    )
    (seed / "uv.lock").write_text("version = 1\n")
    (seed / "apps" / "worker" / "src").mkdir(parents=True)
    (seed / "apps" / "worker" / "src" / "sample.py").write_text(
        'def greet(name: str) -> str:\n    return f"hello {name}"\n'
    )
    (seed / "apps" / "worker" / "tests").mkdir(parents=True)
    (seed / "apps" / "worker" / "tests" / "test_sample.py").write_text(
        "from sample import greet\n\n\n"
        'def test_greet() -> None:\n    assert greet("argus") == "hello argus"\n'
    )

    # Minimal pnpm/dashboard workspace files.
    (seed / "pnpm-workspace.yaml").write_text('packages:\n  - "apps/dashboard"\n')
    (seed / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    shutil.copy2(REPO_ROOT / "biome.json", seed / "biome.json")
    (seed / "package.json").write_text(
        json.dumps(
            {
                "name": "fixture",
                "private": True,
                "packageManager": "pnpm@10.0.0",
                "scripts": {
                    "lint": "pnpm exec biome check .",
                    "typecheck": "pnpm -r typecheck",
                    "test": "pnpm -r test",
                    "build": "pnpm -r build",
                },
            },
            indent=2,
        )
        + "\n"
    )
    (seed / "apps" / "dashboard" / "src").mkdir(parents=True)
    (seed / "apps" / "dashboard" / "package.json").write_text(
        json.dumps(
            {
                "name": "@argus/dashboard",
                "private": True,
                "scripts": {
                    "typecheck": "node -e \"console.log('tsc ok')\"",
                    "test": "node -e \"console.log('vitest ok')\"",
                    "build": "node -e \"console.log('vite build ok')\"",
                },
            },
            indent=2,
        )
        + "\n"
    )
    (seed / "apps" / "dashboard" / "src" / "widget.ts").write_text(
        'export const label: string = "ready";\n'
    )
    (seed / "apps" / "dashboard" / "src" / "widget.test.ts").write_text(
        'import { label } from "./widget";\n\n'
        'if (label !== "ready") {\n'
        '  throw new Error("bad label");\n'
        "}\n"
    )
    (seed / "docs").mkdir()
    (seed / "docs" / "guide.md").write_text("# Guide\n\nInitial docs.\n")

    # Mirror the Argus Makefile targets exercised by argus-task deliver & fallback.
    (seed / "Makefile").write_text(
        "SHELL := /usr/bin/env bash\n"
        "UV := uv\n"
        "PNPM := pnpm\n\n"
        ".PHONY: check-changed secret-scan check build\n"
        "check-changed:\n"
        "\tpython3 scripts/check_changed.py\n"
        "secret-scan:\n"
        "\tgitleaks git --no-banner --redact -v .\n"
        "check:\n"
        "\t$(UV) run --no-sync ruff check .\n"
        "\t$(PNPM) lint\n"
        "\t$(PNPM) typecheck\n"
        "\tpython3 scripts/validate_docs.py\n"
        "build:\n"
        "\t$(PNPM) build\n"
    )

    if hook is not None:
        (seed / ".githooks").mkdir()
        (seed / ".githooks" / "pre-push").write_text(hook)
        (seed / ".githooks" / "pre-push").chmod(0o755)

    _git_sync(seed, "add", ".")
    _git_sync(seed, "commit", "-q", "-m", "seed disposable argus fixture")
    bare = tmp_path / f"bare-{task_id[:8]}.git"
    _git_sync(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    return seed, bare, tmp_path / f"group-{task_id[:8]}"


async def _prepare_bridged_workspace(
    tmp_path: Path,
    task_id: str,
    hook: str | None = None,
) -> tuple[Path, Path, Path, list[dict[str, Any]], GitBridgeRelay]:
    """Prepare a task workspace + host GitBridgeRelay talking to a local bare repo and fake forge."""
    _, bare, group_dir = _seed_disposable_argus_repo(tmp_path, task_id, hook)
    group_dir.mkdir(parents=True, exist_ok=True)
    res = await prepare_task_workspace(
        group_dir=str(group_dir),
        task_id=task_id,
        repository_url=REPO_URL,
    )
    assert res.ok
    ws = Path(res.path)
    _git_sync(ws, "fetch", "-q", str(bare), "+refs/heads/*:refs/remotes/origin/*")
    _git_sync(
        ws,
        "checkout",
        "-q",
        "--no-track",
        "-b",
        task_branch(task_id),
        "refs/remotes/origin/main",
    )
    # Symlink the already-synced node_modules (biome + vitest) into the disposable checkout
    # outside git tracking (ignored via .git/info/exclude so git status stays clean).
    info_dir = ws / ".git" / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    (info_dir / "exclude").write_text("node_modules\napps/dashboard/node_modules\n")
    repo_nm = REPO_ROOT / "node_modules"
    if repo_nm.is_dir():
        (ws / "node_modules").symlink_to(repo_nm)
    dash_nm = REPO_ROOT / "apps" / "dashboard" / "node_modules"
    if dash_nm.is_dir():
        (ws / "apps" / "dashboard" / "node_modules").symlink_to(dash_nm)

    reset_git_bridge(group_dir, writable=True)

    # Host remote git routes `origin` to the local bare repo without leaving credentials in .git/config.
    remote_git = git_with_env(
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{bare}.insteadOf",
            "GIT_CONFIG_VALUE_0": REPO_URL,
        }
    )

    created_prs: list[dict[str, Any]] = []

    def _fake_forge(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/repos/acme/argus-fixture":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and path == "/repos/acme/argus-fixture/pulls":
            return httpx.Response(200, json=created_prs)
        if request.method == "POST" and path == "/repos/acme/argus-fixture/pulls":
            body = json.loads(request.content)
            pr = {
                "number": len(created_prs) + 1,
                "html_url": f"https://github.com/acme/argus-fixture/pull/{len(created_prs) + 1}",
                "title": body["title"],
                "body": body.get("body", ""),
                "head": {
                    "ref": body["head"],
                    "sha": _git_sync(bare, "rev-parse", f"refs/heads/{body['head']}"),
                },
                "base": {"ref": body["base"]},
                "state": "open",
            }
            created_prs.append(pr)
            return httpx.Response(201, json=pr)
        return httpx.Response(
            404, json={"message": f"unexpected {request.method} {path}"}
        )

    relay = GitBridgeRelay(
        group_dir,
        task_id,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
        local_git=default_git,
        remote_git=remote_git,
        forge_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_fake_forge)
        ),
    )
    relay.open()
    return group_dir, ws, bare, created_prs, relay


def _parse_json_line(text: str) -> dict[str, Any]:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no JSON line found in output:\n{text}")


async def _run_argus_task(
    ws: Path,
    args: list[str],
    *,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(
        subprocess.run,
        ["node", str(ARGUS_TASK_MJS), *args],
        cwd=ws,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _delivery_env(group_dir: Path, *, path: str | None = None) -> dict[str, str]:
    venv = REPO_ROOT / ".venv"
    extra = {
        GIT_BRIDGE_ENV: str(git_bridge_path(group_dir)),
        "ARGUS_REPOSITORY_URL": REPO_URL,
        "ARGUS_REPOSITORIES_JSON": json.dumps({"argus": REPO_URL}),
        "UV_NO_SYNC": "1",
        "UV_OFFLINE": "1",
        "UV_PROJECT_ENVIRONMENT": str(venv),
        # The checkout's own pytest run must not prune this run's temporary directories.
        "PYTEST_DEBUG_TEMPROOT": str(group_dir),
    }
    if path is not None:
        extra["PATH"] = path
    return _clean_env(extra)


@pytest.mark.skipif(
    shutil.which("gitleaks") is None,
    reason="gitleaks binary is required on PATH for real delivery regression",
)
async def test_guarded_delivery_of_a_docs_change_with_real_tools(
    tmp_path: Path,
) -> None:
    """Real `make check-changed`, real `make secret-scan` (`gitleaks`), `argus-task commit`
    and bridged `argus-task deliver` to a disposable fake forge, for a docs-only diff.
    The next two tests do the same for a Python and a dashboard diff."""
    docs_id = "11111111-aaaa-4bbb-8ccc-000000000001"
    g_dir, ws, bare, prs, relay = await _prepare_bridged_workspace(tmp_path, docs_id)
    relay.start(0.05)
    try:
        (ws / "docs" / "guide.md").write_text("# Guide\n\nUpdated docs content.\n")
        env = _delivery_env(g_dir)
        plan = subprocess.run(
            ["python3", "scripts/check_changed.py", "--plan"],
            cwd=ws,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "validate docs:" in plan and "pytest" not in plan and "biome" not in plan
        c = await _run_argus_task(
            ws,
            ["commit", "--message", "docs: update guide", "--path", "docs/guide.md"],
            env=env,
        )
        assert c.returncode == 0, c.stdout + c.stderr
        d = await _run_argus_task(ws, ["deliver", "--title", "Docs PR"], env=env)
        assert d.returncode == 0, d.stdout + d.stderr
        out = _parse_json_line(d.stdout)
        assert out["url"] == "https://github.com/acme/argus-fixture/pull/1"
        assert len(prs) == 1
        assert (
            _git_sync(bare, "rev-parse", f"refs/heads/{task_branch(docs_id)}")
            == out["head_sha"]
        )
    finally:
        await relay.stop()


@pytest.mark.skipif(
    shutil.which("gitleaks") is None,
    reason="gitleaks binary is required on PATH for real delivery regression",
)
async def test_guarded_delivery_of_a_python_change_with_real_tools(
    tmp_path: Path,
) -> None:
    """Runs real uv run ruff check, ruff format --check, pytest, ty."""
    py_id = "22222222-aaaa-4bbb-8ccc-000000000002"
    g_dir2, ws2, bare2, prs2, relay2 = await _prepare_bridged_workspace(tmp_path, py_id)
    relay2.start(0.05)
    try:
        (ws2 / "apps" / "worker" / "src" / "sample.py").write_text(
            'def greet(name: str) -> str:\n    return f"hello {name.strip()}"\n'
        )
        env2 = _delivery_env(g_dir2)
        plan2 = subprocess.run(
            ["python3", "scripts/check_changed.py", "--plan"],
            cwd=ws2,
            env=env2,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert (
            "ruff check:" in plan2
            and "ruff format:" in plan2
            and "pytest (1 files):" in plan2
            and "ty:" in plan2
        )
        c2 = await _run_argus_task(
            ws2,
            [
                "commit",
                "--message",
                "fix: trim greeting input",
                "--path",
                "apps/worker/src/sample.py",
            ],
            env=env2,
        )
        assert c2.returncode == 0, c2.stdout + c2.stderr
        d2 = await _run_argus_task(ws2, ["deliver", "--title", "Python PR"], env=env2)
        assert d2.returncode == 0, d2.stdout + d2.stderr
        out2 = _parse_json_line(d2.stdout)
        assert len(prs2) == 1
        assert (
            _git_sync(bare2, "rev-parse", f"refs/heads/{task_branch(py_id)}")
            == out2["head_sha"]
        )
    finally:
        await relay2.stop()


@pytest.mark.skipif(
    shutil.which("gitleaks") is None,
    reason="gitleaks binary is required on PATH for real delivery regression",
)
async def test_guarded_delivery_of_a_dashboard_change_with_real_tools(
    tmp_path: Path,
) -> None:
    """Runs real pnpm exec biome check, pnpm typecheck, pnpm build."""
    web_id = "33333333-aaaa-4bbb-8ccc-000000000003"
    g_dir3, ws3, bare3, prs3, relay3 = await _prepare_bridged_workspace(
        tmp_path, web_id
    )
    relay3.start(0.05)
    try:
        (ws3 / "apps" / "dashboard" / "src" / "widget.ts").write_text(
            'export const label: string = "ready";\nexport const version = 2;\n'
        )
        env3 = _delivery_env(g_dir3)
        plan3 = subprocess.run(
            ["python3", "scripts/check_changed.py", "--plan"],
            cwd=ws3,
            env=env3,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "biome:" in plan3 and "tsc:" in plan3 and "dashboard build:" in plan3
        assert "pytest" not in plan3
        # Remove the test file import dependency so minimal fixture doesn't need vitest jsdom config,
        # while keeping real biome, tsc (pnpm typecheck), and dashboard build (pnpm build) running.
        (ws3 / "apps" / "dashboard" / "src" / "widget.test.ts").unlink()
        c3 = await _run_argus_task(
            ws3,
            ["commit", "--message", "feat(dashboard): bump widget version", "--all"],
            env=env3,
        )
        assert c3.returncode == 0, c3.stdout + c3.stderr
        d3 = await _run_argus_task(
            ws3, ["deliver", "--title", "Dashboard PR"], env=env3
        )
        assert d3.returncode == 0, d3.stdout + d3.stderr
        out3 = _parse_json_line(d3.stdout)
        assert len(prs3) == 1
        assert (
            _git_sync(bare3, "rev-parse", f"refs/heads/{task_branch(web_id)}")
            == out3["head_sha"]
        )
    finally:
        await relay3.stop()


async def test_negative_missing_gitleaks_and_pnpm_fail_clearly_before_publication(
    tmp_path: Path,
) -> None:
    """Negative cases: omitting `gitleaks` or `pnpm` from PATH causes `argus-task deliver`
    to fail closed with `pre_push_unavailable` before any branch push or PR creation."""
    # Case A: missing gitleaks blocks docs delivery before publication.
    tid_a = "44444444-aaaa-4bbb-8ccc-000000000004"
    g_a, ws_a, bare_a, prs_a, relay_a = await _prepare_bridged_workspace(
        tmp_path, tid_a
    )
    relay_a.start(0.05)
    try:
        (ws_a / "docs" / "guide.md").write_text("# Guide\n\nNo gitleaks test.\n")
        env_a = _delivery_env(g_a, path=_path_without(tmp_path, {"gitleaks"}))
        c_a = await _run_argus_task(
            ws_a,
            ["commit", "--message", "docs: edit guide", "--path", "docs/guide.md"],
            env=env_a,
        )
        assert c_a.returncode == 0, c_a.stdout + c_a.stderr
        d_a = await _run_argus_task(
            ws_a, ["deliver", "--title", "Should Fail"], env=env_a
        )
        assert d_a.returncode != 0
        err_a = _parse_json_line(d_a.stderr)["error"]
        assert err_a["code"] == "pre_push_unavailable"
        assert "gitleaks" in err_a["message"]
        assert prs_a == []
        assert (
            _git_sync(bare_a, "for-each-ref", f"refs/heads/{task_branch(tid_a)}") == ""
        )
    finally:
        await relay_a.stop()

    # Case B: missing pnpm blocks dashboard delivery with pre_push_unavailable before publication.
    tid_b = "55555555-aaaa-4bbb-8ccc-000000000005"
    g_b, ws_b, bare_b, prs_b, relay_b = await _prepare_bridged_workspace(
        tmp_path, tid_b
    )
    relay_b.start(0.05)
    try:
        (ws_b / "apps" / "dashboard" / "src" / "widget.ts").write_text(
            'export const label: string = "no-pnpm";\n'
        )
        env_b = _delivery_env(g_b, path=_path_without(tmp_path, {"pnpm"}))
        c_b = await _run_argus_task(
            ws_b,
            [
                "commit",
                "--message",
                "feat(dashboard): edit widget",
                "--path",
                "apps/dashboard/src/widget.ts",
            ],
            env=env_b,
        )
        assert c_b.returncode == 0, c_b.stdout + c_b.stderr
        d_b = await _run_argus_task(
            ws_b, ["deliver", "--title", "Should Fail No PNPM"], env=env_b
        )
        assert d_b.returncode != 0
        err_b = _parse_json_line(d_b.stderr)["error"]
        assert err_b["code"] == "pre_push_unavailable"
        assert "pnpm" in err_b["message"]
        assert prs_b == []
        assert (
            _git_sync(bare_b, "for-each-ref", f"refs/heads/{task_branch(tid_b)}") == ""
        )
    finally:
        await relay_b.stop()


async def test_full_check_fallback_runs_and_catches_missing_pnpm(
    tmp_path: Path,
) -> None:
    """Changing `package.json` triggers the full-check fallback (`make check` + `make build`),
    which succeeds when `uv` and `pnpm` are present and fails cleanly when `pnpm` is absent."""
    tid = "66666666-aaaa-4bbb-8ccc-000000000006"
    g_dir, ws, bare, prs, relay = await _prepare_bridged_workspace(tmp_path, tid)
    relay.start(0.05)
    try:
        pkg = json.loads((ws / "package.json").read_text())
        pkg["description"] = "trigger full-check fallback"
        (ws / "package.json").write_text(json.dumps(pkg, indent=2) + "\n")

        env = _delivery_env(g_dir)
        plan = subprocess.run(
            ["python3", "scripts/check_changed.py", "--plan"],
            cwd=ws,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "make check: make check" in plan and "make build: make build" in plan

        # With pnpm missing, full-check fallback fails clearly before push.
        env_no_pnpm = _delivery_env(g_dir, path=_path_without(tmp_path, {"pnpm"}))
        c = await _run_argus_task(
            ws,
            [
                "commit",
                "--message",
                "chore: touch package.json",
                "--path",
                "package.json",
            ],
            env=env,
        )
        assert c.returncode == 0, c.stdout + c.stderr
        d_fail = await _run_argus_task(
            ws, ["deliver", "--title", "Fallback Fail"], env=env_no_pnpm
        )
        assert d_fail.returncode != 0
        assert prs == []
        assert _git_sync(bare, "for-each-ref", f"refs/heads/{task_branch(tid)}") == ""

        # With full toolchain (including gitleaks when present), fallback passes and delivers.
        if shutil.which("gitleaks"):
            d_ok = await _run_argus_task(
                ws, ["deliver", "--title", "Fallback OK"], env=env
            )
            assert d_ok.returncode == 0, d_ok.stdout + d_ok.stderr
            assert len(prs) == 1
    finally:
        await relay.stop()


# Records what it was given and what the sandbox lets it do, then gates on the tree. The log
# is Git-ignored, so the worktree stays clean. In Node, the strictest reader of its stdin: in
# the Codex sandbox it takes a socket for an empty input.
_SANDBOX_HOOK = """#!/usr/bin/env node
const fs = require("node:fs");
const attempt = (path) => {
  try { fs.writeFileSync(path, "x"); return "allowed"; } catch (e) { return e.code; }
};
const connect = () => new Promise((settle) => {
  try {
    require("node:net").connect(PROBE_PORT, "127.0.0.1")
      .on("connect", () => settle("allowed")).on("error", (e) => settle(e.code));
  } catch (e) { settle(e.code); }
});
let stdin = "";
process.stdin.on("data", (d) => { stdin += d; }).on("end", async () => {
  fs.appendFileSync("hook.jsonl", JSON.stringify({
    args: process.argv.slice(2),
    stdin,
    cwd: process.cwd(),
    uid: process.getuid(),
    write_git: attempt(".git/hook-probe"),
    write_outside: attempt(PROBE_FILE),
    connect: await connect(),
    env: Object.keys(process.env).filter((k) => process.env[k].includes("canary")),
  }) + String.fromCharCode(10));
  if (fs.existsSync("docs/blocked.md")) {
    console.error("gate: docs/blocked.md must not be pushed");
    process.exit(1);
  }
  process.exit(0);
});
"""


def _codex_sandbox(bridge: Path, home: Path) -> list[str]:
    """`codex sandbox` with the settings the Codex adapter writes for a writable task."""
    home.mkdir()
    return [
        "env",
        f"CODEX_HOME={home}",
        "codex",
        "sandbox",
        "-c",
        'sandbox_mode="workspace-write"',
        "-c",
        f"sandbox_workspace_write.writable_roots={json.dumps([str(bridge)])}",
        "--",
    ]


def _codex_sandbox_works() -> bool:
    if shutil.which("codex") is None:
        return False
    probe = subprocess.run(
        ["codex", "sandbox", "--", "true"], capture_output=True, check=False
    )
    return probe.returncode == 0


@pytest.mark.skipif(
    shutil.which("gitleaks") is None,
    reason="gitleaks binary is required on PATH for real delivery regression",
)
@pytest.mark.parametrize("sandbox", ["landlock-seccomp", "codex"])
async def test_repository_pre_push_hook_runs_only_inside_the_sandbox(
    tmp_path: Path, sandbox: str
) -> None:
    """A bridged deliver, sandboxed by the kernel, with the real host relay outside: the hook
    gets Git's input for a new, an existing and a rebased branch, cannot write `.git`, write
    outside the workspace or reach the network, and a failure publishes nothing."""
    if sandbox == "codex" and not _codex_sandbox_works():
        pytest.skip("needs the codex CLI and unprivileged user namespaces")
    reached = asyncio.Event()
    listener = await asyncio.start_server(
        lambda _r, w: (reached.set(), w.close()), "127.0.0.1", 0
    )
    # Not under the temporary directory, which the Codex sandbox leaves writable.
    outside = REPO_ROOT / f".hook-probe-{tmp_path.name}"
    hook = _SANDBOX_HOOK.replace(
        "PROBE_PORT", str(listener.sockets[0].getsockname()[1])
    ).replace("PROBE_FILE", json.dumps(str(outside)))
    tid = "77777777-aaaa-4bbb-8ccc-000000000007"
    g_dir, ws, bare, prs, relay = await _prepare_bridged_workspace(tmp_path, tid, hook)
    with (ws / ".git" / "info" / "exclude").open("a") as fh:
        fh.write("hook.jsonl\n")
    bridge = git_bridge_path(g_dir)
    ref = f"refs/heads/{task_branch(tid)}"
    if sandbox == "codex":
        prefix = _codex_sandbox(bridge, tmp_path / "codex-home")
    else:
        launcher = tmp_path / "sandbox.py"
        launcher.write_text(SECCOMP_LANDLOCK_EXEC)
        writable = [str(p) for p in ws.iterdir() if p.name != ".git"]
        (ws / "hook.jsonl").touch()
        writable += [str(ws / "hook.jsonl"), str(ws / "docs"), str(bridge)]
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        prefix = [sys.executable, str(launcher), *writable, str(scratch), "/dev", "--"]
    env = _delivery_env(g_dir) | {
        "HTTPS_PROXY": "http://lease:canary@127.0.0.1:9",
        "ARGUS_PROXY_TOKEN_ENGINE": "canary",
        "ARGUS_MERGE_AUTH_KEY": "canary",
        "GITHUB_TOKEN": "canary",
    }
    if sandbox != "codex":
        env["TMPDIR"] = str(tmp_path / "scratch")

    async def commit(name: str) -> str:
        (ws / "docs" / name).write_text(f"# {name}\n")
        res = await _run_argus_task(
            ws, ["commit", "--message", f"docs: add {name}", "--all"], env=env
        )
        assert res.returncode == 0, res.stdout + res.stderr
        return _parse_json_line(res.stdout)["sha"]

    async def deliver() -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(
            subprocess.run,
            [*prefix, "node", str(ARGUS_TASK_MJS), "deliver"],
            cwd=ws,
            env=env,
            capture_output=True,
            text=True,
        )

    def runs() -> list[dict[str, Any]]:
        return [json.loads(ln) for ln in (ws / "hook.jsonl").read_text().splitlines()]

    def remote() -> str:
        return _git_sync(bare, "for-each-ref", "--format=%(objectname)", ref)

    relay.start(0.05)
    try:
        # A new branch.
        head = await commit("one.md")
        res = await deliver()
        assert res.returncode == 0, res.stdout + res.stderr
        out = _parse_json_line(res.stdout)
        assert out["repository_hook"]["status"] == "passed"
        assert remote() == out["head_sha"] == head
        denied = {"EPERM", "EACCES", "EROFS", "ECONNREFUSED"}
        run = runs()[-1]
        assert run["args"] == ["origin", REPO_URL]
        assert run["stdin"] == f"{ref} {head} {ref} {'0' * 40}\n"
        assert run["cwd"] == os.path.realpath(ws)
        assert run["uid"] == os.getuid() != 0
        assert run["write_git"] in denied
        assert run["write_outside"] in denied
        assert run["connect"] in denied
        assert run["env"] == []

        # An existing branch whose hook fails: nothing moves, whatever is retried.
        await commit("blocked.md")
        for _ in range(2):
            res = await deliver()
            assert res.returncode == 12, res.stdout + res.stderr
            failed = _parse_json_line(res.stdout)
            assert failed["check"] == ".githooks/pre-push"
            assert "must not be pushed" in failed["output_tail"]
            assert remote() == head
        assert len(runs()) == 3  # an earlier receipt or result never answers for a run

        # The base moves and the fix lands: the hook sees the rebased commit and old head.
        tree = _git_sync(bare, "rev-parse", "main^{tree}")
        base = _git_sync(bare, "commit-tree", tree, "-p", "main", "-m", "base moves")
        _git_sync(bare, "update-ref", "refs/heads/main", base)
        (ws / "docs" / "blocked.md").unlink()
        fixed = await commit("two.md")
        res = await deliver()
        assert res.returncode == 0, res.stdout + res.stderr
        out = _parse_json_line(res.stdout)
        assert out["rebased"] is True and out["head_sha"] != fixed
        assert runs()[-1]["stdin"] == f"{ref} {out['head_sha']} {ref} {head}\n"
        assert remote() == out["head_sha"]
        assert len(prs) == 1

        # Attribution is still the Argus hook's, in the checkout and on the host.
        hooks_path = _git_sync(ws, "config", "--get", "core.hooksPath")
        assert hooks_path == WORKER_GIT_HOOKS_PATH
        (ws / "docs" / "three.md").write_text("# Three\n")
        trailer = "docs: three\n\nCo-Authored-By: A <a@example.invalid>"
        res = await _run_argus_task(
            ws, ["commit", "--message", trailer, "--all"], env=env
        )
        assert _parse_json_line(res.stderr)["error"]["code"] == (
            "commit_coauthor_trailer"
        )
        assert not reached.is_set()
        assert not outside.exists()
    finally:
        outside.unlink(missing_ok=True)
        listener.close()
        await relay.stop()
