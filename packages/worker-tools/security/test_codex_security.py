"""The Codex security scripts and profile files, without Docker, AppArmor or a model.

The scripts run against fake `docker` and `apparmor_parser` binaries: these tests keep
them from passing when they proved nothing; they say nothing about the profiles at runtime.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

SECURITY = Path(__file__).resolve().parent
PROOF = SECURITY / "scripts" / "native-codex-proof.sh"
APPARMOR = "argus-codex-worker.apparmor"
SECCOMP = "argus-codex-worker.seccomp.json"
IMAGE = "registry.example/argus-worker-agent:v0.0.0"

# `worker-supervisor.env` as `native_worker_start` in deploy/argus writes it.
CLAUDE_ONLY_ENV = """\
ARGUS_URL='http://127.0.0.1:8000'
ARGUS_SUPERVISOR_TOKEN='fixture'
ARGUS_POOL_NAME='native'
ARGUS_WORKERS_DIR='/srv/argus/workers'
ARGUS_WORKER_BIN='/srv/argus/worker-venv/bin/argus-worker'
"""
CODEX_ENV = (
    CLAUDE_ONLY_ENV
    + """\
ARGUS_WORKER_CODEX_BWRAP='1'
ARGUS_WORKER_SECCOMP='{seccomp}'
"""
)

ENFORCED = """\
argus-codex-worker (enforce)
NoNewPrivs:\t1
Seccomp:\t2
CapEff:\t0000000000000000
unshare-ok"""


def _bin(tmp_path: Path, **fakes: str) -> Path:
    """A PATH holding the tools the scripts may use, plus the given fakes."""
    path = tmp_path / "bin"
    path.mkdir()
    for tool in ("bash", "cat", "dirname", "grep", "sed", "jq"):
        real = shutil.which(tool)
        assert real, f"{tool} is needed to test the security scripts"
        (path / tool).symlink_to(real)
    for name, body in fakes.items():
        (path / name).write_text(f"#!/bin/sh\n{body}\n")
        (path / name).chmod(0o755)
    return path


def _docker(*, image_present: bool = True, run_exit: int = 0, out: str = "") -> str:
    return (
        f'[ "$1" = image ] && exit {0 if image_present else 1}\n'
        f"cat <<'OUT'\n{out}\nOUT\nexit {run_exit}"
    )


def _proof(
    tmp_path: Path,
    *args: str,
    env_file: str | None = CODEX_ENV,
    image: str = IMAGE,
    docker: str | None = None,
) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "argus home"
    home.mkdir()
    seccomp = tmp_path / "data" / SECCOMP
    seccomp.parent.mkdir()
    seccomp.write_text("{}")
    if env_file is not None:
        (home / "worker-supervisor.env").write_text(env_file.format(seccomp=seccomp))
    fakes = {} if docker is None else {"docker": docker}
    path = _bin(tmp_path, **fakes)
    return subprocess.run(  # noqa: S603 — repo script, argv from this test
        [str(path / "bash"), str(PROOF), *args],
        env={"PATH": str(path), "ARGUS_HOME": str(home), "ARGUS_AGENT_IMAGE": image},
        capture_output=True,
        text=True,
        check=False,
    )


def test_proof_reads_the_env_file_the_launcher_writes(tmp_path: Path) -> None:
    result = _proof(tmp_path)
    assert result.returncode == 0, result.stderr
    assert f"--security-opt seccomp={tmp_path / 'data' / SECCOMP} " in result.stdout
    assert result.stdout.splitlines()[0].endswith(IMAGE)


@pytest.mark.parametrize(
    ("kwargs", "args", "message"),
    [
        ({"env_file": None}, (), "argus worker setup"),
        ({"env_file": CLAUDE_ONLY_ENV}, (), "does not enable Codex"),
        ({"image": ""}, (), "ARGUS_AGENT_IMAGE"),
        ({}, ("--run",), "docker is not on PATH"),
        ({"docker": _docker(image_present=False)}, ("--run",), "not present"),
        ({"docker": _docker(run_exit=125)}, ("--run",), "exit 125"),
    ],
    ids=["no-env-file", "codex-off", "no-image", "no-docker", "absent", "no-start"],
)
def test_proof_is_blocked_when_it_cannot_prove_anything(
    tmp_path: Path, kwargs: dict[str, str], args: tuple[str, ...], message: str
) -> None:
    result = _proof(tmp_path, *args, **kwargs)
    assert result.returncode == 3, result.stderr
    assert "BLOCKED" in result.stderr and message in result.stderr
    assert "ALL-AS-EXPECTED" not in result.stdout


@pytest.mark.parametrize(
    ("out", "run_exit", "code"),
    [(ENFORCED, 0, 0), (ENFORCED.replace("\nunshare-ok", ""), 1, 1)],
    ids=["enforced", "unshare-denied"],
)
def test_proof_run_judges_the_probe_output(
    tmp_path: Path, out: str, run_exit: int, code: int
) -> None:
    result = _proof(tmp_path, "--run", docker=_docker(out=out, run_exit=run_exit))
    assert result.returncode == code, result.stderr
    assert ("ALL-AS-EXPECTED" in result.stdout) is (code == 0)
    assert ("MISSING: unshare-ok" in result.stderr) is (code == 1)


# Rejects any profile, from a file or stdin, that says "bogus".
FAKE_PARSER = """\
for last; do :; done
case $last in -*) cat ;; *) cat "$last" ;; esac | grep -q bogus && exit 1
exit 0"""


@pytest.mark.parametrize(
    ("fakes", "edit", "code", "message"),
    [
        ({"apparmor_parser": FAKE_PARSER}, None, 0, ""),
        ({}, None, 3, "apparmor_parser is not on PATH"),
        ({"apparmor_parser": FAKE_PARSER}, (APPARMOR, None), 3, APPARMOR),
        ({"apparmor_parser": FAKE_PARSER}, (APPARMOR, "bogus"), 1, "does not compile"),
        (
            {"apparmor_parser": FAKE_PARSER},
            (SECCOMP, '{"defaultAction": "SCMP_ACT_ALLOW", "syscalls": []}'),
            1,
            "defaultAction",
        ),
    ],
    ids=["ok", "no-parser", "no-profile", "broken-apparmor", "relaxed-seccomp"],
)
def test_offline_validation_never_passes_what_it_did_not_check(
    tmp_path: Path,
    fakes: dict[str, str],
    edit: tuple[str, str | None] | None,
    code: int,
    message: str,
) -> None:
    security = tmp_path / "security"
    (security / "scripts").mkdir(parents=True)
    for name in (APPARMOR, SECCOMP, "scripts/validate-offline.sh"):
        shutil.copy(SECURITY / name, security / name)
    if edit is not None:
        name, content = edit
        if content is None:
            (security / name).unlink()
        else:
            (security / name).write_text(content)
    path = _bin(tmp_path, **fakes)
    result = subprocess.run(  # noqa: S603 — repo script, argv from this test
        [str(path / "bash"), str(security / "scripts" / "validate-offline.sh")],
        env={"PATH": str(path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == code, result.stderr
    assert message in result.stderr


def test_profiles_are_the_ones_provenance_describes() -> None:
    provenance = (SECURITY / "PROVENANCE.md").read_text()
    for name in (APPARMOR, SECCOMP):
        digest = hashlib.sha256((SECURITY / name).read_bytes()).hexdigest()
        assert f"`{name}` — `{digest}`" in provenance
