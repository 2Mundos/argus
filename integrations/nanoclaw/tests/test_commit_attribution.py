"""Commit-attribution enforcement (worker-lifecycle 3.8, commit_attribution.py)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ENGINES = Path(__file__).resolve().parents[3] / "packages" / "worker-tools" / "engines"
MODULE = ENGINES / "commit_attribution.py"
PRODUCTION_HOOKS = "/usr/local/lib/argus/git-hooks"
PRODUCTION_GIT = "/usr/local/lib/argus/bin/git"

spec = importlib.util.spec_from_file_location("commit_attribution", MODULE)
assert spec and spec.loader
attribution = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = attribution
spec.loader.exec_module(attribution)

GUARD = ENGINES / "command_guard.py"
gspec = importlib.util.spec_from_file_location("command_guard", GUARD)
assert gspec and gspec.loader
guard = importlib.util.module_from_spec(gspec)
gspec.loader.exec_module(guard)

ARGUS_GIT = ENGINES / "argus-git"
HOOK = ENGINES / "git-hooks" / "commit-msg"
REAL = "/usr/bin/git" if Path("/usr/bin/git").exists() else shutil.which("git")


def _env() -> dict[str, str]:
    return {
        **os.environ,
        "ARGUS_GIT_AUTHOR_NAME": "Test Author",
        "ARGUS_GIT_AUTHOR_EMAIL": "test@example.invalid",
        "ARGUS_ATTRIBUTION_TEST_HOOKS": "1",
        "ARGUS_GIT_REAL": REAL,
        "ARGUS_COMMIT_ATTRIBUTION_PY": str(MODULE),
    }


def _run_git(
    cwd: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(ARGUS_GIT), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "message",
    [
        "feat: ok\n\nSigned-off-by: alice@example.com",
        "fix: mention Co-Authored-By in prose without a trailer line",
        "Subject only",
    ],
)
def test_allows_normal_messages(message: str) -> None:
    assert attribution.check_message(message) is None


@pytest.mark.parametrize(
    "message",
    [
        "feat: x\n\nCo-Authored-By: Bot <bot@example.com>",
        "Co-authored-by: someone",
        "Subject\n\nHelped-by: alice",
        "Subject\n\nCO-AUTHORED-BY: Bot <b@e.com>",
    ],
)
def test_rejects_attribution_trailers(message: str) -> None:
    assert attribution.check_message(message) is not None


def test_workspace_hooks_path_matches_image() -> None:
    workspace = (Path(__file__).resolve().parents[1] / "argus-workspace.ts").read_text()
    assert 'WORKER_GIT_HOOKS_PATH = "/usr/local/lib/argus/git-hooks"' in workspace
    assert PRODUCTION_HOOKS == "/usr/local/lib/argus/git-hooks"


def test_commit_argv_with_message_flag() -> None:
    assert attribution.check_commit_argv(["commit", "-m", "ok"]) is None
    err = attribution.check_commit_argv(["commit", "-m", "x\n\nCo-Authored-By: a"])
    assert err and "Co-Authored-By" in err


def test_bash_git_commit_blocked_by_command_guard() -> None:
    assert guard.check('git commit -m "x\n\nCo-Authored-By: a"') == (
        "commit_coauthor_trailer"
    )


def test_git_c_global_options(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=repo, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=repo, check=True)
    (repo / "a").write_text("1\n")
    subprocess.run([REAL, "add", "a"], cwd=repo, check=True)
    env = _env()
    bad = _run_git(repo, env, "-C", str(repo), "commit", "-m", "x\n\nCo-Authored-By: z")
    assert bad.returncode != 0
    good = _run_git(repo, env, "-C", str(repo), "commit", "-m", "ok")
    assert good.returncode == 0, good.stderr


def test_push_all_fails_closed(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    err = attribution.check_push(str(repo), ["git", "push", "--all"])
    assert err and "--all" in err


def test_push_with_unreachable_remote_fails_closed(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        [REAL, "remote", "add", "origin", "https://127.0.0.1:9/nope.git"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=repo, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=repo, check=True)
    (repo / "f").write_text("x\n")
    subprocess.run([REAL, "add", "f"], cwd=repo, check=True)
    subprocess.run([REAL, "commit", "-m", "ok"], cwd=repo, check=True)
    err = attribution.check_push(str(repo), ["git", "push", "-u", "origin", "main"])
    assert err and err.startswith("Argus")


def test_new_branch_push_ignores_old_bad_on_main(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    bare = tmp_path / "remote.git"
    subprocess.run([REAL, "init", "--bare", str(bare)], check=True, capture_output=True)
    origin = tmp_path / "origin"
    subprocess.run(
        [REAL, "clone", str(bare), str(origin)], check=True, capture_output=True
    )
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=origin, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=origin, check=True)
    (origin / "f").write_text("1\n")
    subprocess.run([REAL, "add", "f"], cwd=origin, check=True)
    subprocess.run(
        [REAL, "commit", "--no-verify", "-m", "legacy\n\nCo-Authored-By: old"],
        cwd=origin,
        check=True,
    )
    subprocess.run([REAL, "branch", "-M", "main"], cwd=origin, check=True)
    subprocess.run([REAL, "push", "-u", "origin", "main"], cwd=origin, check=True)
    subprocess.run([REAL, "checkout", "-b", "feature"], cwd=origin, check=True)
    (origin / "f").write_text("2\n")
    subprocess.run([REAL, "add", "f"], cwd=origin, check=True)
    subprocess.run([REAL, "commit", "-m", "new work"], cwd=origin, check=True)
    env = _env()
    push = _run_git(origin, env, "push", "-u", "origin", "feature")
    assert push.returncode == 0, push.stderr


def test_git_wrapper_hook_and_outgoing_push(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    bare = tmp_path / "remote.git"
    subprocess.run([REAL, "init", "--bare", str(bare)], check=True, capture_output=True)
    clone = tmp_path / "clone"
    subprocess.run(
        [REAL, "clone", str(bare), str(clone)], check=True, capture_output=True
    )
    branch = subprocess.run(
        [REAL, "symbolic-ref", "--short", "HEAD"],
        cwd=clone,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=clone, check=True
    )
    subprocess.run([REAL, "config", "user.name", "Worker"], cwd=clone, check=True)
    subprocess.run(
        [REAL, "config", "core.hooksPath", str(ENGINES / "git-hooks")],
        cwd=clone,
        check=True,
    )
    env = _env()
    msg = tmp_path / "msg"
    msg.write_text("bad\n\nCo-Authored-By: x\n")
    hook = subprocess.run(
        [str(HOOK), str(msg)], env=env, capture_output=True, text=True
    )
    assert hook.returncode != 0
    msg.write_text("ok\n")
    assert subprocess.run([str(HOOK), str(msg)], env=env).returncode == 0

    (clone / "f").write_text("a\n")
    subprocess.run([REAL, "add", "f"], cwd=clone, check=True)
    bad = _run_git(clone, env, "commit", "-m", "bad\n\nCo-Authored-By: x")
    assert bad.returncode != 0
    good = _run_git(clone, env, "commit", "-m", "good")
    assert good.returncode == 0, good.stderr
    assert _run_git(clone, env, "push", "-u", "origin", branch).returncode == 0

    (clone / "f").write_text("b\n")
    subprocess.run([REAL, "add", "f"], cwd=clone, check=True)
    subprocess.run(
        [REAL, "commit", "--no-verify", "-m", "second\n\nCo-Authored-By: y"],
        cwd=clone,
        check=True,
    )
    push2 = _run_git(clone, env, "push", "origin", branch)
    assert push2.returncode != 0
    assert "Argus rejects" in push2.stderr


def test_divergent_push_rejects_only_outgoing_bad_commit(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    bare = tmp_path / "remote.git"
    subprocess.run([REAL, "init", "--bare", str(bare)], check=True, capture_output=True)
    origin = tmp_path / "origin"
    subprocess.run(
        [REAL, "clone", str(bare), str(origin)], check=True, capture_output=True
    )
    subprocess.run([REAL, "config", "user.email", "a@e.com"], cwd=origin, check=True)
    subprocess.run([REAL, "config", "user.name", "A"], cwd=origin, check=True)
    (origin / "f").write_text("1\n")
    subprocess.run([REAL, "add", "f"], cwd=origin, check=True)
    subprocess.run([REAL, "commit", "-m", "base"], cwd=origin, check=True)
    subprocess.run([REAL, "branch", "-M", "main"], cwd=origin, check=True)
    subprocess.run([REAL, "push", "-u", "origin", "main"], cwd=origin, check=True)
    subprocess.run(
        [REAL, "clone", str(bare), str(tmp_path / "worker")],
        check=True,
        capture_output=True,
    )
    worker = tmp_path / "worker"
    subprocess.run([REAL, "pull", "origin", "main"], cwd=worker, check=True)
    subprocess.run([REAL, "config", "user.email", "w@e.com"], cwd=worker, check=True)
    subprocess.run([REAL, "config", "user.name", "W"], cwd=worker, check=True)
    (worker / "f").write_text("2\n")
    subprocess.run([REAL, "add", "f"], cwd=worker, check=True)
    subprocess.run(
        [REAL, "commit", "--no-verify", "-m", "bad\n\nCo-Authored-By: diverge"],
        cwd=worker,
        check=True,
    )
    env = _env()
    push = _run_git(worker, env, "push", "origin", "main")
    assert push.returncode != 0


def test_real_git_ignores_env_override_without_test_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ARGUS_ATTRIBUTION_TEST_HOOKS", raising=False)
    monkeypatch.setenv("ARGUS_GIT_REAL", "/tmp/evil-git")
    assert attribution.real_git() == "/usr/bin/git"


def test_git_dir_without_work_tree_fails_closed(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    env = _env()
    bad = _run_git(
        repo,
        env,
        "--git-dir",
        str(repo / ".git"),
        "commit",
        "-m",
        "ok",
    )
    assert bad.returncode != 0
    assert "work-tree" in bad.stderr


def test_push_multiple_refspecs_and_alternate_remote(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    bare = tmp_path / "remote.git"
    subprocess.run([REAL, "init", "--bare", str(bare)], check=True, capture_output=True)
    clone = tmp_path / "clone"
    subprocess.run(
        [REAL, "clone", str(bare), str(clone)], check=True, capture_output=True
    )
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=clone, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=clone, check=True)
    subprocess.run([REAL, "checkout", "-b", "main"], cwd=clone, check=True)
    (clone / "f").write_text("1\n")
    subprocess.run([REAL, "add", "f"], cwd=clone, check=True)
    subprocess.run([REAL, "commit", "-m", "base"], cwd=clone, check=True)
    subprocess.run([REAL, "checkout", "-b", "feature"], cwd=clone, check=True)
    (clone / "f").write_text("2\n")
    subprocess.run([REAL, "add", "f"], cwd=clone, check=True)
    subprocess.run([REAL, "commit", "-m", "feature work"], cwd=clone, check=True)
    subprocess.run(
        [REAL, "remote", "add", "upstream", str(bare)], cwd=clone, check=True
    )
    env = _env()
    push = _run_git(
        clone,
        env,
        "push",
        "-u",
        "upstream",
        "main",
        "feature",
    )
    assert push.returncode == 0, push.stderr


def test_wrapper_rejects_commit_no_verify(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=repo, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=repo, check=True)
    (repo / "a").write_text("1\n")
    subprocess.run([REAL, "add", "a"], cwd=repo, check=True)
    env = _env()
    bad = _run_git(repo, env, "commit", "--no-verify", "-m", "ok")
    assert bad.returncode != 0
    assert "no-verify" in bad.stderr


def test_tag_push_fails_when_commit_already_on_remote_main(tmp_path: Path) -> None:
    """Reproduce review bypass: tag refspec must not skip attribution scanning."""
    if not REAL:
        pytest.skip("git not installed")
    bare = tmp_path / "remote.git"
    subprocess.run([REAL, "init", "--bare", str(bare)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(
        [REAL, "clone", str(bare), str(repo)], check=True, capture_output=True
    )
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=repo, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=repo, check=True)
    subprocess.run([REAL, "checkout", "-b", "main"], cwd=repo, check=True)
    (repo / "f").write_text("1\n")
    subprocess.run([REAL, "add", "f"], cwd=repo, check=True)
    subprocess.run(
        [REAL, "commit", "--no-verify", "-m", "legacy\n\nCo-Authored-By: on-main"],
        cwd=repo,
        check=True,
    )
    subprocess.run([REAL, "push", "-u", "origin", "main"], cwd=repo, check=True)
    subprocess.run([REAL, "tag", "vbad"], cwd=repo, check=True)
    env = _env()
    # The exemption is about the destination, not the tag's contents: the same
    # tag is refused toward a network remote and accepted toward the local bare.
    subprocess.run(
        [REAL, "remote", "add", "upstream", "https://example.invalid/argus.git"],
        cwd=repo,
        check=True,
    )
    net_push = _run_git(repo, env, "push", "upstream", "vbad")
    assert net_push.returncode != 0
    assert "push_non_branch_refspec" in net_push.stderr
    tag_push = _run_git(repo, env, "push", "origin", "vbad")
    assert tag_push.returncode == 0, tag_push.stderr

    subprocess.run([REAL, "checkout", "-b", "feature"], cwd=repo, check=True)
    (repo / "f").write_text("2\n")
    subprocess.run([REAL, "add", "f"], cwd=repo, check=True)
    subprocess.run([REAL, "commit", "-m", "clean feature work"], cwd=repo, check=True)
    branch_push = _run_git(repo, env, "push", "-u", "origin", "feature")
    assert branch_push.returncode == 0, branch_push.stderr


def _tagged_repo(tmp_path: Path, *tag_args: str) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    subprocess.run([REAL, "init", "--bare", str(bare)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(
        [REAL, "clone", str(bare), str(repo)], check=True, capture_output=True
    )
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=repo, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=repo, check=True)
    subprocess.run([REAL, "checkout", "-b", "main"], cwd=repo, check=True)
    (repo / "f").write_text("1\n")
    subprocess.run([REAL, "add", "f"], cwd=repo, check=True)
    subprocess.run([REAL, "commit", "-m", "ok"], cwd=repo, check=True)
    subprocess.run([REAL, "tag", *tag_args], cwd=repo, check=True)
    subprocess.run(
        [REAL, "remote", "add", "upstream", "https://example.invalid/argus.git"],
        cwd=repo,
        check=True,
    )
    return repo, bare


def test_atomic_branch_and_tag_push_to_local_bare_succeeds(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo, bare = _tagged_repo(tmp_path, "v1")
    push = _run_git(repo, _env(), "push", "--atomic", str(bare), "main", "v1")
    assert push.returncode == 0, push.stderr


@pytest.mark.parametrize("form", ["path", "file-url"])
def test_annotated_tag_push_to_local_destination_succeeds(
    tmp_path: Path, form: str
) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo, bare = _tagged_repo(tmp_path, "-a", "v1", "-m", "release")
    dest = str(bare) if form == "path" else bare.as_uri()
    push = _run_git(repo, _env(), "push", dest, "v1")
    assert push.returncode == 0, push.stderr


@pytest.mark.parametrize("tag_args", [("v1",), ("-a", "v1", "-m", "release")])
@pytest.mark.parametrize("remote", ["upstream", "https://example.invalid/argus.git"])
def test_tag_push_to_network_destination_fails_closed(
    tmp_path: Path, remote: str, tag_args: tuple[str, ...]
) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo, _ = _tagged_repo(tmp_path, *tag_args)
    push = _run_git(repo, _env(), "push", remote, "v1")
    assert push.returncode != 0
    assert "push_non_branch_refspec" in push.stderr


def test_push_follow_tags_fails_closed(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    bare = tmp_path / "remote.git"
    subprocess.run([REAL, "init", "--bare", str(bare)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(
        [REAL, "clone", str(bare), str(repo)], check=True, capture_output=True
    )
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=repo, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=repo, check=True)
    subprocess.run([REAL, "checkout", "-b", "main"], cwd=repo, check=True)
    (repo / "f").write_text("1\n")
    subprocess.run([REAL, "add", "f"], cwd=repo, check=True)
    subprocess.run([REAL, "commit", "-m", "ok"], cwd=repo, check=True)
    subprocess.run([REAL, "tag", "v1"], cwd=repo, check=True)
    env = _env()
    push = _run_git(repo, env, "push", "-u", "origin", "main", "--follow-tags")
    assert push.returncode != 0
    assert "follow-tags" in push.stderr


def test_wrapper_rejects_core_hooks_path_override(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        [REAL, "config", "user.email", "w@example.com"], cwd=repo, check=True
    )
    subprocess.run([REAL, "config", "user.name", "W"], cwd=repo, check=True)
    subprocess.run(
        [REAL, "config", "core.hooksPath", str(ENGINES / "git-hooks")],
        cwd=repo,
        check=True,
    )
    (repo / "a").write_text("1\n")
    subprocess.run([REAL, "add", "a"], cwd=repo, check=True)
    env = _env()
    status = _run_git(repo, env, "-c", "core.hooksPath=/dev/null", "status", "--short")
    assert status.returncode == 0
    add = _run_git(repo, env, "-c", "core.hooksPath=/dev/null", "add", "a")
    assert add.returncode == 0
    with_msg = _run_git(
        repo,
        env,
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-m",
        "ok",
    )
    assert with_msg.returncode != 0
    assert "hooksPath" in with_msg.stderr
    editor = _run_git(repo, env, "-c", "core.hooksPath=/dev/null", "commit")
    assert editor.returncode != 0
    assert "hooksPath" in editor.stderr


@pytest.mark.parametrize(
    ("argv", "blocked"),
    [
        (["commit", "-m", "ok"], False),
        (["-c", "user.email=x", "commit", "-m", "ok"], True),
        (["-c", "Committer.Name=x", "status"], True),
        (["commit", "--author=A <a@b.c>", "-m", "ok"], True),
        (["commit", "--author", "A <a@b.c>", "-m", "ok"], True),
        (["config", "user.name", "X"], True),
        (["config", "--global", "--unset", "author.email"], True),
        (["config", "set", "user.name", "X"], True),
        (["config", "--get", "user.name"], False),
        (["config", "--list"], False),
        (["config", "get", "user.name"], False),
    ],
)
def test_gate_identity_overrides(argv: list[str], blocked: bool) -> None:
    err = attribution.gate_git(".", argv)
    assert (err is not None) == blocked
    if err:
        assert err.startswith("Argus rejects this git command:")


def test_gate_rejects_identity_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "")
    err = attribution.gate_git(".", ["commit", "-m", "ok"])
    assert err and err.startswith("Argus rejects this git command:")


@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        ("git commit -m ok", False),
        ("GIT_COMMITTER_EMAIL=x git commit -m ok", True),
        ("GIT_AUTHOR_NAME=x git commit -m ok", True),
        ("export GIT_AUTHOR_NAME=x", True),
        ("git config user.email x@y.z && git status", True),
        ("git config --get user.email", False),
        # Identity strings inside a commit message are text, not an override.
        ('git commit -m "GIT_AUTHOR_NAME=x"', False),
        ('git commit -m "ARGUS_GIT_AUTHOR_NAME=x"', False),
        # A non-commit git command mentioning "commit" is not a commit.
        ("git log --grep commit --no-verify", False),
        ('git commit -m "Co-Authored-By: foo"', True),
    ],
)
def test_bash_identity_overrides(command: str, blocked: bool) -> None:
    assert (attribution.check_bash_command(command) is not None) == blocked


def test_wrapper_pins_configured_identity(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    (repo / "a").write_text("1\n")
    subprocess.run([REAL, "add", "a"], cwd=repo, check=True)
    env = {
        k: v
        for k, v in _env().items()
        if not k.startswith(("GIT_", "ARGUS_GIT_AUTHOR"))
    }
    env.update(
        ARGUS_GIT_AUTHOR_NAME="Configured Author",
        ARGUS_GIT_AUTHOR_EMAIL="configured@example.invalid",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
    )
    bad = _run_git(repo, {**env, "GIT_AUTHOR_NAME": "Mallory"}, "commit", "-m", "msg")
    assert bad.returncode != 0
    assert (
        subprocess.run(
            [REAL, "rev-parse", "-q", "--verify", "HEAD"],
            cwd=repo,
            env=env,
            check=False,
        ).returncode
        != 0
    )
    ok = _run_git(repo, env, "commit", "-m", "msg")
    assert ok.returncode == 0, ok.stderr
    log = subprocess.run(
        [REAL, "log", "-1", "--format=%an|%ae|%cn|%ce"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    who = "Configured Author|configured@example.invalid"
    assert log.stdout.strip() == f"{who}|{who}"


def test_wrapper_follows_the_identity_in_each_invocation_env(tmp_path: Path) -> None:
    """A task-scoped identity (settings 3.8) is just the env of that invocation: it wins
    over the pool's earlier value, and nothing is persisted to any git config."""
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    base = {
        k: v
        for k, v in _env().items()
        if not k.startswith(("GIT_", "ARGUS_GIT_AUTHOR"))
    }
    base.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    pool = {
        **base,
        "ARGUS_GIT_AUTHOR_NAME": "Pool",
        "ARGUS_GIT_AUTHOR_EMAIL": "pool@example.invalid",
    }
    task = {
        **base,
        "ARGUS_GIT_AUTHOR_NAME": "Project Dev",
        "ARGUS_GIT_AUTHOR_EMAIL": "dev@example.invalid",
    }
    authors = []
    for env in (pool, task, pool):
        (repo / "a").write_text(f"{len(authors)}\n")
        subprocess.run([REAL, "add", "a"], cwd=repo, check=True)
        res = _run_git(repo, env, "commit", "-q", "-m", "msg")
        assert res.returncode == 0, res.stderr
        authors.append(
            subprocess.run(
                [REAL, "log", "-1", "--format=%an|%ae|%cn|%ce"],
                cwd=repo,
                env=base,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        )
    assert authors == [
        "Pool|pool@example.invalid|Pool|pool@example.invalid",
        "Project Dev|dev@example.invalid|Project Dev|dev@example.invalid",
        "Pool|pool@example.invalid|Pool|pool@example.invalid",
    ]
    config = subprocess.run(
        [REAL, "config", "--local", "--list"],
        cwd=repo,
        env=base,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "user." not in config


def test_wrapper_fails_closed_without_configured_identity(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([REAL, "init", "-q"], cwd=repo, check=True)
    subprocess.run([REAL, "config", "user.name", "Ambient User"], cwd=repo, check=True)
    subprocess.run(
        [REAL, "config", "user.email", "ambient@example.invalid"],
        cwd=repo,
        check=True,
    )
    (repo / "a").write_text("1\n")
    subprocess.run([REAL, "add", "a"], cwd=repo, check=True)
    subprocess.run([REAL, "config", "alias.ci", "commit"], cwd=repo, check=True)
    subprocess.run([REAL, "commit", "-m", "initial"], cwd=repo, check=True)
    subprocess.run([REAL, "notes", "add", "-m", "note"], cwd=repo, check=True)
    (repo / "a").write_text("2\n")
    subprocess.run([REAL, "add", "a"], cwd=repo, check=True)
    env = {
        k: v
        for k, v in _env().items()
        if not k.startswith(("GIT_", "ARGUS_GIT_AUTHOR"))
    }
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    head = subprocess.run(
        [REAL, "rev-parse", "HEAD"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    res = _run_git(repo, env, "-C", ".", "commit", "-m", "msg")
    assert res.returncode == 1
    assert "no git author identity is configured" in res.stderr
    assert "git.identity" in res.stderr
    assert _run_git(repo, env, "tag", "--list").returncode == 0
    assert _run_git(repo, env, "stash", "list").returncode == 0
    notes = _run_git(repo, env, "notes", "show", "HEAD")
    assert notes.returncode == 0, notes.stderr
    assert notes.stdout.strip() == "note"
    assert _run_git(repo, env, "status", "--short").returncode == 0
    for args in (
        ("tag", "-a", "new-tag", "-m", "tag"),
        ("stash", "push"),
        ("notes", "add", "-m", "new note"),
    ):
        blocked = _run_git(repo, env, *args)
        assert blocked.returncode == 1
        assert "no git author identity is configured" in blocked.stderr
    assert (
        subprocess.run(
            [REAL, "rev-parse", "HEAD"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == head
    )
    alias = _run_git(repo, env, "ci", "-m", "msg")
    assert alias.returncode == 1
    assert "no git author identity is configured" in alias.stderr


def _git_ok(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        [REAL, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _behind_remote(tmp_path: Path) -> tuple[Path, str]:
    """A worker clone on `feature` whose remote main moved to a commit it never fetched."""
    bare = tmp_path / "remote.git"
    subprocess.run(
        [REAL, "init", "--bare", "-b", "main", str(bare)],
        check=True,
        capture_output=True,
    )
    other = tmp_path / "other"
    subprocess.run(
        [REAL, "clone", str(bare), str(other)], check=True, capture_output=True
    )
    _git_ok(other, "config", "user.email", "a@e.com")
    _git_ok(other, "config", "user.name", "A")
    _git_ok(other, "checkout", "-b", "main")
    (other / "f").write_text("1\n")
    _git_ok(other, "add", "f")
    _git_ok(other, "commit", "-m", "base")
    _git_ok(other, "push", "origin", "main")
    worker = tmp_path / "worker"
    subprocess.run(
        [REAL, "clone", str(bare), str(worker)], check=True, capture_output=True
    )
    _git_ok(worker, "config", "user.email", "w@e.com")
    _git_ok(worker, "config", "user.name", "W")
    _git_ok(worker, "checkout", "-b", "feature")
    (worker / "g").write_text("g\n")
    _git_ok(worker, "add", "g")
    _git_ok(worker, "commit", "-m", "work")
    (other / "f").write_text("2\n")
    _git_ok(other, "commit", "-am", "moved")
    _git_ok(other, "push", "origin", "main")
    tip = _git_ok(other, "rev-parse", "HEAD")
    missing = subprocess.run(
        [REAL, "cat-file", "-e", f"{tip}^{{commit}}"], cwd=worker, check=False
    )
    assert missing.returncode != 0
    return worker, tip


def test_push_fetches_a_remote_default_tip_missing_locally(tmp_path: Path) -> None:
    if not REAL:
        pytest.skip("git not installed")
    worker, tip = _behind_remote(tmp_path)
    err = attribution.check_push(str(worker), ["git", "push", "origin", "feature"])
    assert err is None
    assert _git_ok(worker, "cat-file", "-t", tip) == "commit"


def test_push_refuses_an_unfetchable_remote_tip_naming_sha_and_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not REAL:
        pytest.skip("git not installed")
    worker, _ = _behind_remote(tmp_path)
    ghost = "f" * 40
    monkeypatch.setattr(
        attribution, "_remote_default_tip", lambda *a, **k: (ghost, None)
    )
    err = attribution.check_push(str(worker), ["git", "push", "origin", "feature"])
    assert err and err.startswith("Argus")
    assert ghost in err
    assert "git fetch origin" in err
    assert "fatal:" not in err


TRAILER = "Co-authored-by: Copilot Autofix <bot@example.com>"


def _merged_main_worker(tmp_path: Path) -> tuple[Path, Path]:
    """A worker on `feature` (pushed) that merged a main commit carrying a trailer."""
    bare = tmp_path / "remote.git"
    subprocess.run(
        [REAL, "init", "--bare", "-b", "main", str(bare)],
        check=True,
        capture_output=True,
    )
    other = tmp_path / "other"
    subprocess.run(
        [REAL, "clone", str(bare), str(other)], check=True, capture_output=True
    )
    _git_ok(other, "config", "user.email", "a@e.com")
    _git_ok(other, "config", "user.name", "A")
    _git_ok(other, "checkout", "-b", "main")
    (other / "f").write_text("1\n")
    _git_ok(other, "add", "f")
    _git_ok(other, "commit", "-m", "base")
    _git_ok(other, "push", "origin", "main")
    worker = tmp_path / "worker"
    subprocess.run(
        [REAL, "clone", str(bare), str(worker)], check=True, capture_output=True
    )
    _git_ok(worker, "config", "user.email", "w@e.com")
    _git_ok(worker, "config", "user.name", "W")
    _git_ok(worker, "checkout", "-b", "feature")
    (worker / "g").write_text("g\n")
    _git_ok(worker, "add", "g")
    _git_ok(worker, "commit", "-m", "work")
    _git_ok(worker, "push", "origin", "feature")
    (other / "f").write_text("2\n")
    _git_ok(other, "commit", "-am", f"squash\n\n{TRAILER}")
    _git_ok(other, "push", "origin", "main")
    _git_ok(worker, "fetch", "origin")
    _git_ok(worker, "merge", "--no-edit", "origin/main")
    return worker, other


def _local_trailer_commit(worker: Path) -> None:
    (worker / "h").write_text("h\n")
    _git_ok(worker, "add", "h")
    _git_ok(worker, "commit", "--no-verify", "-m", f"bad\n\n{TRAILER}")


def test_push_allows_merged_default_branch_commit_with_trailer(
    tmp_path: Path,
) -> None:
    if not REAL:
        pytest.skip("git not installed")
    worker, _ = _merged_main_worker(tmp_path)
    err = attribution.check_push(str(worker), ["git", "push", "origin", "feature"])
    assert err is None


def test_push_refuses_new_local_trailer_commit_on_top_of_merge(
    tmp_path: Path,
) -> None:
    if not REAL:
        pytest.skip("git not installed")
    worker, _ = _merged_main_worker(tmp_path)
    _local_trailer_commit(worker)
    err = attribution.check_push(str(worker), ["git", "push", "origin", "feature"])
    assert err and err.startswith("Argus")


def test_push_refuses_branch_only_trailer_commit_pushed_elsewhere(
    tmp_path: Path,
) -> None:
    if not REAL:
        pytest.skip("git not installed")
    worker, _ = _merged_main_worker(tmp_path)
    _local_trailer_commit(worker)
    _git_ok(worker, "push", "origin", "feature")
    err = attribution.check_push(
        str(worker), ["git", "push", "origin", "feature:other"]
    )
    assert err and err.startswith("Argus")


def test_push_fails_closed_when_default_tip_unresolvable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not REAL:
        pytest.skip("git not installed")
    worker, _ = _merged_main_worker(tmp_path)
    monkeypatch.setattr(
        attribution, "_remote_default_tip", lambda *a, **k: (None, "Argus: no tip")
    )
    err = attribution.check_push(str(worker), ["git", "push", "origin", "feature"])
    assert err and err.startswith("Argus")
