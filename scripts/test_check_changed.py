import os
import subprocess
import sys
from pathlib import Path

import check_changed as cc
import pytest

API = "apps/api/src/argus_api/"
FILES = {
    f"{API}__init__.py": "",
    f"{API}core.py": "X = 1\n",
    f"{API}mid.py": "from argus_api import core\n",
    f"{API}sub/__init__.py": "",
    f"{API}sub/leaf.py": "from ..mid import X\n",
    f"{API}routes.py": "from fastapi import APIRouter\nrouter = APIRouter()\n",
    "apps/api/tests/test_leaf.py": "from argus_api.sub.leaf import X\n",
    "apps/api/tests/test_other.py": "def test_a() -> None: ...\n",
    "apps/dashboard/src/a.ts": "export const a = 1\n",
    "apps/dashboard/src/b.ts": "import { a } from './a'\n",
    "apps/dashboard/src/b.test.ts": "import { a } from './b.js'\n",
    "apps/dashboard/src/c.test.ts": "import { x } from '@argus/api-client'\n",
    "packages/api-client/src/index.ts": "export const x = 1\n",
    "scripts/check_changed.py": "",
}


@pytest.fixture(autouse=True)
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Materialize FILES in a temp root so existence checks and file reads see them."""
    for name, text in FILES.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(cc, "ROOT", tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def quiet_path_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real path check needs a real merge base; tests of the runner stub it."""
    monkeypatch.setattr(cc, "PATH_CHECK", cc.Step("path check", ("true",), 5))
    monkeypatch.setattr(cc, "PATH_CHECK_ALL", cc.Step("path check", ("true",), 5))


def steps_for(changed: list[str], cpus: int = 8) -> list[str]:
    return [s.name for s in cc.plan(changed, sorted(FILES), cc.Graph(FILES), cpus)]


def test_import_graph_follows_absolute_relative_and_package_imports() -> None:
    graph = cc.Graph(FILES)
    assert graph.dependents([f"{API}core.py"]) >= {
        f"{API}mid.py",
        f"{API}sub/leaf.py",
        "apps/api/tests/test_leaf.py",
    }
    assert "apps/api/tests/test_other.py" not in graph.dependents([f"{API}core.py"])
    # importing argus_api.mid runs argus_api/__init__.py, so its importers are affected too
    assert f"{API}mid.py" in cc.Graph(FILES).dependents([f"{API}__init__.py"])


def test_ts_graph_resolves_specifiers_and_workspace_alias() -> None:
    graph = cc.Graph(FILES)
    assert graph.dependents(["apps/dashboard/src/a.ts"]) >= {
        "apps/dashboard/src/b.ts",
        "apps/dashboard/src/b.test.ts",
    }
    assert "apps/dashboard/src/c.test.ts" in graph.dependents(
        ["packages/api-client/src/index.ts"]
    )


def test_docs_only_runs_only_docs_validation() -> None:
    assert steps_for(["docs/README.md"]) == ["validate docs"]
    assert steps_for(["docs/specs/home.spec.md"]) == ["validate docs", "check specs"]
    assert steps_for(["docs/drafts/README.md"]) == ["validate docs", "check specs"]


def test_launcher_change_runs_its_python_test() -> None:
    steps = cc.plan(["deploy/argus"], sorted(FILES), cc.Graph(FILES), 8)
    assert [s.name for s in steps] == ["pytest (1 files)"]
    assert "scripts/test_launcher.py" in steps[0].cmd


def test_dashboard_only_never_runs_pytest_or_python_tools() -> None:
    steps = cc.plan(["apps/dashboard/src/a.ts"], sorted(FILES), cc.Graph(FILES), 8)
    assert [s.name for s in steps] == ["biome", "tsc", "vitest", "dashboard build"]
    vitest = steps[2]
    assert "src/b.test.ts" in vitest.cmd and "src/c.test.ts" not in vitest.cmd
    # vitest stays within its CPU budget: its default (a worker per core) next to
    # pytest and tsc oversubscribed the machine and timed slow tests out.
    assert f"--maxWorkers={vitest.weight}" in vitest.cmd


def test_api_client_change_runs_openapi_and_dashboard_tests_not_pytest() -> None:
    names = steps_for(["packages/api-client/openapi.json"])
    assert "openapi check" in names and "tsc" in names
    assert not any(n.startswith("pytest") for n in names)


@pytest.mark.parametrize(
    "path",
    [
        "uv.lock",
        "pnpm-lock.yaml",
        "apps/api/pyproject.toml",
        "apps/dashboard/package.json",
    ],
)
def test_lock_and_manifest_changes_run_full_check_and_build(path: str) -> None:
    assert steps_for([path, "docs/README.md"]) == ["make check", "make build"]


def test_migration_runs_preflight_and_full_suite() -> None:
    names = steps_for([f"{API}db/migrations/0066_x.sql"])
    assert names == ["pytest (full suite)", "migration preflight"]


def test_python_source_runs_tests_importing_it_plus_lint_ty_openapi() -> None:
    changed = [f"{API}routes.py", f"{API}sub/leaf.py"]
    steps = {s.name: s for s in cc.plan(changed, sorted(FILES), cc.Graph(FILES), 8)}
    assert steps.keys() == {
        "pytest (1 files)",
        "ruff check",
        "ruff format",
        "ty",
        "openapi check",
    }
    pytest_cmd = steps["pytest (1 files)"].cmd
    assert "apps/api/tests/test_leaf.py" in pytest_cmd
    assert "worksteal" in pytest_cmd
    assert "apps/api/tests/test_other.py" not in pytest_cmd


def test_test_beside_changed_module_runs_without_importing_it() -> None:
    steps = cc.plan(
        ["apps/api/src/argus_api/other.py"], sorted(FILES), cc.Graph(FILES), 8
    )
    assert "apps/api/tests/test_other.py" in steps[0].cmd


def test_scripts_python_is_linted_but_has_no_ty_or_openapi_step() -> None:
    assert steps_for(["scripts/check_changed.py"]) == ["ruff check", "ruff format"]


def test_conftest_change_runs_whole_suite() -> None:
    files = {**FILES, "apps/api/tests/conftest.py": ""}
    names = [
        s.name
        for s in cc.plan(
            ["apps/api/tests/conftest.py"], sorted(files), cc.Graph(files), 8
        )
    ]
    assert "pytest (full suite)" in names


def test_merge_base_missing_in_repo_without_origin_main(
    tmp_path: Path, monkeypatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    with (tmp_path / ".git" / "config").open("a") as f:
        f.write("[user]\n\tname = t\n\temail = t@t\n")
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        check=True,
    )
    assert cc.merge_base() is None


def test_main_falls_back_to_full_check_without_merge_base(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cc, "merge_base", lambda ref="origin/main": None)
    assert cc.main(["--plan"]) == 0
    out = capsys.readouterr().out
    assert (
        "running the full check" in out and "make check" in out and "make build" in out
    )


def test_rerun_on_same_files_after_pass_skips_steps(
    monkeypatch, tmp_path, capsys
) -> None:
    step = cc.Step("validate docs", ("true",), 5)
    ran: list[list[cc.Step]] = []

    def fake_run(steps: list[cc.Step], budget: int) -> list[cc.Result]:
        ran.append(steps)
        return [cc.Result(s, "ok", 0.0) for s in steps]

    monkeypatch.setattr(cc, "merge_base", lambda ref="origin/main": "b" * 40)
    monkeypatch.setattr(cc, "changed_files", lambda base: ["docs/README.md"])
    monkeypatch.setattr(cc, "fingerprint", lambda base, changed: "k1")
    monkeypatch.setattr(cc, "read_graph_files", dict)
    monkeypatch.setattr(cc, "plan", lambda *a: [step])
    monkeypatch.setattr(cc, "passed_file", lambda: tmp_path / "passed")
    monkeypatch.setattr(cc, "run_steps", fake_run)
    assert cc.main([]) == 0 and len(ran) == 1
    capsys.readouterr()
    assert cc.main([]) == 0 and len(ran) == 1
    assert "already passed: validate docs" in capsys.readouterr().out
    monkeypatch.setattr(cc, "fingerprint", lambda base, changed: "k2")
    assert cc.main([]) == 0 and len(ran) == 2


def test_path_check_runs_even_when_the_pass_record_matches(
    monkeypatch, tmp_path, capsys
) -> None:
    step = cc.Step("s", ("true",), 5)
    monkeypatch.setattr(cc, "merge_base", lambda ref="origin/main": "b" * 40)
    monkeypatch.setattr(cc, "changed_files", lambda base: ["docs/README.md"])
    monkeypatch.setattr(cc, "fingerprint", lambda base, changed: "k1")
    monkeypatch.setattr(cc, "read_graph_files", dict)
    monkeypatch.setattr(cc, "plan", lambda *a: [step])
    monkeypatch.setattr(cc, "passed_file", lambda: tmp_path / "passed")
    assert cc.main([]) == 0  # records the pass
    monkeypatch.setattr(
        cc,
        "PATH_CHECK",
        cc.Step(
            "path check",
            (
                sys.executable,
                "-c",
                "print('pr-body.txt: root-file: x'); raise SystemExit(1)",
            ),
            5,
        ),
    )
    assert cc.main([]) == 1
    assert "pr-body.txt: root-file" in capsys.readouterr().out
    assert cc.main(["--plan"]) == 0
    assert "path check:" in capsys.readouterr().out


def test_failed_run_is_not_recorded(monkeypatch, tmp_path) -> None:
    step = cc.Step("s", ("false",), 5)
    monkeypatch.setattr(cc, "merge_base", lambda ref="origin/main": "b" * 40)
    monkeypatch.setattr(cc, "changed_files", lambda base: ["docs/README.md"])
    monkeypatch.setattr(cc, "fingerprint", lambda base, changed: "k1")
    monkeypatch.setattr(cc, "read_graph_files", dict)
    monkeypatch.setattr(cc, "plan", lambda *a: [step])
    monkeypatch.setattr(cc, "passed_file", lambda: tmp_path / "passed")
    assert cc.main([]) == 1
    assert not (tmp_path / "passed").exists()


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real checkout with origin/main at its first commit and one changed docs file."""
    root = tmp_path / "checkout"
    root.mkdir()

    def run(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    run("init", "-q", "-b", "main")
    with (root / ".git" / "config").open("a") as f:
        f.write("[user]\n\tname = t\n\temail = t@t\n")
    (root / "docs").mkdir()
    (root / "docs" / "a.md").write_text("a\n")
    run("add", "docs/a.md")
    run("commit", "-q", "-m", "init")
    run("update-ref", "refs/remotes/origin/main", "HEAD")
    (root / "docs" / "a.md").write_text("a\nchanged\n")
    run("commit", "-qam", "docs: change")
    monkeypatch.setattr(cc, "ROOT", root)
    return root


@pytest.fixture
def counted_runs(monkeypatch: pytest.MonkeyPatch) -> list[list[cc.Step]]:
    """Every step batch the runner was asked to run; each step passes."""
    ran: list[list[cc.Step]] = []

    def fake_run(steps: list[cc.Step], budget: int) -> list[cc.Result]:
        ran.append(steps)
        return [cc.Result(s, "ok", 0.0) for s in steps]

    monkeypatch.setattr(cc, "run_steps", fake_run)
    return ran


def test_pass_record_lives_in_the_git_dir_and_tracks_content(
    git_repo: Path, counted_runs, capsys
) -> None:
    record = cc.passed_file()
    assert record == git_repo / ".git" / "argus-checked-changes"
    assert cc.main([]) == 0 and len(counted_runs) == 1
    assert record.read_text().endswith("\tvalidate docs\n")
    capsys.readouterr()
    assert cc.main([]) == 0 and len(counted_runs) == 1
    assert "already passed: validate docs" in capsys.readouterr().out
    # Stale evidence: the same files with other content are checked again.
    (git_repo / "docs" / "a.md").write_text("a\nother\n")
    assert cc.main([]) == 0 and len(counted_runs) == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_read_only_git_dir_keeps_a_passed_gate_and_checks_again(
    git_repo: Path, counted_runs, capsys
) -> None:
    """Native Codex mounts .git read-only: the pass cannot be recorded, the gate still passes."""
    git_dir = git_repo / ".git"
    git_dir.chmod(0o555)
    try:
        assert cc.main([]) == 0
        out = capsys.readouterr().out
        assert "pass record not stored (the git dir is read-only)" in out
        assert not (git_dir / "argus-checked-changes").exists()
        assert cc.main([]) == 0 and len(counted_runs) == 2
    finally:
        git_dir.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_read_only_git_dir_still_fails_a_failed_check(
    git_repo: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(
        cc,
        "run_steps",
        lambda steps, budget: [cc.Result(s, "FAILED", 0.0) for s in steps],
    )
    git_dir = git_repo / ".git"
    git_dir.chmod(0o555)
    try:
        assert cc.main([]) == 1
        assert "FAILED -> validate docs" in capsys.readouterr().err
    finally:
        git_dir.chmod(0o755)


def test_symlinked_pass_record_is_neither_read_nor_written(
    git_repo: Path, counted_runs, tmp_path: Path, capsys
) -> None:
    """A record that points outside the git dir (say, a writable file) is not evidence."""
    record = cc.passed_file()
    assert cc.main([]) == 0  # a real pass, to learn the key
    forged = tmp_path / "forged"
    forged.write_text(record.read_text())
    record.unlink()
    record.symlink_to(forged)
    capsys.readouterr()
    assert cc.main([]) == 0 and len(counted_runs) == 2
    assert "the record is a symlink; refused" in capsys.readouterr().out
    assert forged.read_text().count("\n") == 1


def test_pass_record_outside_the_git_dir_is_refused(
    git_repo: Path, monkeypatch, tmp_path: Path
) -> None:
    real_git = cc.git
    outside = tmp_path / "elsewhere" / "argus-checked-changes"

    def fake_git(*args: str, check: bool = True) -> str:
        if args[:2] == ("rev-parse", "--git-path"):
            return str(outside)
        return real_git(*args, check=check)

    monkeypatch.setattr(cc, "git", fake_git)
    assert cc.passed_file() is None
    assert cc.read_record(None, "k") is None
    assert cc.write_record(None, "k\ts\n") == "the record path is outside the git dir"


def test_pass_record_matches_only_a_whole_key(tmp_path: Path) -> None:
    record = tmp_path / "argus-checked-changes"
    record.write_text("k1\tvalidate docs\nk2x\tother\nbroken\n")
    assert cc.read_record(record, "k1") == "validate docs"
    assert cc.read_record(record, "k2") is None
    assert cc.read_record(record, "broken") is None


def test_step_timeout_kills_and_reports_failure() -> None:
    hang = cc.Step("hang", (sys.executable, "-c", "import time; time.sleep(600)"), 0.5)
    [res] = cc.run_steps([hang], 2)
    assert res.status == "TIMEOUT" and "killed after" in res.output


def test_run_steps_reports_exit_status_and_output(capsys) -> None:
    ok = cc.Step("ok", (sys.executable, "-c", "print('hi')"), 30)
    bad = cc.Step("bad", (sys.executable, "-c", "raise SystemExit(3)"), 30)
    results = {r.step.name: r.status for r in cc.run_steps([ok, bad], 1)}
    assert results == {"ok": "ok", "bad": "FAILED"}
    assert "=== ok: ok" in capsys.readouterr().out


def test_budget_comes_from_cpu_count_and_can_be_overridden(monkeypatch) -> None:
    monkeypatch.delenv("ARGUS_CHECK_JOBS", raising=False)
    monkeypatch.setattr(cc.os, "cpu_count", lambda: 6)
    assert cc.budget_from_env() == 6
    monkeypatch.setenv("ARGUS_CHECK_JOBS", "2")
    assert cc.budget_from_env() == 2


def test_missing_binary_reports_missing_without_deadlock_or_false_pass(capsys) -> None:
    missing = cc.Step("biome", ("nonexistent-argus-tool-xyz", "check"), 30, weight=2)
    ok = cc.Step("ok", (sys.executable, "-c", "print('still-runs')"), 30, weight=1)
    results = {r.step.name: r for r in cc.run_steps([missing, ok], budget=2)}
    assert results["biome"].status == "MISSING"
    assert "nonexistent-argus-tool-xyz: not found on PATH" in results["biome"].output
    assert results["ok"].status == "ok"
    out = capsys.readouterr().out
    assert "=== biome: MISSING" in out


def test_full_check_fallback_requires_make_check_and_build_tools(monkeypatch) -> None:
    # Lockfile/manifest changes and missing merge base both fall back to make check + make build.
    for manifest in ("uv.lock", "pnpm-lock.yaml", "pyproject.toml", "package.json"):
        steps = cc.plan([manifest], [manifest], cc.Graph({}), cpus=4)
        assert [s.cmd for s in steps] == [("make", "check"), ("make", "build")]
    # Missing binary on a fallback step causes main() to fail with exit 1, never exit 0.
    monkeypatch.setattr(cc, "merge_base", lambda: None)
    monkeypatch.setattr(
        cc,
        "PATH_CHECK_ALL",
        cc.Step("path check", (sys.executable, "-c", "pass"), 30),
    )
    res = cc.run_step(cc.Step("make check", ("nonexistent-make-xyz", "check"), 30))
    assert res.status == "MISSING"
    assert "nonexistent-make-xyz: not found on PATH" in res.output
