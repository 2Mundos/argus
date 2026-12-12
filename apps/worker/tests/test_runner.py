"""Container run arguments, teardown and the orphan sweep, against a stub Docker."""

import asyncio
import os
from itertools import pairwise
from pathlib import Path

import pytest
from argus_worker.runner import (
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


async def test_stop_sends_sigterm_and_removes_without_sigkill_when_it_exits() -> None:
    docker = StubDocker(honors_sigterm=True)
    await ContainerRunner(docker, "inst-1").stop("c1", 5)
    assert docker.calls == [
        ("kill", "--signal", "SIGTERM", "c1"),
        ("wait", "c1"),
        ("rm", "-f", "c1"),
    ]


async def test_stop_escalates_to_sigkill_when_sigterm_is_ignored() -> None:
    docker = StubDocker(honors_sigterm=False)
    await ContainerRunner(docker, "inst-1").stop("c1", 0)
    kills = [c[2] for c in docker.calls if c[0] == "kill"]
    assert kills == ["SIGTERM", "SIGKILL"]
    assert docker.verbs()[-1] == "rm"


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
