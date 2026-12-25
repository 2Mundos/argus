"""Container run arguments, teardown and the orphan sweep, against a stub Docker."""

import asyncio
import os
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from argus_worker.runner import (
    INSTANCE_LABEL,
    LAUNCH_LABEL,
    STREAM_LINE_MAX,
    ContainerRunner,
    ContainerSpec,
    Mount,
    SpecError,
    SubprocessDocker,
    _stream_lines,
    build_run_args,
)
from worker_support import StubDocker

SECCOMP = Path("packages/worker-tools/security/argus-codex-worker.seccomp.json")


def spec(**over) -> ContainerSpec:
    base = {
        "name": "c1",
        "image": "agent:1",
        "instance_id": "inst-1",
        "task_id": "t1",
        "env": {"ARGUS_PROXY_TOKEN_ENGINE": "pt-1"},
        "mounts": (Mount("/ws/inst-1", "/ws/inst-1"),),
        "seccomp_profile": SECCOMP,
        "apparmor_profile": "argus-codex-worker",
    }
    return ContainerSpec(**(base | over))


def pairs(args: list[str]) -> list[tuple[str, str]]:
    return list(pairwise(args))


def test_run_args_are_locked_down() -> None:
    args = build_run_args(spec(cpus="1.5", memory="2g", pids_limit=99))
    assert "--read-only" in args
    assert ("--cap-drop", "ALL") in pairs(args)
    assert ("--security-opt", "no-new-privileges") in pairs(args)
    assert ("--cpus", "1.5") in pairs(args)
    assert ("--memory", "2g") in pairs(args)
    assert ("--pids-limit", "99") in pairs(args)
    assert sum(1 for a in args if a == "--tmpfs") >= 1
    assert ("--security-opt", f"seccomp={SECCOMP}") in pairs(args)
    assert ("--security-opt", "apparmor=argus-codex-worker") in pairs(args)
    assert ("--label", "argus.worker.instance=inst-1") in pairs(args)
    assert ("--label", "argus.worker.task=t1") in pairs(args)
    assert "--privileged" not in args
    assert not any("docker.sock" in a for a in args)
    assert "--init" in args
    assert args[-3:] == ["agent:1", "sleep", "infinity"]


@pytest.mark.parametrize(
    "bad",
    [
        {"mounts": (Mount("/var/run/docker.sock", "/var/run/docker.sock"),)},
        {"mounts": (Mount("/x", "/run/docker.sock"),)},
        {"env": {"ARGUS_AGENT_TOKEN": "x"}},
        {"env": {"OPENAI_API_KEY": "x"}},
        {"env": {"GITHUB_TOKEN": "x"}},
        {"env": {"HARMLESS": "agent-secret"}},
        {"env": {"ARGUS_MERGE_AUTH_KEY_2": "x"}},
        {"env": {"ARGUS_MERGE_AUTH_TOKEN": "x"}},
        {"codex_bwrap": True, "seccomp_profile": None},
    ],
)
async def test_unsafe_specs_are_refused_before_docker_runs(bad: dict) -> None:
    docker = StubDocker()
    runner = ContainerRunner(docker, "inst-1", forbidden_values=["agent-secret"])
    with pytest.raises(SpecError):
        await runner.start(spec(**bad))
    assert docker.calls == []


async def test_the_container_must_carry_this_workers_instance_label() -> None:
    runner = ContainerRunner(StubDocker(), "inst-1")
    with pytest.raises(SpecError):
        await runner.start(spec(instance_id="someone-else"))


def test_the_codex_bwrap_hook_marks_the_sandbox() -> None:
    args = build_run_args(spec(codex_bwrap=True))
    assert "ARGUS_CODEX_SANDBOX=bwrap" in args


STOP_NAME = "argus-inst-1-task-1"
STOP_ID = "e" * 64


def _owned(docker: StubDocker, *, label: str = "inst-1") -> None:
    docker.by_id[STOP_ID] = (STOP_NAME, label)


async def test_stop_sends_sigterm_and_removes_without_sigkill_when_it_exits() -> None:
    docker = StubDocker(honors_sigterm=True)
    _owned(docker)
    await ContainerRunner(docker, "inst-1").stop(STOP_ID, 5, name=STOP_NAME)
    assert [c[0] for c in docker.calls] == ["inspect", "kill", "wait", "rm"]
    assert docker.calls[1] == ("kill", "--signal", "SIGTERM", STOP_ID)
    assert docker.calls[3] == ("rm", "-f", STOP_ID)


async def test_stop_escalates_to_sigkill_when_sigterm_is_ignored() -> None:
    docker = StubDocker(honors_sigterm=False)
    _owned(docker)
    await ContainerRunner(docker, "inst-1").stop(STOP_ID, 0, name=STOP_NAME)
    kills = [c[2] for c in docker.calls if c[0] == "kill"]
    assert kills == ["SIGTERM", "SIGKILL"]
    assert docker.verbs()[-1] == "rm"
    assert {c[-1] for c in docker.calls if c[0] in ("kill", "rm")} == {STOP_ID}


@pytest.mark.parametrize("hung", ["kill", "rm"])
async def test_stop_bounds_every_docker_call_and_reports_it(hung: str) -> None:
    """A hung kill or rm is cancelled at its own deadline (its client is the one
    cancelled, nothing is left in flight) and the stop reports False."""

    class Hanging(StubDocker):
        inflight = 0

        async def run(self, *args: str) -> tuple[int, str, str]:
            if args[0] == hung:
                self.calls.append(args)
                self.inflight += 1
                try:
                    await asyncio.Event().wait()
                finally:
                    self.inflight -= 1
            return await super().run(*args)

    docker = Hanging()
    _owned(docker)
    ok = await ContainerRunner(docker, "inst-1").stop(
        STOP_ID, 5, name=STOP_NAME, call_timeout_s=0.01
    )
    assert ok is False and docker.inflight == 0


@pytest.mark.parametrize("case", ["no-id", "absent", "foreign", "wrong-name"])
async def test_stop_never_acts_without_a_verified_id(case: str) -> None:
    """Names are reused: nothing is killed or removed unless the exact recorded id
    exists, carries this instance's label and the expected name."""
    docker = StubDocker()
    runner = ContainerRunner(docker, "inst-1")
    if case == "foreign":
        _owned(docker, label="someone-else")
    elif case == "wrong-name":
        docker.by_id[STOP_ID] = ("argus-inst-1-other-9", "inst-1")
    # a replacement carrying the attempt's name, with the same label, is running
    docker.by_id["f" * 64] = (STOP_NAME, "inst-1")
    docker.running_ids.add("f" * 64)
    ref = None if case == "no-id" else STOP_ID
    await runner.stop(ref, 0, name=STOP_NAME)
    assert [c for c in docker.calls if c[0] in ("kill", "rm", "stop", "wait")] == []
    assert docker.by_id["f" * 64] == (STOP_NAME, "inst-1")


async def test_orphan_sweep_removes_only_this_instances_labelled_containers() -> None:
    docker = StubDocker()
    docker.orphans = ["aaa", "bbb"]
    reaped = await ContainerRunner(docker, "inst-1").reap_orphans()
    assert reaped == ["aaa", "bbb"]
    assert docker.calls[0] == (
        "ps",
        "-aq",
        "--filter",
        "label=argus.worker.instance=inst-1",
    )
    assert docker.calls[1] == ("rm", "-f", "aaa", "bbb")


async def test_orphan_sweep_with_nothing_to_remove_runs_no_rm() -> None:
    docker = StubDocker()
    assert await ContainerRunner(docker, "inst-1").reap_orphans() == []
    assert docker.verbs() == ["ps"]


@pytest.mark.skipif(
    os.environ.get("ARGUS_DOCKER_TESTS") != "1",
    reason="set ARGUS_DOCKER_TESTS=1 (needs a Docker daemon)",
)
async def test_real_docker_lifecycle_and_sweep() -> None:
    # busybox's CMD is `sh`, which exits at once without stdin, like the worker-agent
    # image's `node`: the spec's default command must keep the container up.
    image = os.environ.get("ARGUS_WORKER_TEST_IMAGE", "busybox:stable")
    docker = SubprocessDocker()
    runner = ContainerRunner(docker, "argus-worker-test")
    await runner.reap_orphans()
    s = spec(
        name="argus-worker-test-1",
        image=image,
        instance_id="argus-worker-test",
        env={},
        mounts=(),
        seccomp_profile=None,
        apparmor_profile=None,
    )
    await runner.start(s)
    try:
        _, out, _ = await docker.run(
            "inspect", "-f", "{{.HostConfig.ReadonlyRootfs}}", s.name
        )
        assert out.strip() == "true"
        code, _, err = await docker.run("exec", s.name, "true")
        assert code == 0, err
        # SIGTERM ends it (143) instead of waiting out the grace for SIGKILL (137)
        await docker.run("stop", "--time", "60", s.name)
        _, out, _ = await docker.run("inspect", "-f", "{{.State.ExitCode}}", s.name)
        assert out.strip() == "143"
    finally:
        await runner.stop(s.name, 5)
    assert await runner.reap_orphans() == []


async def test_stream_lines_hands_over_each_line_and_keeps_all_output() -> None:
    reader = asyncio.StreamReader()
    long = b"x" * (STREAM_LINE_MAX + 1)
    reader.feed_data(b'{"a":1}\n{"b"')
    reader.feed_data(b":2}\n" + long + b"\ntail")
    reader.feed_eof()
    seen: list[str] = []

    def on_line(line: str) -> None:
        seen.append(line)
        if line == "tail":
            raise RuntimeError("a failing callback never loses output")

    out = await _stream_lines(reader, on_line)
    assert seen == ['{"a":1}', '{"b":2}', "tail"]  # the oversized line is skipped
    assert out == b'{"a":1}\n{"b":2}\n' + long + b"\ntail"


class InspectDocker:
    """Answers `inspect` from a table and records every call."""

    def __init__(self, answer: tuple[int, str, str]) -> None:
        self.answer = answer
        self.calls: list[tuple[str, ...]] = []

    async def run(self, *args: str, **kw: object) -> tuple[int, str, str]:
        self.calls.append(args)
        return self.answer if args[0] == "inspect" else (0, "", "")

    def destructive(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[0] in ("kill", "rm", "stop")]


@pytest.mark.parametrize(
    ("state", "oom"),
    [
        ((0, "false|137|true|/c1\n", ""), True),
        ((0, "false|137|false|/c1\n", ""), False),  # a plain SIGKILL
        ((0, "false|1|true|/c1\n", ""), False),
        ((0, "true|137|true|/c1\n", ""), False),
        ((0, "false|137|true|/other\n", ""), False),
        ((1, "", "No such container"), False),
    ],
)
async def test_an_oom_kill_needs_the_runtimes_whole_evidence(
    state: tuple[int, str, str], oom: bool
) -> None:
    info = await ContainerRunner(InspectDocker(state), "inst-1").wait("c1")
    assert info.oom_killed is oom


CID = "a" * 64
OWN = "argus-inst-1-task-1"


@pytest.mark.parametrize(
    ("name", "answer"),
    [
        ("leftover", (0, f"{CID}|/leftover|inst-1|true", "")),  # synthetic key
        ("postgres", (0, f"{CID}|/postgres|inst-1|true", "")),  # foreign name
        ("argus-inst-2-task-1", (0, f"{CID}|/x|inst-1|true", "")),  # other instance
        (OWN, (0, f"{CID}|/{OWN}|other|true", "")),  # foreign label
        (OWN, (0, f"{CID}|/{OWN}||true", "")),  # unlabelled
        (OWN, (0, f"{CID}|/someone-else|inst-1|true", "")),  # not that name
        (OWN, (0, f"{CID}|/{OWN}|inst-1-b|true", "")),  # instance prefix clash
        (OWN, (0, "garbage", "")),  # unparseable
        (OWN, (1, "", "Cannot connect to the Docker daemon")),  # daemon trouble
    ],
)
async def test_confirm_stopped_never_touches_what_it_cannot_prove_is_its_own(
    name: str, answer: tuple[int, str, str]
) -> None:
    docker = InspectDocker(answer)
    runner = ContainerRunner(docker, "inst-1")
    assert await runner.confirm_stopped(name, attempts=2) is False
    assert docker.destructive() == []


async def test_confirm_stopped_refuses_an_id_that_is_not_the_recorded_one() -> None:
    docker = InspectDocker((0, f"{'b' * 64}|/{OWN}|inst-1|true", ""))
    runner = ContainerRunner(docker, "inst-1")
    assert await runner.confirm_stopped(OWN, container_id=CID) is False
    assert docker.destructive() == []
    assert docker.calls[0][-1] == CID  # asked by immutable id, not by name


async def test_confirm_stopped_by_name_alone_never_acts_on_a_live_namesake() -> None:
    docker = InspectDocker((0, f"{CID}|/{OWN}|inst-1|true", ""))
    runner = ContainerRunner(docker, "inst-1")
    assert await runner.confirm_stopped(OWN) is False  # present, id unknown
    assert docker.destructive() == []
    by_id = await runner.confirm_stopped(None, container_id=CID, attempts=1)
    assert by_id is False  # running: killed by id, still not confirmed this round
    assert docker.destructive() == [
        ("kill", "--signal", "SIGKILL", CID),
        ("rm", "-f", CID),
    ]


async def test_confirm_stopped_never_launched_means_nothing_of_ours_runs() -> None:
    docker = InspectDocker((1, "", "Error: No such container: " + OWN))
    runner = ContainerRunner(docker, "inst-1")
    assert await runner.confirm_stopped(OWN) is True
    assert docker.destructive() == []


async def test_confirm_stopped_kills_its_own_running_container_by_full_id() -> None:
    docker = InspectDocker((0, f"{CID}|/{OWN}|inst-1|true", ""))
    runner = ContainerRunner(docker, "inst-1")
    assert await runner.confirm_stopped(OWN, container_id=CID, attempts=1) is False
    assert docker.destructive() == [
        ("kill", "--signal", "SIGKILL", CID),
        ("rm", "-f", CID),
    ]
    stopped = InspectDocker((0, f"{CID}|/{OWN}|inst-1|false", ""))
    runner = ContainerRunner(stopped, "inst-1")
    assert await runner.confirm_stopped(OWN, container_id=CID) is True
    assert stopped.destructive() == []


def _docker_has_image(image: str) -> bool:
    import shutil
    import subprocess

    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", image], capture_output=True, check=False
    )
    return probe.returncode == 0


async def test_confirm_stopped_with_real_disposable_containers() -> None:
    """Only a disposable container this test labelled as its own is ever removed."""
    import subprocess
    import uuid

    image = os.environ.get("ARGUS_DEPPREP_TEST_IMAGE", "")
    if not image or not _docker_has_image(image):
        pytest.skip(reason="no local disposable image (ARGUS_DEPPREP_TEST_IMAGE)")
    taken = subprocess.run(
        ["docker", "ps", "-a", "-q", "--filter", "name=^leftover$"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if taken:
        pytest.skip(reason="a container literally named leftover already exists")
    inst = f"t{uuid.uuid4().hex[:8]}"
    own, foreign, synthetic = f"argus-{inst}-run-1", f"argus-{inst}-look-1", "leftover"
    made: list[str] = []

    def start(name: str, label: str) -> str:
        out = subprocess.run(
            ["docker", "run", "-d", "--name", name, "--label",
             f"argus.worker.instance={label}", "--network", "none",
             "--entrypoint", "sleep", image, "300"],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        made.append(out.stdout.strip())
        return out.stdout.strip()

    def running(cid: str) -> bool:
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", cid],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        return out.stdout.strip() == "true"

    try:
        own_id = start(own, inst)
        foreign_id = start(foreign, "someone-else")
        synthetic_id = start(synthetic, "someone-else")
        runner = ContainerRunner(SubprocessDocker(), inst)
        assert await runner.confirm_stopped(foreign, attempts=1) is False
        assert await runner.confirm_stopped(synthetic, attempts=1) is False
        assert running(foreign_id) and running(synthetic_id)  # untouched
        assert await runner.confirm_stopped(f"argus-{inst}-never-1") is True
        assert await runner.confirm_stopped(own, container_id=own_id) is True
        assert not running(own_id)  # its own container was killed by id
        assert running(foreign_id) and running(synthetic_id)
    finally:
        for cid in made:
            subprocess.run(
                ["docker", "rm", "-f", cid], capture_output=True, check=False
            )


@pytest.mark.parametrize("streaming", [False, True])
async def test_subprocess_docker_output_that_is_not_utf8_is_still_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nprintf 'a\\377b'\nprintf 'c\\377d' >&2\nexit 3\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    got = await SubprocessDocker().run(
        "start", on_stdout=(lambda _line: None) if streaming else None
    )
    assert got == (3, "a\ufffdb", "c\ufffdd")


@pytest.mark.parametrize("streaming", [False, True])
async def test_subprocess_docker_cancel_kills_and_reaps_its_own_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """A cancelled `docker run` must not outlive the await that started it, or the
    daemon could still create the container after the caller cleaned up."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fifo = tmp_path / "up"
    os.mkfifo(fifo)
    pidfile = tmp_path / "pid"
    fake = bin_dir / "docker"
    fake.write_text(
        f"#!/bin/sh\necho $$ > '{pidfile}'\necho up > '{fifo}'\nexec tail -f /dev/null\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    on_stdout = (lambda _line: None) if streaming else None
    call = asyncio.ensure_future(SubprocessDocker().run("run", on_stdout=on_stdout))
    await asyncio.to_thread(fifo.read_text)  # returns once the fake CLI is running
    pid = int(pidfile.read_text())
    os.kill(pid, 0)  # alive
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # killed and reaped before the cancellation completed


async def test_resolve_launch_token_requires_successful_ps_listing() -> None:
    docker = StubDocker()
    cid = "a" * 64
    tok = "b" * 32
    docker.by_id[cid] = ("n", "inst-1")
    docker.launch_by_id[cid] = tok
    runner = ContainerRunner(docker, "inst-1")
    base = docker.run

    async def run(*args: str) -> tuple[int, str, str]:
        if args[0] == "ps" and any(LAUNCH_LABEL in a for a in args):
            return 1, f"{cid}\n", "partial"
        return await base(*args)

    docker.run = run  # type: ignore[method-assign] -- inject failing ps listing
    assert (await runner.resolve_launch_token(tok)).kind == "unsettled"


async def test_resolve_launch_token_confirmed_empty() -> None:
    docker = StubDocker()
    runner = ContainerRunner(docker, "inst-1")
    tok = "b" * 32
    assert (await runner.resolve_launch_token(tok)).kind == "absent"


async def test_resolve_launch_token_ambiguous_ids_is_unsettled() -> None:
    docker = StubDocker()
    cid_a, cid_b = "a" * 64, "b" * 64
    tok = "c" * 32
    docker.by_id[cid_a] = ("n1", "inst-1")
    docker.by_id[cid_b] = ("n2", "inst-1")
    docker.launch_by_id[cid_a] = tok
    docker.launch_by_id[cid_b] = tok
    docker.orphans.extend([cid_a, cid_b])
    runner = ContainerRunner(docker, "inst-1")
    assert (await runner.resolve_launch_token(tok)).kind == "unsettled"


def _drop_mount(made: dict[str, Any]) -> None:
    made["mounts"].pop()


def _extra_volume(made: dict[str, Any]) -> None:
    made["mounts"].append(
        {"Type": "volume", "Source": "/v", "Destination": "/v", "RW": True}
    )


@pytest.mark.parametrize(
    ("change", "valid"),
    [
        (lambda made: None, True),
        (lambda made: made["mounts"].reverse(), True),  # docker gives no order
        (lambda made: made["mounts"][0].update(Source="/elsewhere"), False),
        (lambda made: made["mounts"][0].update(Destination="/elsewhere"), False),
        (lambda made: made["mounts"][0].update(Type="volume"), False),
        (lambda made: made["mounts"][0].update(RW=False), False),
        (lambda made: made["mounts"][1].update(RW=True), False),
        (_drop_mount, False),
        (_extra_volume, False),
        (lambda made: made.update(mounts=None), False),
        (lambda made: made.update(id="f" * 64), False),
        (lambda made: made.update(labels=None), False),
        (lambda made: made["labels"].update({INSTANCE_LABEL: "inst-2"}), False),
        (lambda made: made["labels"].update({LAUNCH_LABEL: "b" * 32}), False),
        (lambda made: made.clear(), False),
    ],
)  # fmt: skip
async def test_a_created_container_must_be_exactly_the_validated_one(
    tmp_path: Path, change: Callable[[dict[str, Any]], object], valid: bool
) -> None:
    docker = StubDocker()
    runner = ContainerRunner(docker, "inst-1")
    mounts = (Mount(str(tmp_path), "/w"), Mount(str(tmp_path), "/ro", read_only=True))
    token = "a" * 32
    cid = await runner.create(spec(mounts=mounts, launch_token=token))
    docker.tamper = lambda _cid, made: change(made)
    assert await runner.created_as_validated(cid, token, mounts) is valid


@pytest.mark.parametrize("retarget", [False, True])
async def test_real_create_validates_mounts_before_any_image_code_runs(
    tmp_path: Path, retarget: bool
) -> None:
    """Disposable container, real daemon: `create` leaves the image's command unrun;
    what the daemon bound is read by exact id; a source that resolves elsewhere is
    removed without ever starting (the marker its command would write never exists),
    and a valid one starts and runs its command."""
    import subprocess
    import uuid

    image = os.environ.get("ARGUS_DEPPREP_TEST_IMAGE", "")
    if not image or not _docker_has_image(image):
        pytest.skip(reason="no local disposable image (ARGUS_DEPPREP_TEST_IMAGE)")
    inst = f"t{uuid.uuid4().hex[:8]}"
    want, other = tmp_path / "want", tmp_path / "other"
    want.mkdir(mode=0o777)
    other.mkdir(mode=0o777)
    want.chmod(0o777)
    other.chmod(0o777)
    link = tmp_path / "src"
    link.symlink_to(other if retarget else want, target_is_directory=True)
    runner = ContainerRunner(SubprocessDocker(), inst)
    s = ContainerSpec(
        name=f"argus-{inst}-1",
        image=image,
        instance_id=inst,
        task_id="t1",
        mounts=(Mount(str(link), "/w"),),
        command=("sh", "-c", "touch /w/executed"),
        tmpfs=(),
    )
    cid = await runner.create(s)
    try:
        assert not (want / "executed").exists() and not (other / "executed").exists()
        # recorded as given, resolved only at start
        assert await runner.created_mounts(cid, None) == [Mount(str(link), "/w")]
        valid = (Mount(os.path.realpath(want), "/w"),)
        assert await runner.created_as_validated(cid, None, valid) is not retarget
        if retarget:
            assert await runner.remove_created(cid) is True
            assert not (other / "executed").exists()  # never started
            assert await runner._identify(cid, None, call_timeout_s=10) == (
                "absent",
                "",
            )
            return
        await runner.begin(cid)
        info = await runner.wait(s.name)
        assert info.code == 0 and (want / "executed").exists()
    finally:
        subprocess.run(["docker", "rm", "-f", cid], capture_output=True, check=False)
