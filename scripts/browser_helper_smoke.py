#!/usr/bin/env python3
"""Opt-in validation of a dedicated, sandbox-ON Chromium browser-helper container.

Spec: docs/specs/browser-helper-validation.spec.md. Standard library only.

Commands:
  check                      verify the shipped seccomp assets against deploy/browser-helper/provenance.json
  derive OUT                 write the candidate profile derived from the pinned baseline (OUT must not exist)
  run --image IMG --out DIR  run deploy/browser-helper/smoke.mjs in a hardened disposable container and
                             verify its artefacts on the host; DIR must be a fresh directory outside the repo

This validates assets only. Nothing here wires a browser into workers, and the candidate profile is not
security-approved: it permits unprivileged user namespaces for the container that uses it.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "deploy" / "browser-helper"
BASELINE = HELPER / "seccomp" / "moby-default.json"
CANDIDATE = HELPER / "seccomp" / "chromium-userns.json"
SMOKE = HELPER / "smoke.mjs"
PROVENANCE = HELPER / "provenance.json"

# The one rule appended to the baseline. `setns` is deliberately absent.
ADDED_NAMES = ["clone", "unshare", "chroot"]
ADDED_COMMENT = (
    "argus: Chromium namespace sandbox; unshare/setns create/enter its OWN userns, "
    "chroot runs with namespace-local CAP_SYS_CHROOT"
)
FORBIDDEN_ADDED = {"setns"}

# Digest-pinned images only: an image ID or name@sha256:digest. Tags move.
IMAGE_RE = re.compile(
    r"^(?:sha256:[0-9a-f]{64}|[A-Za-z0-9][A-Za-z0-9_./:-]*@sha256:[0-9a-f]{64})$"
)
NAME_RE = re.compile(r"^argus-browser-smoke-[0-9a-f]{16}$")

# Assertions smoke.mjs must report as ok; a missing one is a failure.
REQUIRED_ASSERTIONS = (
    "dom_js",
    "screenshot_png",
    "download_hash",
    "chrome_sandbox_adequate",
    "have_browser_renderer_zygote",
    "every_proc_has_argv",
    "all_live_procs_inspected",
    "launch_argv_no_bypass_flag",
    "no_bypass_flag_in_any_argv",
    "all_uid_gid_1000",
    "all_apparmor_enforce",
    "all_nonewprivs_seccomp2",
    "container_userns_procs_zero_caps",
    "nested_userns_exist",
    "renderers_nested_zero_caps",
    "nested_caps_only_sys_chroot_bit21",
    "nested_ns_maps_single_uid_1000_to_inner",
    "outer_userns_map_recorded",
    "no_sandbox_stderr_errors",
)
PNG_MAGIC = bytes.fromhex("89504e470d0a1a0a")
IN_CONTAINER_TIMEOUT = 90
DEFAULT_TIMEOUT = 150
MAX_TIMEOUT = 600
INNER_COMMAND = (
    "mkdir -p /tmp/home /tmp/config /out/downloads; "
    f"exec timeout -k 5 {IN_CONTAINER_TIMEOUT} node /probe/smoke.mjs /out"
)
SERVED_DOWNLOAD = b"ARGUS_DOWNLOAD_SMOKE\n" * 50  # the bytes smoke.mjs serves
SERVED_SHA256 = hashlib.sha256(SERVED_DOWNLOAD).hexdigest()
RECEIPT_TAIL = 65536
MAX_ARTEFACT_BYTES = 64 * 1024 * 1024

# Every `docker run` option, one token each and each exactly once: docker lets a later option override
# an earlier one and spells most of them several ways, so anything not listed here is refused.
REQUIRED_ARGV = (
    "--rm",
    "--label=argus.browser-helper-smoke=1",
    "--pull=never",
    "--user=1000:1000",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    f"--security-opt=seccomp={CANDIDATE}",
    "--security-opt=apparmor=docker-default",
    "--network=none",
    "--read-only",
    "--ipc=private",
    "--tmpfs=/tmp:rw,exec,nosuid,size=512m",
    "--shm-size=1024m",
    "--memory=2g",
    "--memory-swap=2g",
    "--pids-limit=512",
    "--cpus=2",
    "--ulimit=core=0",
    "--env=HOME=/tmp/home",
    "--env=XDG_CONFIG_HOME=/tmp/config",
    f"--volume={SMOKE}:/probe/smoke.mjs:ro",
    "--entrypoint=/bin/sh",
)
# The two options that differ per run, also exactly once each.
PER_RUN_ARGV = (
    re.compile(r"--name=argus-browser-smoke-[0-9a-f]{16}"),
    re.compile(r"--volume=/(?![^:]*docker\.sock)[^:,\n\0]+:/out:rw"),
)
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class HelperError(Exception):
    """An asset, argument or artefact failed validation."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------- seccomp assets


def derive(baseline: dict, names: list[str] | None = None) -> dict:
    """The baseline plus exactly one appended unconditional allow rule."""
    names = list(ADDED_NAMES if names is None else names)
    if FORBIDDEN_ADDED & set(names) or not names:
        raise HelperError(
            f"refusing to add {sorted(FORBIDDEN_ADDED & set(names)) or 'no syscalls'}"
        )
    if set(names) - set(ADDED_NAMES):
        raise HelperError(f"only {ADDED_NAMES} may be added, got {names}")
    out = copy.deepcopy(baseline)
    out["syscalls"].append(
        {"names": names, "action": "SCMP_ACT_ALLOW", "comment": ADDED_COMMENT}
    )
    return out


def dump(profile: dict) -> bytes:
    """The serialisation the shipped candidate uses (tabs, no trailing newline)."""
    return json.dumps(profile, indent="\t").encode()


def check_candidate(baseline_raw: bytes, candidate_raw: bytes) -> None:
    """The candidate is the baseline plus the one expected rule, nothing else."""
    base, cand = json.loads(baseline_raw), json.loads(candidate_raw)
    if cand["syscalls"][:-1] != base["syscalls"] or {
        k: v for k, v in cand.items() if k != "syscalls"
    } != {k: v for k, v in base.items() if k != "syscalls"}:
        raise HelperError(
            "candidate differs from the baseline by more than one appended rule"
        )
    rule = cand["syscalls"][-1]
    if (
        rule.get("names") != ADDED_NAMES
        or rule.get("action") != "SCMP_ACT_ALLOW"
        or set(rule) - {"names", "action", "comment"}
    ):
        raise HelperError(
            f"appended rule is not an unconditional allow of {ADDED_NAMES}: {rule}"
        )
    if candidate_raw != dump(derive(base)):
        raise HelperError("candidate is not byte-identical to the derivation")


def check_assets(helper: Path = HELPER) -> dict[str, str]:
    """Hashes of the shipped assets against provenance.json, then the one-rule check."""
    prov = json.loads((helper / "provenance.json").read_text())
    hashes = {}
    for key in ("baseline", "candidate"):
        raw = (helper / prov[key]["file"]).read_bytes()
        hashes[key] = sha256_bytes(raw)
        if hashes[key] != prov[key]["sha256"]:
            raise HelperError(
                f"{prov[key]['file']} sha256 {hashes[key]} != pinned {prov[key]['sha256']}"
            )
    check_candidate(
        (helper / prov["baseline"]["file"]).read_bytes(),
        (helper / prov["candidate"]["file"]).read_bytes(),
    )
    return hashes


# ------------------------------------------------------------- inputs and argv


def check_image(image: str) -> str:
    if not IMAGE_RE.fullmatch(image):
        raise HelperError(
            f"image must be an image ID (sha256:…) or name@sha256:digest, got {image!r}"
        )
    return image


def require_host_uid_1000() -> None:
    """The container writes artefacts as uid 1000, so the host user must be uid 1000."""
    if os.getuid() != 1000:
        raise HelperError(
            f"run as host uid 1000 (the container user); current uid is {os.getuid()}"
        )


def check_timeout(timeout: float) -> float:
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout):
        raise HelperError(f"timeout must be a finite number, got {timeout!r}")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise HelperError(
            f"timeout must be in (0, {MAX_TIMEOUT}] seconds, got {timeout}"
        )
    return float(timeout)


def prepare_out_dir(path: str, repo_root: Path = ROOT) -> Path:
    """A fresh absolute directory outside the repo, owned by the caller, mode 0700."""
    raw = Path(path)
    if not raw.is_absolute():
        raise HelperError("output directory must be an absolute path")
    if set(path) & set(":,\n\0"):
        raise HelperError(
            "output directory path must not contain ':' ',' or control characters"
        )
    if raw.is_symlink():
        raise HelperError("output directory must not be a symlink")
    resolved = raw.resolve()
    root = repo_root.resolve()
    if resolved == root or root in resolved.parents or resolved in root.parents:
        raise HelperError("output directory must be outside the repository")
    if not resolved.parent.is_dir():
        raise HelperError("parent of the output directory must exist")
    if resolved.exists():
        if not resolved.is_dir() or any(resolved.iterdir()):
            raise HelperError("output directory must be new or empty")
        if resolved.stat().st_uid != os.getuid():
            raise HelperError(
                "an existing output directory must be owned by the current user"
            )
        resolved.chmod(0o700)
    else:
        resolved.mkdir(mode=0o700)
    return resolved


def docker_argv(image: str, out_dir: Path, name: str) -> list[str]:
    """The `docker run` command. Pure, so tests can inspect every flag."""
    check_image(image)
    if not NAME_RE.fullmatch(name):
        raise HelperError(f"bad container name {name!r}")
    if any(set(str(p)) & set(":,\n\0") for p in (SMOKE, CANDIDATE, out_dir)):
        raise HelperError(
            "paths used in mounts must not contain ':' ',' or control characters"
        )
    return [
        "docker", "run", f"--name={name}", f"--volume={out_dir}:/out:rw",
        *REQUIRED_ARGV,
        image, "-c", INNER_COMMAND,
    ]  # fmt: skip


def assert_hardened(argv: list[str]) -> None:
    """Refuse an argv that is not exactly the hardened shape: nothing missing, nothing added."""
    missing = [a for a in (*REQUIRED_ARGV, INNER_COMMAND) if a not in argv]
    if missing:
        raise HelperError(f"hardening missing: {missing}")
    options, command = argv[2:-3], argv[-3:]
    for option in REQUIRED_ARGV:
        if option in options:
            options.remove(option)
    for pattern in PER_RUN_ARGV:
        found = next((o for o in options if pattern.fullmatch(o)), None)
        if found is None:
            raise HelperError(f"hardening missing: {pattern.pattern}")
        options.remove(found)
    if options:
        raise HelperError(f"forbidden or repeated option present: {options}")
    if argv[:2] != ["docker", "run"] or command[1:] != ["-c", INNER_COMMAND]:
        raise HelperError("forbidden command: only the bounded smoke may run")
    check_image(command[0])


# ---------------------------------------------------------------- output checks


def read_artefact(path: Path) -> bytes:
    """A file the container wrote: opening it follows no symlink and never waits for a FIFO's writer."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with open(path, "rb", opener=lambda p, _: os.open(p, flags)) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise HelperError(f"special file in output: {path.name}")
        data = f.read(MAX_ARTEFACT_BYTES + 1)
    if len(data) > MAX_ARTEFACT_BYTES:
        raise HelperError(f"{path.name} is larger than {MAX_ARTEFACT_BYTES} bytes")
    return data


def write_receipt(out_dir: Path, receipt: dict) -> None:
    """Rename a new file over receipt.json: whatever the container left there is replaced, never opened."""
    fd, tmp = tempfile.mkstemp(prefix=".receipt-", dir=out_dir)
    try:
        with open(fd, "w") as f:
            f.write(json.dumps(receipt, indent=2))
        os.replace(tmp, out_dir / "receipt.json")
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise


def verify_output(out_dir: Path) -> dict:
    """Independent host-side checks of the artefacts; raises on anything short of a full pass."""
    for p in out_dir.rglob("*"):
        mode = p.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise HelperError(f"symlink in output: {p.name}")
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise HelperError(f"special file in output: {p.name}")
    try:
        result = json.loads(read_artefact(out_dir / "result.json"))
    except (OSError, ValueError) as e:
        raise HelperError(f"result.json missing or invalid: {e}") from e
    if result.get("error"):
        raise HelperError(f"smoke reported an error: {str(result['error'])[:200]}")
    by_name = {a.get("name"): a for a in result.get("assertions", [])}
    names = [a.get("name") for a in result.get("assertions", [])]
    if len(names) != len(set(names)):
        raise HelperError("duplicate assertion names")
    absent = [n for n in REQUIRED_ASSERTIONS if n not in by_name]
    if absent:
        raise HelperError(f"assertions missing: {absent}")
    failed = [n for n, a in by_name.items() if a.get("ok") is not True]
    if failed or result.get("all_pass") is not True:
        raise HelperError(f"assertions failed: {failed or ['all_pass is not true']}")
    shot = (
        read_artefact(out_dir / "screenshot.png")
        if (out_dir / "screenshot.png").is_file()
        else b""
    )
    if (
        shot[:8] != PNG_MAGIC
        or sha256_bytes(shot) != result["steps"]["screenshot"]["sha256"]
    ):
        raise HelperError("screenshot.png is not the PNG the result describes")
    dl = result["steps"]["download"]
    downloads = out_dir / "downloads"
    hashes = (
        [sha256_bytes(read_artefact(f)) for f in downloads.iterdir()]
        if downloads.is_dir()
        else []
    )
    if dl.get("expected_sha256") != SERVED_SHA256 or SERVED_SHA256 not in hashes:
        raise HelperError("no downloaded file matches the known served bytes")
    return result


# --------------------------------------------------------------------- running


def _docker(*args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def _cleanup(*args: str) -> str | None:
    """A cleanup command whose failure is reported but must not skip the next step or the receipt."""
    try:
        done = _docker(*args)
        # Older docker clients fail `rm -f` when `--rm` has already removed the container.
        gone = args[0] == "rm" and "No such container" in done.stderr
        if done.returncode == 0 or gone:
            return None
        why = f"exited {done.returncode}: {done.stderr.strip()[-500:]}"
    except (OSError, subprocess.SubprocessError) as e:
        why = str(e)
    command = " ".join(("docker", *args))
    print(
        f"WARNING: cleanup `{command}` failed, the container may still exist: {why}",
        file=sys.stderr,
    )
    return f"{command}: {why}"[:1000]


def _tail(text: str | bytes | None) -> str:
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    return (text or "")[-RECEIPT_TAIL:]


def run_smoke(image: str, out: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Run the smoke in a disposable container, then remove it whatever the outcome.

    A removal that fails is a warning on stderr and an entry in the receipt's `cleanup_errors`.
    `receipt.json` in the output directory records argv, resolved image ID, return code, bounded
    stdout/stderr and the timeout outcome, whether the run passes or fails. SIGINT, SIGTERM and
    SIGHUP count as an interrupt: the run fails and is cleaned up like any other failure.
    """
    timeout = check_timeout(timeout)
    require_host_uid_1000()
    check_assets()
    check_image(image)
    inspect = _docker("image", "inspect", "--format", "{{.Id}}", image)
    if inspect.returncode != 0:
        raise HelperError(f"image not available locally (nothing is pulled): {image}")
    resolved_id = inspect.stdout.strip()
    if image.startswith("sha256:") and resolved_id != image:
        raise HelperError(
            f"image ID mismatch: asked {image}, docker resolved {resolved_id}"
        )
    out_dir = prepare_out_dir(out)
    name = f"argus-browser-smoke-{secrets.token_hex(8)}"
    argv = docker_argv(image, out_dir, name)
    assert_hardened(argv)
    receipt: dict = {
        "argv": argv,
        "image": image,
        "image_resolved_id": resolved_id,
        "timeout_s": timeout,
        "timed_out": False,
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "status": "fail",
        "error": None,
    }
    proc: subprocess.Popen[str] | None = None
    interrupted: list[str] = []
    # A signal the caller already ignores (nohup) stays ignored.
    previous = {
        s: h for s in STOP_SIGNALS if (h := signal.getsignal(s)) != signal.SIG_IGN
    }

    def ignore_signals() -> None:
        for s in previous:
            signal.signal(s, signal.SIG_IGN)

    def on_signal(signum: int, _frame: object) -> None:
        ignore_signals()  # a second one must not cut the cleanup short
        interrupted.append(f"interrupted by {signal.Signals(signum).name}")
        if proc is not None:  # else the client is still starting; checked right after
            raise HelperError(interrupted[0])

    try:
        for s in previous:
            signal.signal(s, on_signal)
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        if interrupted:
            raise HelperError(interrupted[0])
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            receipt["timed_out"] = True
            raise HelperError(f"smoke exceeded {timeout}s") from None
        receipt.update(
            returncode=proc.returncode, stdout=_tail(stdout), stderr=_tail(stderr)
        )
        if proc.returncode != 0:
            raise HelperError(f"docker run exited {proc.returncode}: {stderr[-500:]}")
        result = verify_output(out_dir)
        receipt["status"] = "pass"
        return result
    except BaseException as e:
        receipt.update(status="fail", error=f"{type(e).__name__}: {e}"[:1000])
        raise
    finally:
        ignore_signals()
        # Only the uniquely named container this call started.
        errors = []
        if proc is not None:
            if proc.poll() is None:
                errors.append(_cleanup("kill", name))
                proc.kill()
            try:
                stdout, stderr = proc.communicate()
            except ValueError:
                stdout = stderr = ""
            if receipt["returncode"] is None:
                receipt.update(
                    returncode=proc.returncode,
                    stdout=_tail(stdout),
                    stderr=_tail(stderr),
                )
            errors.append(_cleanup("rm", "-f", name))
        receipt["cleanup_errors"] = [e for e in errors if e]
        try:
            write_receipt(out_dir, receipt)
        except OSError as e:
            print(f"WARNING: receipt.json not written: {e}", file=sys.stderr)
            if receipt["status"] == "pass":  # else keep the error already raised
                raise HelperError(f"receipt.json not written: {e}") from e
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    d = sub.add_parser("derive")
    d.add_argument("out")
    r = sub.add_parser("run")
    r.add_argument(
        "--image", required=True, help="image ID or name@sha256:digest (no default)"
    )
    r.add_argument(
        "--out", required=True, help="fresh absolute directory outside the repo"
    )
    r.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "check":
            print(json.dumps(check_assets(), indent=2))
        elif args.cmd == "derive":
            target = Path(args.out)
            data = dump(derive(json.loads(BASELINE.read_bytes())))
            with target.open("xb") as f:  # never overwrites
                f.write(data)
            print(f"wrote {target} sha256={sha256_bytes(data)}")
        else:
            result = run_smoke(args.image, args.out, args.timeout)
            print(
                f"PASS {len(result['assertions'])} assertions; artefacts in {args.out}"
            )
    except (HelperError, OSError, subprocess.SubprocessError) as e:
        print(f"FAIL: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
