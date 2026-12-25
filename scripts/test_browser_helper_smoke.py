"""Browser-helper validation assets: derivation, hardening, output rejection, lifecycle."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import browser_helper_smoke as bh
import pytest

IMAGE = "sha256:" + "a" * 64


def _baseline() -> dict:
    return json.loads(bh.BASELINE.read_bytes())


def test_shipped_assets_match_provenance_and_derivation():
    prov = json.loads(bh.PROVENANCE.read_text())
    hashes = bh.check_assets()
    assert hashes["baseline"] == prov["baseline"]["sha256"]
    assert hashes["candidate"] == prov["candidate"]["sha256"]
    # The candidate is reproduced byte for byte from the pinned baseline.
    assert bh.dump(bh.derive(_baseline())) == bh.CANDIDATE.read_bytes()


def test_candidate_adds_one_rule_without_setns():
    base, cand = _baseline(), json.loads(bh.CANDIDATE.read_bytes())
    assert cand["syscalls"][:-1] == base["syscalls"]
    rule = cand["syscalls"][-1]
    assert rule["names"] == ["clone", "unshare", "chroot"]
    assert rule["action"] == "SCMP_ACT_ALLOW"
    assert "args" not in rule
    assert "setns" not in rule["names"]
    # the baseline's own setns rule stays capability-gated, so setns is still denied to cap-drop ALL
    assert all(
        r.get("includes", {}).get("caps")
        for r in cand["syscalls"][:-1]
        if "setns" in r["names"]
    )


@pytest.mark.parametrize(
    "names", [["clone", "setns"], ["setns"], [], ["clone", "mount"], ["bpf"]]
)
def test_derive_refuses_other_syscalls(names):
    with pytest.raises(bh.HelperError):
        bh.derive(_baseline(), names)


def _tamper(mutate) -> tuple[bytes, bytes]:
    cand = json.loads(bh.CANDIDATE.read_bytes())
    mutate(cand)
    return bh.BASELINE.read_bytes(), json.dumps(cand, indent="\t").encode()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c["syscalls"][-1]["names"].append("setns"),
        lambda c: c["syscalls"][-1].update(
            args=[{"index": 0, "value": 1, "op": "SCMP_CMP_EQ"}]
        ),
        lambda c: c["syscalls"].append({"names": ["bpf"], "action": "SCMP_ACT_ALLOW"}),
        lambda c: c.update(defaultAction="SCMP_ACT_ALLOW"),
        lambda c: c["syscalls"].pop(0),
    ],
    ids=[
        "setns",
        "arg-filter",
        "second-rule",
        "default-allow",
        "baseline-rule-removed",
    ],
)
def test_check_candidate_rejects_tampering(mutate):
    with pytest.raises(bh.HelperError):
        bh.check_candidate(*_tamper(mutate))


def test_check_assets_rejects_hash_drift(tmp_path):
    for p in (bh.HELPER / "seccomp").iterdir():
        (tmp_path / "seccomp").mkdir(exist_ok=True)
        (tmp_path / "seccomp" / p.name).write_bytes(p.read_bytes())
    (tmp_path / "provenance.json").write_bytes(bh.PROVENANCE.read_bytes())
    assert bh.check_assets(tmp_path)
    (tmp_path / "seccomp" / "moby-default.json").write_bytes(
        bh.BASELINE.read_bytes() + b" "
    )
    with pytest.raises(bh.HelperError, match="pinned"):
        bh.check_assets(tmp_path)


@pytest.mark.parametrize(
    "image",
    [
        "debian:latest",
        "argus-project-runtime:argus-x",
        "sha256:abc",
        "",
        "x@sha256:short",
        "--privileged",
    ],
)
def test_image_must_be_a_digest(image):
    with pytest.raises(bh.HelperError):
        bh.check_image(image)


def test_image_accepts_id_and_repo_digest():
    assert bh.check_image(IMAGE)
    assert bh.check_image("registry.example/app@sha256:" + "b" * 64)


def _argv(out: Path) -> list[str]:
    return bh.docker_argv(IMAGE, out, "argus-browser-smoke-" + "0" * 16)


def test_docker_argv_is_hardened(tmp_path):
    argv = _argv(tmp_path)
    bh.assert_hardened(argv)
    assert argv.index(IMAGE) > argv.index("--entrypoint=/bin/sh")
    assert f"--security-opt=seccomp={bh.CANDIDATE}" in argv


@pytest.mark.parametrize(
    "extra",
    [
        "--privileged",
        "--cap-add=SYS_ADMIN",
        "--security-opt=seccomp=unconfined",
        "--security-opt seccomp=unconfined",
        "--security-opt=seccomp:unconfined",
        "--security-opt=apparmor=unconfined",
        "--network=host",
        "--network=bridge",
        "--net bridge",
        "--ipc=host",
        "--pid=host",
        "--pid host",
        "--user=0:0",
        "-u 0:0",
        "--memory=0",
        "--memory=2g",  # even a harmless repeat: nothing may follow the checked value
        "--read-only=false",
        "--device=/dev/fuse",
        "--env=HOME=/root",
        "--volume=/var/run/docker.sock:/s",
        "-v /:/host",
        "--no-sandbox",
    ],
)
def test_assert_hardened_rejects_added_and_overriding_options(tmp_path, extra):
    argv = _argv(tmp_path)
    at = argv.index(IMAGE)
    for bad in (
        [*argv[:at], *extra.split(), *argv[at:]],  # docker lets the last one win
        [*argv[:2], *extra.split(), *argv[2:]],
        [*argv, *extra.split()],
    ):
        with pytest.raises(bh.HelperError, match="forbidden"):
            bh.assert_hardened(bad)


@pytest.mark.parametrize("flag", [*bh.REQUIRED_ARGV, bh.INNER_COMMAND])
def test_assert_hardened_rejects_missing_protection(tmp_path, flag):
    argv = _argv(tmp_path)
    with pytest.raises(bh.HelperError, match="missing"):
        bh.assert_hardened([a for a in argv if a != flag])


@pytest.mark.parametrize("profile", [bh.BASELINE, "/tmp/permissive.json"])
def test_assert_hardened_accepts_only_the_candidate_profile(tmp_path, profile):
    argv = [a.replace(str(bh.CANDIDATE), str(profile)) for a in _argv(tmp_path)]
    with pytest.raises(bh.HelperError, match="missing"):
        bh.assert_hardened(argv)


def test_assert_hardened_requires_the_inner_timeout(tmp_path):
    argv = _argv(tmp_path)
    unbounded = argv[-1].replace("timeout -k 5 90 ", "")
    assert unbounded != argv[-1]
    with pytest.raises(bh.HelperError, match="missing"):
        bh.assert_hardened([*argv[:-1], unbounded])


needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


@needs_node
def test_smoke_fails_closed_on_an_uncaught_error(tmp_path):
    # No `chromium` on PATH: the spawn error arrives as an event, outside any try block.
    proc = subprocess.run(
        [str(shutil.which("node")), str(bh.SMOKE), str(tmp_path)],
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 3 and "ENOENT" in proc.stderr, proc.stderr
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["all_pass"] is False and "ENOENT" in result["error"]


@needs_node
def test_smoke_fails_closed_when_the_output_directory_is_unusable(tmp_path):
    # A plain file as OUTDIR: unlike mode bits, this also fails for root.
    out = tmp_path / "out"
    out.write_text("")
    proc = subprocess.run(
        [str(shutil.which("node")), str(bh.SMOKE), str(out)],
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 3, proc.stderr
    assert "ALL_PASS=false" in proc.stdout and "not written" in proc.stderr


UID_1000 = "\t".join(["1000"] * 4)
NO_CAPS, SYS_CHROOT, ALL_CAPS = "0" * 16, "0000000000200000", "000001ffffffffff"


def _fake_process(proc: Path, pid: int, argv: str, **over: str) -> None:
    """One /proc entry; `caps` sets are Inh, Prm, Eff, Bnd, Amb."""
    d = proc / str(pid)
    (d / "ns").mkdir(parents=True)
    (d / "attr").mkdir()
    nested = over.get("userns") == "nested"
    caps = dict.fromkeys(("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"), NO_CAPS)
    if nested:
        caps["CapBnd"] = ALL_CAPS  # what the kernel gives every new user namespace
    fields = {
        "State": "S (sleeping)",
        "PPid": "0",
        "Uid": UID_1000,
        "Gid": UID_1000,
        **caps,
        "NoNewPrivs": "1",
        "Seccomp": "2",
    }
    fields |= {k: v for k, v in over.items() if k in fields}
    (d / "status").write_text("".join(f"{k}:\t{v}\n" for k, v in fields.items()))
    (d / "cmdline").write_text("".join(f"{a}\0" for a in argv.split()))
    (d / "attr" / "current").write_text("docker-default (enforce)\n")
    for name in ("uid_map", "gid_map"):
        (d / name).write_text("1000 1000 1\n" if nested else "0 0 4294967295\n")
    for name in ("user", "net", "pid"):
        (d / "ns" / name).symlink_to(f"{name}:[{over.get('userns', 'container')}]")


def _failed_proc_assertions(tmp_path: Path, *changes: tuple) -> set[str]:
    """Names smoke.mjs fails for a healthy Chromium process tree with `changes` applied."""
    tree: dict[int, tuple[str, dict[str, str]]] = {
        1: ("timeout -k 5 90 node /probe/smoke.mjs /out", {}),
        7: ("node /probe/smoke.mjs /out", {"PPid": "1"}),
        20: ("/usr/lib/chromium/chromium --headless=new", {"PPid": "7"}),
        # Chromium starts this one, with this switch, on every healthy run.
        21: ("/usr/lib/chromium/chromium --type=zygote --no-zygote-sandbox", {}),
        22: (
            "/usr/lib/chromium/chromium --type=zygote",
            {"userns": "nested", "CapPrm": SYS_CHROOT, "CapEff": SYS_CHROOT},
        ),
        23: ("/usr/lib/chromium/chromium --type=renderer", {"userns": "nested"}),
        24: ("", {"State": "Z (zombie)"}),
    }
    for pid, argv, over in changes:
        old_argv, old = tree.get(pid, ("", {}))
        tree[pid] = (old_argv if argv is None else argv, {**old, **over})
    proc = tmp_path / "proc"
    for pid, (argv, over) in tree.items():
        _fake_process(proc, pid, argv, **over)
    script = (
        f"import {{ inspectProcs, procAssertions }} from {json.dumps(bh.SMOKE.as_uri())};"
        f"const seen = inspectProcs(20, {json.dumps(str(proc))}, '7');"
        "console.log(JSON.stringify(procAssertions(seen)));"
    )
    run = subprocess.run(
        [str(shutil.which("node")), "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assertions = json.loads(run.stdout)
    assert {a["name"] for a in assertions} <= set(bh.REQUIRED_ASSERTIONS)
    return {a["name"] for a in assertions if not a["ok"]}


@needs_node
def test_proc_assertions_accept_a_healthy_process_tree(tmp_path):
    assert _failed_proc_assertions(tmp_path) == set()


@needs_node
@pytest.mark.parametrize(
    ("change", "failed"),
    [
        # Nested processes: every set they hold counts, not only the effective one.
        ((22, None, {"CapPrm": ALL_CAPS}), "nested_caps_only_sys_chroot_bit21"),
        ((22, None, {"CapInh": ALL_CAPS}), "nested_caps_only_sys_chroot_bit21"),
        ((22, None, {"CapAmb": ALL_CAPS}), "nested_caps_only_sys_chroot_bit21"),
        ((23, None, {"CapPrm": SYS_CHROOT}), "renderers_nested_zero_caps"),
        ((20, None, {"CapPrm": SYS_CHROOT}), "container_userns_procs_zero_caps"),
        *(
            ((pid, f"chromium {kind} {flag}", {}), "no_bypass_flag_in_any_argv")
            for pid, kind, flag in [
                (20, "", "--no-sandbox"),
                (20, "", "--disable-gpu-sandbox"),
                (20, "", "--disable-landlock-sandbox"),
                (20, "", "-disable-landlock-sandbox"),
                (20, "", "--no-zygote-sandbox"),
                (23, "--type=renderer", "--no-zygote-sandbox"),
                (21, "--type=zygote --no-zygote-sandbox", "--disable-gpu-sandbox"),
            ]
        ),
        # Processes not named after Chromium are held to the same assertions.
        ((30, "/tmp/helper", {"Uid": "0\t0\t0\t0"}), "all_uid_gid_1000"),
        ((30, "/proc/self/exe --no-sandbox", {}), "no_bypass_flag_in_any_argv"),
        ((30, "", {}), "every_proc_has_argv"),
    ],
)
def test_proc_assertions_reject(tmp_path, change, failed):
    assert _failed_proc_assertions(tmp_path, change) == {failed}


def test_smoke_script_never_disables_the_sandbox():
    text = bh.SMOKE.read_text()
    launch = text[
        text.index("const args = [") : text.index("];", text.index("const args = ["))
    ]
    for flag in (
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-namespace-sandbox",
        "--disable-gpu-sandbox",
        "--no-zygote-sandbox",
        "--disable-landlock-sandbox",
    ):
        assert flag not in launch
    assert "/home/" not in text


def test_out_dir_rules(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    fresh = bh.prepare_out_dir(str(tmp_path / "out"), repo)
    assert fresh.is_dir()
    assert bh.prepare_out_dir(str(fresh), repo) == fresh  # empty is fine
    (fresh / "stale").write_text("x")
    for bad, why in [
        (str(fresh), "new or empty"),
        ("relative/out", "absolute"),
        (str(repo / "out"), "outside the repository"),
        (str(repo), "outside the repository"),
        (str(tmp_path), "outside the repository"),
        (str(tmp_path / "a:b"), "must not contain"),
        (str(tmp_path / "missing" / "out"), "parent"),
    ]:
        with pytest.raises(bh.HelperError, match=why):
            bh.prepare_out_dir(bad, repo)
    # an existing empty directory owned by someone else is refused, never chmod 0777
    other = tmp_path / "other-owner"
    other.mkdir()
    monkeypatch.setattr(bh.os, "getuid", lambda: other.stat().st_uid + 1)
    with pytest.raises(bh.HelperError, match="owned by the current user"):
        bh.prepare_out_dir(str(other), repo)
    assert (other.stat().st_mode & 0o777) != 0o777
    monkeypatch.undo()
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    with pytest.raises(bh.HelperError, match="symlink"):
        bh.prepare_out_dir(str(link), repo)


@pytest.mark.parametrize(
    "bad",
    [float("nan"), float("inf"), -1, 0, 0.0, bh.MAX_TIMEOUT + 1, 10**9, "5", None],
)
def test_timeout_must_be_finite_and_bounded(bad):
    with pytest.raises(bh.HelperError):
        bh.check_timeout(bad)


def test_timeout_accepts_the_bounds():
    assert bh.check_timeout(bh.DEFAULT_TIMEOUT) == bh.DEFAULT_TIMEOUT
    assert bh.check_timeout(bh.MAX_TIMEOUT) == bh.MAX_TIMEOUT


def test_host_uid_must_be_1000(monkeypatch):
    monkeypatch.setattr(bh.os, "getuid", lambda: 1001)
    with pytest.raises(bh.HelperError, match="uid 1000"):
        bh.require_host_uid_1000()
    monkeypatch.setattr(bh.os, "getuid", lambda: 1000)
    bh.require_host_uid_1000()


# ------------------------------------------------------------ output rejection


def _good_output(out: Path) -> dict:
    png = bh.PNG_MAGIC + b"x" * 2000
    dl = bh.SERVED_DOWNLOAD
    (out / "downloads").mkdir(parents=True)
    (out / "screenshot.png").write_bytes(png)
    (out / "downloads" / "dl.bin").write_bytes(dl)
    result = {
        "assertions": [{"name": n, "ok": True} for n in bh.REQUIRED_ASSERTIONS],
        "all_pass": True,
        "steps": {
            "screenshot": {"sha256": hashlib.sha256(png).hexdigest()},
            "download": {"expected_sha256": hashlib.sha256(dl).hexdigest()},
        },
    }
    (out / "result.json").write_text(json.dumps(result))
    return result


def _rewrite(out: Path, mutate) -> None:
    result = json.loads((out / "result.json").read_text())
    mutate(result)
    (out / "result.json").write_text(json.dumps(result))


def test_verify_output_accepts_complete_pass(tmp_path):
    _good_output(tmp_path)
    assert bh.verify_output(tmp_path)["all_pass"] is True


def _fail_one(r):
    r["assertions"][3]["ok"] = False


def _drop_one(r):
    r["assertions"].pop()


def _truthy_string(r):
    r["assertions"][0]["ok"] = "true"


def _all_pass_false(r):
    r["all_pass"] = False


def _error(r):
    r["error"] = "boom"


def _wrong_shot_hash(r):
    r["steps"]["screenshot"]["sha256"] = "0" * 64


def _wrong_dl_hash(r):
    r["steps"]["download"]["expected_sha256"] = "0" * 64


def _duplicate_name(r):
    r["assertions"].append(dict(r["assertions"][0]))


@pytest.mark.parametrize(
    "mutate",
    [
        _fail_one,
        _drop_one,
        _truthy_string,
        _all_pass_false,
        _error,
        _wrong_shot_hash,
        _wrong_dl_hash,
        _duplicate_name,
    ],
)
def test_verify_output_rejects(tmp_path, mutate):
    _good_output(tmp_path)
    _rewrite(tmp_path, mutate)
    with pytest.raises(bh.HelperError):
        bh.verify_output(tmp_path)


def test_verify_output_checks_the_served_constant_not_self_reported_hash(tmp_path):
    # a self-consistent but wrong download (e.g. an error page) must not pass
    _good_output(tmp_path)
    other = b"<html>error</html>"
    (tmp_path / "downloads" / "dl.bin").write_bytes(other)
    _rewrite(
        tmp_path,
        lambda r: r["steps"]["download"].update(
            expected_sha256=hashlib.sha256(other).hexdigest()
        ),
    )
    with pytest.raises(bh.HelperError, match="known served"):
        bh.verify_output(tmp_path)


@pytest.mark.parametrize(
    "remove", ["result.json", "screenshot.png", "downloads/dl.bin"]
)
def test_verify_output_rejects_missing_artefacts(tmp_path, remove):
    _good_output(tmp_path)
    (tmp_path / remove).unlink()
    with pytest.raises(bh.HelperError):
        bh.verify_output(tmp_path)


def test_verify_output_rejects_non_png_and_symlinks(tmp_path):
    _good_output(tmp_path)
    (tmp_path / "screenshot.png").write_bytes(b"not a png")
    with pytest.raises(bh.HelperError):
        bh.verify_output(tmp_path)
    _good_output_again = tmp_path / "other"
    _good_output_again.mkdir()
    _good_output(_good_output_again)
    (_good_output_again / "link").symlink_to("/etc/passwd")
    with pytest.raises(bh.HelperError, match="symlink"):
        bh.verify_output(_good_output_again)


@pytest.mark.parametrize("name", ["result.json", "downloads/extra"])
def test_verify_output_rejects_a_fifo_without_waiting_on_it(tmp_path, name):
    _good_output(tmp_path)
    fifo = tmp_path / name
    fifo.unlink(missing_ok=True)
    os.mkfifo(fifo)
    # A writer, so that code which does open the FIFO fails here instead of hanging the suite.
    with subprocess.Popen(["/bin/sh", "-c", 'echo {} > "$0"', str(fifo)]) as writer:
        try:
            with pytest.raises(bh.HelperError, match="special file"):
                bh.verify_output(tmp_path)
            with pytest.raises(bh.HelperError, match="special file"):
                bh.read_artefact(fifo)  # also when it appears after the directory scan
        finally:
            writer.kill()


def test_verify_output_bounds_what_it_reads(tmp_path):
    _good_output(tmp_path)
    os.truncate(tmp_path / "result.json", bh.MAX_ARTEFACT_BYTES + 1)  # sparse
    with pytest.raises(bh.HelperError, match="larger than"):
        bh.verify_output(tmp_path)


# -------------------------------------------------------------------- lifecycle


class _FakeProc:
    def __init__(self, hang: bool, rc: int = 0):
        self.hang, self.returncode, self.killed = hang, rc, False

    def communicate(self, timeout=None):
        if self.hang and not self.killed and timeout is not None:
            raise subprocess.TimeoutExpired("docker", timeout)
        return "", ""

    def poll(self):
        return None if self.hang and not self.killed else self.returncode

    def kill(self):
        self.killed = True


def _patch_docker(monkeypatch, proc: _FakeProc) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def fake_docker(*args, timeout=30):
        calls.append(args)
        return subprocess.CompletedProcess(
            args, 0, IMAGE + "\n" if args[0] == "image" else "", ""
        )

    monkeypatch.setattr(bh, "_docker", fake_docker)
    monkeypatch.setattr(bh, "require_host_uid_1000", lambda: None)
    monkeypatch.setattr(bh.subprocess, "Popen", lambda *a, **k: proc)
    return calls


def test_timeout_kills_and_removes_only_the_named_container(tmp_path, monkeypatch):
    proc = _FakeProc(hang=True)
    calls = _patch_docker(monkeypatch, proc)
    with pytest.raises(bh.HelperError, match="exceeded"):
        bh.run_smoke(IMAGE, str(tmp_path / "out"), timeout=0.01)
    kills = [c for c in calls if c[0] == "kill"]
    removes = [c for c in calls if c[0] == "rm"]
    assert proc.killed and len(kills) == 1 and len(removes) == 1
    assert kills[0][1] == removes[0][2] and kills[0][1].startswith(
        "argus-browser-smoke-"
    )
    assert removes[0][1] == "-f"


REFUSED = "Error response from daemon: permission denied"


@pytest.mark.parametrize(
    ("command", "stderr", "reported"),
    [
        ("kill", REFUSED, True),
        ("rm", REFUSED, True),
        ("rm", "Error: No such container: x", False),  # `--rm` was faster
    ],
)
def test_a_failing_cleanup_command_is_reported(
    tmp_path, monkeypatch, capsys, command, stderr, reported
):
    calls = _patch_docker(monkeypatch, _FakeProc(hang=True))
    working = bh._docker

    def failing(*args, timeout=30):
        done = working(*args, timeout=timeout)
        if args[0] == command:
            done.returncode, done.stderr = 1, stderr
        return done

    monkeypatch.setattr(bh, "_docker", failing)
    out = tmp_path / "out"
    assert (
        bh.main(["run", "--image", IMAGE, "--out", str(out), "--timeout", "0.01"]) == 1
    )
    assert [c[0] for c in calls] == ["image", "kill", "rm"]
    receipt = json.loads((out / "receipt.json").read_text())
    printed = capsys.readouterr().err
    assert "removed" not in printed + receipt["error"]
    container = calls[-1][-1]
    if reported:
        [error] = receipt["cleanup_errors"]
        assert (
            stderr in error
            and container in error
            and error.startswith(f"docker {command}")
        )
        assert f"WARNING: cleanup `docker {command}" in printed and stderr in printed
    else:
        assert receipt["cleanup_errors"] == [] and "WARNING" not in printed


def test_nonzero_exit_fails_and_still_removes(tmp_path, monkeypatch):
    calls = _patch_docker(monkeypatch, _FakeProc(hang=False, rc=3))
    with pytest.raises(bh.HelperError, match="exited 3"):
        bh.run_smoke(IMAGE, str(tmp_path / "out"))
    assert [c[0] for c in calls].count("rm") == 1


def test_receipt_is_written_on_failure(tmp_path, monkeypatch):
    _patch_docker(monkeypatch, _FakeProc(hang=False, rc=3))
    out = tmp_path / "out"
    with pytest.raises(bh.HelperError):
        bh.run_smoke(IMAGE, str(out))
    receipt = json.loads((out / "receipt.json").read_text())
    assert receipt["status"] == "fail" and receipt["returncode"] == 3
    assert receipt["image_resolved_id"] == IMAGE and receipt["timed_out"] is False
    assert "--cap-drop=ALL" in receipt["argv"] and "exited 3" in receipt["error"]


def test_stuck_kill_still_removes_and_writes_the_receipt(tmp_path, monkeypatch):
    proc = _FakeProc(hang=True)
    calls = _patch_docker(monkeypatch, proc)
    working = bh._docker

    def stuck_kill(*args, timeout=30):
        if args[0] == "kill":
            raise subprocess.TimeoutExpired("docker kill", timeout)
        return working(*args, timeout=timeout)

    monkeypatch.setattr(bh, "_docker", stuck_kill)
    out = tmp_path / "out"
    with pytest.raises(bh.HelperError, match="exceeded"):
        bh.run_smoke(IMAGE, str(out), timeout=0.01)
    assert proc.killed and [c[0] for c in calls].count("rm") == 1
    receipt = json.loads((out / "receipt.json").read_text())
    assert receipt["timed_out"] is True and "kill" in receipt["cleanup_errors"][0]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_a_stop_signal_removes_the_container_and_writes_the_receipt(tmp_path, sig):
    """A real runner process: the fake client signals it mid-run, then again during cleanup."""
    calls, out = tmp_path / "calls", tmp_path / "out"
    docker = tmp_path / "docker.sh"
    docker.write_text(
        f"""echo "$*" >> {calls}
case $1 in
  image) echo {IMAGE} ;;
  run) kill -{int(sig)} $PPID; exec sleep 60 ;;
  kill) kill -{int(sig)} $PPID ;;
esac
"""
    )
    # Started through sh, since the temporary directory may be mounted noexec.
    runner = f"""
import signal, subprocess, sys
import browser_helper_smoke as bh
signal.signal({int(sig)}, signal.SIG_DFL)
popen = subprocess.Popen
subprocess.Popen = lambda a, **k: popen(["/bin/sh", {str(docker)!r}, *a[1:]], **k)
bh.require_host_uid_1000 = lambda: None
sys.exit(bh.main(["run", "--image", {IMAGE!r}, "--out", {str(out)!r}]))
"""
    proc = subprocess.run(
        [sys.executable, "-c", runner],
        env={**os.environ, "PYTHONPATH": str(Path(bh.__file__).parent)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1 and f"interrupted by {sig.name}" in proc.stderr
    lines = calls.read_text().splitlines()
    name = lines[1].split()[1].removeprefix("--name=")
    assert lines[2:] == [f"kill {name}", f"rm -f {name}"]
    receipt = json.loads((out / "receipt.json").read_text())
    assert receipt["status"] == "fail" and sig.name in receipt["error"]
    assert receipt["cleanup_errors"] == []


def test_receipt_records_timeout(tmp_path, monkeypatch):
    _patch_docker(monkeypatch, _FakeProc(hang=True))
    out = tmp_path / "out"
    with pytest.raises(bh.HelperError):
        bh.run_smoke(IMAGE, str(out), timeout=0.01)
    receipt = json.loads((out / "receipt.json").read_text())
    assert receipt["timed_out"] is True and receipt["timeout_s"] == 0.01
    assert receipt["status"] == "fail"


@pytest.mark.parametrize("planted", ["symlink", "fifo"])
def test_receipt_replaces_what_the_container_planted(tmp_path, monkeypatch, planted):
    out, victim = tmp_path / "out", tmp_path / "victim"
    victim.write_text("precious")
    readers = []

    class Planting(_FakeProc):
        def communicate(self, timeout=None):
            path = out / "receipt.json"
            if timeout is not None and planted == "symlink":
                path.symlink_to(victim)
            elif timeout is not None:
                os.mkfifo(path)
                # A reader, so that code which opens the FIFO fails here instead of hanging.
                readers.append(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
            return super().communicate(timeout)

    _patch_docker(monkeypatch, Planting(hang=False, rc=3))
    with pytest.raises(bh.HelperError, match="exited 3"):
        bh.run_smoke(IMAGE, str(out))
    for fd in readers:
        os.close(fd)
    assert victim.read_text() == "precious"
    receipt = out / "receipt.json"
    assert receipt.is_file() and not receipt.is_symlink()
    assert json.loads(receipt.read_text())["returncode"] == 3
    assert [p.name for p in out.iterdir()] == ["receipt.json"]


@pytest.mark.parametrize(("rc", "error"), [(3, "exited 3"), (0, "not written")])
def test_an_unwritable_receipt_fails_the_run_and_keeps_its_error(
    tmp_path, monkeypatch, capsys, rc, error
):
    out = tmp_path / "out"

    class Planting(_FakeProc):
        def communicate(self, timeout=None):
            (out / "receipt.json").mkdir(exist_ok=True)
            return super().communicate(timeout)

    _patch_docker(monkeypatch, Planting(hang=False, rc=rc))
    monkeypatch.setattr(bh, "verify_output", lambda d: {"assertions": []})
    handler = signal.getsignal(signal.SIGTERM)
    with pytest.raises(bh.HelperError, match=error):
        bh.run_smoke(IMAGE, str(out))
    assert "receipt.json not written" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGTERM) == handler
    assert [p.name for p in out.iterdir()] == ["receipt.json"]


def test_receipt_records_pass(tmp_path, monkeypatch):
    _patch_docker(monkeypatch, _FakeProc(hang=False, rc=0))
    out = tmp_path / "out"
    monkeypatch.setattr(bh, "verify_output", lambda d: {"assertions": []})
    bh.run_smoke(IMAGE, str(out))
    assert json.loads((out / "receipt.json").read_text())["status"] == "pass"


def test_invalid_timeout_has_no_side_effects(tmp_path, monkeypatch):
    calls = _patch_docker(monkeypatch, _FakeProc(hang=False))
    with pytest.raises(bh.HelperError):
        bh.run_smoke(IMAGE, str(tmp_path / "out"), timeout=float("nan"))
    assert calls == [] and not (tmp_path / "out").exists()


def test_resolved_image_id_must_match_an_id_request(tmp_path, monkeypatch):
    def fake_docker(*args, timeout=30):
        return subprocess.CompletedProcess(args, 0, "sha256:" + "c" * 64 + "\n", "")

    monkeypatch.setattr(bh, "_docker", fake_docker)
    monkeypatch.setattr(bh, "require_host_uid_1000", lambda: None)
    with pytest.raises(bh.HelperError, match="mismatch"):
        bh.run_smoke(IMAGE, str(tmp_path / "out"))
    assert not (tmp_path / "out").exists()


def test_missing_image_is_not_pulled(tmp_path, monkeypatch):
    def fake_docker(*args, timeout=30):
        return subprocess.CompletedProcess(args, 1, "", "no such image")

    monkeypatch.setattr(bh, "_docker", fake_docker)
    monkeypatch.setattr(bh, "require_host_uid_1000", lambda: None)
    with pytest.raises(bh.HelperError, match="not available locally"):
        bh.run_smoke(IMAGE, str(tmp_path / "out"))
    assert not (tmp_path / "out").exists()
