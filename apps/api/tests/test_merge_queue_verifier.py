"""What the verifier asks Docker for and how it reads the answers
(docs/specs/merge-queue.spec.md 3.3 to 3.5). `test_merge_queue_docker.py` runs it."""

import asyncio
import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from argus_api import main as _main  # noqa: F401  (loads the packages in order)
from argus_api import merge_queue_verifier as mv
from argus_api.merge_queue import Job, Verdict
from argus_api.merge_queue_logs import KEEP_ENTRIES, CheckLogs
from argus_api.runtime.docker import (
    CliDocker,
    Daemon,
    DockerError,
    DockerTimeout,
    _output,
)
from argus_api.runtime.service import ReadyImage
from argus_api.secrets import MemorySecretStore
from argus_api.tasks.delivery import PrRef
from argus_core.runtime import ComponentRef, EcosystemRef, RuntimeSpec, resolve
from argus_core.settings import MergeQueueSetting

BASE, TREE, HEAD = "b" * 40, "c" * 40, "a" * 40
TOKEN = "SENTINEL-checkout-token"
BOX = "d" * 64
SECRET = {
    "merge-queue-checkout-demo": {
        "host": "github.com",
        "username": None,
        "token": TOKEN,
    }
}
Answer = tuple[int, str] | Exception


class FakeDocker(CliDocker):
    """Answers by a word of the command; records every command and its stdin."""

    def __init__(self, **answers: Answer | Callable[[], Any]) -> None:
        super().__init__("test")
        self.calls: list[tuple[tuple[str, ...], bytes | None]] = []
        self.answers: dict[str, Any] = {
            "checkout": (0, f"argus-base={BASE}\nargus-tree={TREE}\n"),
            "inspect": (0, "true false\n"),
            "/sys/fs/cgroup/memory.events": (0, "oom 0\noom_kill 0\n"),
            "-d": (0, f"WARNING: no swap limit\n{BOX}\n"),
            **answers,
        }

    async def daemon(self) -> Daemon:
        return Daemon("host", "linux/amd64")

    async def run(self, *args: str, stdin: bytes | None = None, **_: Any):
        self.calls.append((args, stdin))
        for word, answer in self.answers.items():
            if word in args:
                if callable(answer):
                    answer = await answer()
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return 0, ""

    def boxes(self) -> list[str]:
        """The network of each step container, in order."""
        return [a[a.index("--network") + 1] for a, _ in self.calls if "-d" in a]


def job(spec: RuntimeSpec | None = None, host: str = "host") -> Job:
    checks = [
        {"name": n, "command": f"run-{n}", "timeout_s": 60} for n in ("one", "two")
    ]
    setting = MergeQueueSetting.model_validate(
        {
            "mode": "shadow",
            "base": "main",
            "forge_checks": ["x"],
            "checks": checks,
            "resources": {"cpus": 2, "memory_mb": 1024, "disk_mb": 256},
        }
    )
    image = ReadyImage(
        "sha256:1", host, "1000:1000", resolve("demo", spec or RuntimeSpec())
    )
    return Job(7, "demo", PrRef("github.com", "o", "r", 12), HEAD, setting, image)


LOGS = CheckLogs(Path("logs"))


@pytest.fixture(autouse=True)
def _in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


async def verify(docker: FakeDocker, the_job: Job | None = None):
    store = MemorySecretStore(SECRET)
    verifier = mv.DockerVerifier(docker, store, "test", LOGS)
    return await verifier.verify(the_job or job())


async def test_each_check_keeps_its_full_log_until_the_entry_is_old() -> None:
    full = "first line\n" + "x" * 50_000
    await LOGS.write(7, "earlier-attempt", "old")
    failed = await verify(FakeDocker(**{"run-one": (1, full)}))
    assert failed.verdict is Verdict.FAILED
    assert [p.name for p in LOGS.root.rglob("*.log")] == ["one.log"]
    assert LOGS.path(7, "one").read_text() == full
    await verify(FakeDocker(**{"run-one": DockerTimeout("t", "partial")}))
    assert LOGS.path(7, "one").read_text() == "partial\ntimed out after 60 s"
    await LOGS.start(6 + KEEP_ENTRIES)
    assert LOGS.path(7, "one").exists()
    await LOGS.start(7 + KEEP_ENTRIES)
    assert not LOGS.path(7, "one").exists()


async def test_a_log_that_cannot_be_written_keeps_the_verdict() -> None:
    LOGS.root.write_text("not a directory")
    assert (await verify(FakeDocker())).verdict is Verdict.PASSED


async def test_the_token_reaches_only_the_checkouts_stdin() -> None:
    docker = FakeDocker()
    out = await verify(docker)
    assert (out.verdict, out.base_sha, out.tree_sha) == (Verdict.PASSED, BASE, TREE)
    assert [(c.name, c.exit_code) for c in out.checks] == [("one", 0), ("two", 0)]
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode())
    with_stdin = [(a, i) for a, i in docker.calls if i and basic in i]
    assert len(with_stdin) == 1
    assert "checkout" in with_stdin[0][0]
    everything = " ".join(w for a, _ in docker.calls for w in a)
    assert TOKEN not in everything
    assert basic.decode() not in everything


async def test_containers_are_confined_and_the_checks_have_no_network() -> None:
    docker = FakeDocker()
    spec = RuntimeSpec(
        components=[ComponentRef(id="python")],
        ecosystems=[EcosystemRef(id="uv", lockfile="uv.lock", tools=["ruff@0.15.11"])],
    )
    await verify(docker, job(spec))
    assert docker.boxes() == ["bridge", "bridge", "none"]
    assert any(  # declared tools are fetched while the network is still there
        a[-1].endswith("uv sync --frozen --all-packages && uvx ruff@0.15.11 --version")
        for a, _ in docker.calls
    )
    repo = "argus-mq-test-7-repo:/work/repo:nocopy"
    assert [
        next(w for w in a if w.startswith(repo)).removeprefix(repo)
        for a, _ in docker.calls
        if "-d" in a
    ] == [",rw", ",ro", ",rw"]
    for args, _ in docker.calls:
        if args[0] == "run":
            assert {"--cap-drop=ALL", "no-new-privileges", "--read-only"} <= {*args}
            assert "--privileged" not in args
            assert "docker.sock" not in " ".join(args)


@pytest.mark.parametrize(
    ("answers", "verdict", "codes"),
    [
        ({"run-one": (3, "boom")}, Verdict.FAILED, [3]),
        ({"run-two": DockerTimeout("t", "tail")}, Verdict.TIMED_OUT, [0, None]),
        ({"checkout": (mv.CONFLICT, f"argus-base={BASE}\n")}, Verdict.CONFLICT, []),
        ({"checkout": (mv.HEAD_MOVED, "")}, Verdict.CANCELLED, []),
        ({"checkout": (0, "no markers")}, Verdict.INFRA_ERROR, []),
        ({"-d": (125, "no such image")}, Verdict.INFRA_ERROR, []),
        ({"run-one": DockerError("gone")}, Verdict.INFRA_ERROR, []),
        # A check that did not pass, in a container that cannot be trusted.
        (
            {"run-one": (137, ""), "inspect": (0, "false false")},
            Verdict.INFRA_ERROR,
            [],
        ),
        (
            {"run-one": (137, ""), "inspect": (0, "true true")},
            Verdict.INFRA_ERROR,
            [],
        ),
        (
            {"run-one": (137, ""), "/sys/fs/cgroup/memory.events": (137, "")},
            Verdict.INFRA_ERROR,
            [],
        ),
        (
            {
                "run-one": (137, ""),
                "/sys/fs/cgroup/memory.events": (0, "oom 1\noom_kill 1\n"),
            },
            Verdict.INFRA_ERROR,
            [],
        ),
    ],
)
async def test_verdicts(
    answers: dict[str, Answer], verdict: Verdict, codes: list[int | None]
) -> None:
    out = await verify(FakeDocker(**answers))
    assert out.verdict is verdict, out.reason
    assert [c.exit_code for c in out.checks] == codes


async def test_a_conflict_names_its_files_whatever_they_are_called() -> None:
    fake = f"argus-base={'e' * 40}"
    out = f"argus-base={BASE}\nargus-conflicts=22\n" + "".join(
        f"argus-conflict={name}\n" for name in ("a.py", fake)
    )
    clash = await verify(FakeDocker(checkout=(mv.CONFLICT, out)))
    assert clash.base_sha == BASE
    assert clash.reason == f"conflicts with main in a.py, {fake} and 20 more"


async def test_an_image_of_another_daemon_is_an_infra_error() -> None:
    assert (await verify(FakeDocker(), job(host="x"))).verdict is Verdict.INFRA_ERROR


@pytest.mark.parametrize(
    ("host", "inspect", "there"),
    [
        ("host", (0, "sha256:1\n"), True),
        ("host", (1, "Error: No such image: sha256:1"), False),
        ("x", (0, "sha256:1\n"), False),
    ],
)
async def test_a_removed_or_foreign_image_is_not_there(
    host: str, inspect: Answer, there: bool
) -> None:
    verifier = mv.DockerVerifier(
        FakeDocker(inspect=inspect), MemorySecretStore({}), "test", LOGS
    )
    assert await verifier.has_image(job(host=host).image) is there


@pytest.mark.parametrize(
    "check", [asyncio.Event().wait, (0, ""), (1, "disk full"), DockerTimeout("t", "")]
)
async def test_too_much_disk_ends_the_entry_however_short_the_check(
    monkeypatch: pytest.MonkeyPatch, check: Any
) -> None:
    if callable(check):
        monkeypatch.setattr(mv, "DISK_CHECK_S", 0)
    docker = FakeDocker(**{"run-one": check, "du": (0, f"257\t{mv.WORK}\n")})
    out = await verify(docker)
    assert out.verdict is Verdict.INFRA_ERROR
    assert "disk_mb" in (out.reason or "")


async def test_a_cancelled_verification_removes_what_it_created() -> None:
    reached = asyncio.Event()

    async def hang() -> None:
        reached.set()
        await asyncio.Event().wait()

    docker = FakeDocker(
        **{"run-one": hang, "ps": (0, f"{BOX}\n"), "ls": (0, "argus-mq-v\n")}
    )
    task = asyncio.create_task(verify(docker))
    await reached.wait()
    seen = len(docker.calls)
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()
    after = [a for a, _ in docker.calls[seen:]]
    assert ("rm", "-f", "-v", BOX) in after
    assert ("volume", "rm", "-f", "argus-mq-v") in after


async def test_docker_run_feeds_stdin_bounds_output_and_kills_on_timeout() -> None:
    sh = CliDocker("test", binary="sh")
    assert await sh.run("-c", "cat; echo tail", stdin=b"x" * 200_000, keep=6) == (
        0,
        "xtail\n",
    )
    with pytest.raises(DockerTimeout):
        await sh.run("-c", "exec sleep 600", timeout_s=0.01)
    # What it printed before the timeout is kept.
    out = bytearray()
    printing = await asyncio.create_subprocess_exec(
        "sh", "-c", "echo hung", stdout=asyncio.subprocess.PIPE
    )
    await _output(printing, None, None, out)
    assert out == b"hung\n"
