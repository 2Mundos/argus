#!/usr/bin/env python3
"""Build the argus-worker wheelhouse of one release for one architecture.

See docs/specs/native-worker.spec.md 3.1 and docs/specs/releases.spec.md 3.9.
The wheelhouse holds wheels of argus-worker and argus-core stamped with the
release version, plus every third-party wheel the lock file (uv.lock) pins for
argus-worker, hash-checked. It is packed as
`argus-worker-wheelhouse-<tag>-<arch>.tar.gz` next to a `.sha256` file, after a
throwaway venv installed argus-worker from it with no index. Run it on a runner
of the target architecture. Standard library only.
"""

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MEMBERS = ("apps/worker", "packages/core")
PYTHON = "3.12"  # the interpreter the launcher creates the venv with
TAG = re.compile(r"^v(\d+\.\d+\.\d+)$")
ARCHES = ("amd64", "arm64")
WORKSPACE = '[project]\nname = "wheelhouse-build"\nversion = "0"\nrequires-python = ">=3.12"\n\n[tool.uv.workspace]\nmembers = [{members}]\n'


def asset_name(tag: str, arch: str) -> str:
    return f"argus-worker-wheelhouse-{tag}-{arch}.tar.gz"


def stamp_version(pyproject: str, version: str) -> str:
    """The pyproject text with its [project] version replaced."""
    out, n = re.subn(
        r'(?m)^version = "[^"]*"$', f'version = "{version}"', pyproject, count=1
    )
    if n != 1:
        raise ValueError("no version line in the pyproject")
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(*cmd: str | Path, cwd: Path | None = None) -> None:
    print("+", *cmd, flush=True)
    subprocess.run([str(c) for c in cmd], check=True, cwd=cwd)


def build(tag: str, arch: str, out: Path) -> Path:
    m = TAG.match(tag)
    if not m or arch not in ARCHES:
        raise SystemExit(f"need a vX.Y.Z tag and one of {ARCHES}")
    version = m.group(1)
    with tempfile.TemporaryDirectory(prefix="wheelhouse-") as tmp_name:
        tmp = Path(tmp_name)
        # A stamped copy of the two workspace members: the repository stays untouched.
        src = tmp / "src"
        for member in MEMBERS:
            shutil.copytree(
                ROOT / member,
                src / member,
                ignore=shutil.ignore_patterns(".venv", "__pycache__", "dist"),
            )
            f = src / member / "pyproject.toml"
            f.write_text(stamp_version(f.read_text(), version))
        members = ", ".join(f'"{x}"' for x in MEMBERS)
        (src / "pyproject.toml").write_text(WORKSPACE.format(members=members))
        wheelhouse = tmp / "wheelhouse"
        wheelhouse.mkdir()
        for member in MEMBERS:
            run("uv", "build", "--wheel", "--out-dir", wheelhouse, src / member)
        # Third-party wheels exactly as uv.lock pins them (hashes included). A package
        # with no wheel for this architecture is built from its sdist here, never at launch.
        reqs = tmp / "requirements.txt"
        run(
            "uv",
            "export",
            "--frozen",
            "--package",
            "argus-worker",
            "--no-emit-workspace",
            "--no-dev",
            "--format",
            "requirements-txt",
            "--output-file",
            reqs,
            cwd=ROOT,
        )
        pip_venv = tmp / "pip-venv"
        run("uv", "venv", "--python", PYTHON, pip_venv)
        run("uv", "pip", "install", "--python", pip_venv / "bin/python", "pip")
        run(
            pip_venv / "bin/python",
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--require-hashes",
            "-r",
            reqs,
            "-w",
            wheelhouse,
        )
        # The wheelhouse must install argus-worker alone, offline.
        check = tmp / "check-venv"
        run("uv", "venv", "--python", PYTHON, check)
        run(
            "uv",
            "pip",
            "install",
            "--python",
            check / "bin/python",
            "--no-index",
            "--find-links",
            wheelhouse,
            f"argus-worker=={version}",
        )
        got = subprocess.run(
            [str(check / "bin/argus-worker"), "--version"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if got != f"argus-worker {version}":
            raise SystemExit(f"the wheelhouse installs {got!r}, not {version}")
        out.mkdir(parents=True, exist_ok=True)
        archive = out / asset_name(tag, arch)
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(wheelhouse, arcname="wheelhouse")
    (out / f"{archive.name}.sha256").write_text(
        f"{sha256_file(archive)}  {archive.name}\n"
    )
    return archive


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--tag", required=True, help="release tag, e.g. v0.8.0")
    p.add_argument("--arch", required=True, choices=ARCHES)
    p.add_argument("--out", required=True, type=Path)
    a = p.parse_args(argv)
    print(build(a.tag, a.arch, a.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
