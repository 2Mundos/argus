"""Login-shell PATH preserves the protected git wrapper (worker-lifecycle 3.8)."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

ENGINES = Path(__file__).resolve().parents[1] / "engines"
DOCKERFILE = ENGINES / "Dockerfile.tools-layer"
PROFILE = ENGINES / "argus-worker-login-path.sh"
ROOT = Path(__file__).resolve().parents[3]

ARGUS_BIN = "/usr/local/lib/argus/bin"
PNPM = "/pnpm"
SESSION_PATH = f"{ARGUS_BIN}:{PNPM}:/usr/local/bin:/usr/bin:/bin"
AUTHOR_NAME = "Fixture Author"
AUTHOR_EMAIL = "fixture-author@example.invalid"


def _docker_daemon() -> bool:
    exe = shutil.which("docker")
    if not exe:
        return False
    try:
        return (
            subprocess.run([exe, "info"], capture_output=True, timeout=8).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def test_tools_layer_installs_root_owned_login_path_initializer() -> None:
    text = DOCKERFILE.read_text()
    assert "argus-worker-login-path.sh /etc/profile.d/argus-worker-path.sh" in text
    assert "COPY --chmod=0644 argus-worker-login-path.sh" in text
    assert PROFILE.read_text().startswith("# Argus worker login-shell PATH")


def test_login_path_script_idempotent_no_duplicate_segments() -> None:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PNPM_HOME": PNPM}
    source = f". {PROFILE}\n"
    once = subprocess.run(
        ["sh", "-c", source + 'printf "%s" "$PATH"'],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    twice = subprocess.run(
        ["sh", "-c", source * 2 + 'printf "%s" "$PATH"'],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert once == twice
    parts = once.split(":")
    assert parts.count(ARGUS_BIN) == 1
    assert parts.count(PNPM) == 1
    assert parts[0] == ARGUS_BIN
    assert parts[1] == PNPM


def _probe_login_shell(layer_tag: str, script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "1000:1000",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
            "--tmpfs",
            "/tmp:exec,uid=1000,gid=1000,mode=1777",
            "--tmpfs",
            "/workspace:exec,uid=1000,gid=1000,mode=700",
            "-e",
            f"PATH={SESSION_PATH}",
            "-e",
            f"ARGUS_GIT_AUTHOR_NAME={AUTHOR_NAME}",
            "-e",
            f"ARGUS_GIT_AUTHOR_EMAIL={AUTHOR_EMAIL}",
            "-e",
            "GIT_CONFIG_GLOBAL=/dev/null",
            "-e",
            "GIT_CONFIG_NOSYSTEM=1",
            "-e",
            "HOME=/tmp",
            layer_tag,
            "bash",
            "-lc",
            script,
        ],
        capture_output=True,
        text=True,
    )


def _probe_non_login_shell(
    layer_tag: str, script: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "1000:1000",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "-e",
            f"PATH={SESSION_PATH}",
            layer_tag,
            "bash",
            "-c",
            script,
        ],
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(not _docker_daemon(), reason="docker daemon not available")
def test_built_layer_login_shell_resolves_protected_git_and_commits() -> None:
    suffix = uuid.uuid4().hex[:12]
    base_tag = f"argus-wt-login-path-base-{suffix}"
    layer_tag = f"argus-wt-login-path-layer-{suffix}"
    tags = [base_tag, layer_tag]
    try:
        subprocess.run(
            ["docker", "build", "-t", base_tag, "-"],
            input=(
                "FROM node:22-slim\n"
                "RUN apt-get update && apt-get install -y --no-install-recommends git "
                "&& rm -rf /var/lib/apt/lists/*\n"
                "RUN mkdir -p /pnpm && printf '#!/bin/sh\\necho pnpm-stub\\n' "
                "> /pnpm/codex-stub && chmod 755 /pnpm/codex-stub\n"
            ),
            text=True,
            check=True,
            capture_output=True,
        )
        apply = ROOT / "integrations" / "nanoclaw" / "engines" / "apply-tools-layer.sh"
        subprocess.run(
            ["bash", str(apply), base_tag, layer_tag], check=True, capture_output=True
        )
        inspect = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                layer_tag,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        layer_id = inspect.stdout.strip()

        login_git = _probe_login_shell(
            layer_tag,
            'set -euo pipefail; command -v git; test "$(command -v git)" = '
            f"'{ARGUS_BIN}/git'",
        )
        assert login_git.returncode == 0, login_git.stderr or login_git.stdout

        login_pnpm = _probe_login_shell(
            layer_tag,
            "set -euo pipefail; command -v codex-stub; "
            f'case ":$PATH:" in *:{PNPM}:*);; *) exit 3;; esac',
        )
        assert login_pnpm.returncode == 0, login_pnpm.stderr or login_pnpm.stdout

        non_login = _probe_non_login_shell(
            layer_tag,
            f"test \"$(command -v git)\" = '{ARGUS_BIN}/git'",
        )
        assert non_login.returncode == 0, non_login.stderr or non_login.stdout

        commit_ok = _probe_login_shell(
            layer_tag,
            "set -euo pipefail\n"
            "cd /workspace\n"
            "git init -q\n"
            "git config core.hooksPath /usr/local/lib/argus/git-hooks\n"
            'printf "1\\n" >f\n'
            "git add f\n"
            "git commit -m 'fixture ok' >/dev/null\n"
            "git log -1 '--format=%an|%ae|%cn|%ce'\n",
        )
        assert commit_ok.returncode == 0, commit_ok.stderr or commit_ok.stdout
        who = f"{AUTHOR_NAME}|{AUTHOR_EMAIL}"
        assert commit_ok.stdout.strip() == f"{who}|{who}"

        missing = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                "1000:1000",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--read-only",
                "--tmpfs",
                "/tmp:exec,uid=1000,gid=1000,mode=1777",
                "--tmpfs",
                "/workspace:exec,uid=1000,gid=1000,mode=700",
                "-e",
                f"PATH={SESSION_PATH}",
                "-e",
                "GIT_CONFIG_GLOBAL=/dev/null",
                "-e",
                "GIT_CONFIG_NOSYSTEM=1",
                "-e",
                "HOME=/tmp",
                layer_tag,
                "bash",
                "-lc",
                "set -euo pipefail; cd /workspace; git init -q; printf '1\\n' >f; "
                "git add f; git commit -m x",
            ],
            capture_output=True,
            text=True,
        )
        assert missing.returncode != 0
        assert "no git author identity" in (missing.stderr + missing.stdout).lower()

        forbidden = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                "1000:1000",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--read-only",
                "--tmpfs",
                "/tmp:exec,uid=1000,gid=1000,mode=1777",
                "--tmpfs",
                "/workspace:exec,uid=1000,gid=1000,mode=700",
                "-e",
                f"PATH={SESSION_PATH}",
                "-e",
                f"ARGUS_GIT_AUTHOR_NAME={AUTHOR_NAME}",
                "-e",
                f"ARGUS_GIT_AUTHOR_EMAIL={AUTHOR_EMAIL}",
                "-e",
                "GIT_AUTHOR_NAME=Mallory",
                "-e",
                "GIT_CONFIG_GLOBAL=/dev/null",
                "-e",
                "GIT_CONFIG_NOSYSTEM=1",
                "-e",
                "HOME=/tmp",
                layer_tag,
                "bash",
                "-lc",
                "set -euo pipefail; cd /workspace; git init -q; printf '1\\n' >f; "
                "git add f; git commit -m x",
            ],
            capture_output=True,
            text=True,
        )
        assert forbidden.returncode != 0
        assert "rejects" in (forbidden.stderr + forbidden.stdout).lower()

        meta = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                layer_tag,
                "stat",
                "-c",
                "%U %G %a",
                "/etc/profile.d/argus-worker-path.sh",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert meta.stdout.strip() == "root root 644"
        assert layer_id.startswith("sha256:")
    finally:
        for tag in tags:
            subprocess.run(["docker", "rmi", tag], capture_output=True)
