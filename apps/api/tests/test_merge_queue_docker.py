"""Real Docker: the merge queue's verifier fetches from a forge that asks for the
checkout token, merges, and runs checks with no network (merge queue spec 3.3, 3.4).
Opt-in (needs a Docker daemon): ARGUS_DOCKER_TESTS=1 / make test-docker.
"""

import base64
import os
import subprocess
import threading
from collections.abc import Generator
from dataclasses import replace
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from argus_api import main as _main  # noqa: F401  (loads the packages in order)
from argus_api import merge_queue_verifier as mv
from argus_api.merge_queue import Job, Outcome, Verdict
from argus_api.merge_queue_logs import CheckLogs
from argus_api.merge_queue_verifier import OWNER_LABEL, DockerVerifier
from argus_api.runtime.docker import CliDocker
from argus_api.runtime.service import ReadyImage
from argus_api.secrets import MemorySecretStore
from argus_api.tasks.delivery import PrRef
from argus_core.runtime import ComponentRef, EcosystemRef, RuntimeSpec, resolve
from argus_core.settings import MergeQueueSetting

pytestmark = pytest.mark.skipif(
    os.environ.get("ARGUS_DOCKER_TESTS") != "1", reason="set ARGUS_DOCKER_TESTS=1"
)

OWNER = "mergequeueit"
IMAGE = "argus-merge-queue-it:test"
TOKEN = "it-checkout-token"
AUTH = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()


def sh(*args: str, cwd: Path | None = None) -> str:
    done = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
    assert done.returncode == 0, f"{args}: {done.stderr}"
    return done.stdout.strip()


class Forge(SimpleHTTPRequestHandler):
    """A repository over git's plain HTTP protocol, for the token's holder only."""

    def do_GET(self) -> None:
        if self.headers.get("Authorization") != AUTH:
            self.send_error(401)
            return
        super().do_GET()

    def log_message(self, *_: object) -> None:
        pass


@pytest.fixture(scope="module")
def image() -> str:
    dockerfile = "FROM alpine:3.22\nRUN apk add --no-cache git\n"
    subprocess.run(
        ["docker", "build", "-q", "-t", IMAGE, "-"],
        input=dockerfile.encode(),
        check=True,
        capture_output=True,
    )
    return sh("docker", "image", "inspect", "--format", "{{.Id}}", IMAGE)


@pytest.fixture(scope="module")
def forge(tmp_path_factory: pytest.TempPathFactory) -> Generator[dict[str, str]]:
    """main moved on after the PRs branched: PR 1 merges, PR 2 conflicts."""
    root = tmp_path_factory.mktemp("forge")
    work = root / "work"
    git = partial(sh, "git", "-c", "user.name=t", "-c", "user.email=t@t", cwd=work)
    sh("git", "init", "-q", "-b", "main", str(work))
    (work / "a.txt").write_text("one\n")
    git("add", ".")
    git("commit", "-qm", "base")
    for number, name in ((1, "b.txt"), (2, "a.txt")):
        git("checkout", "-q", "-b", f"pr{number}", "main")
        (work / name).write_text(f"from pr {number}\n")
        git("add", ".")
        git("commit", "-qm", f"pr {number}")
        git("update-ref", f"refs/pull/{number}/head", "HEAD")
    git("checkout", "-q", "main")
    (work / "a.txt").write_text("two\n")
    git("commit", "-qam", "main moved")
    sh("git", "clone", "-q", "--mirror", str(work), str(root / "o" / "r.git"))
    sh("git", "update-server-info", cwd=root / "o" / "r.git")
    server = ThreadingHTTPServer(("0.0.0.0", 0), partial(Forge, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    gateway = sh(
        "docker", "network", "inspect", "bridge",
        "--format", "{{(index .IPAM.Config 0).Gateway}}",
    )  # fmt: skip
    yield {
        "host": f"http://{gateway}:{server.server_port}",
        "1": git("rev-parse", "pr1"),
        "2": git("rev-parse", "pr2"),
        "main": git("rev-parse", "main"),
        "logs": str(root / "logs"),
    }
    server.shutdown()


async def verify(
    image: str,
    forge: dict[str, str],
    *commands: str,
    pr: int = 1,
    timeout_s: int = 60,
    token: str = TOKEN,
    spec: RuntimeSpec | None = None,
) -> Outcome:
    docker = CliDocker(OWNER)
    store = MemorySecretStore(
        {"merge-queue-checkout-demo": {"host": "forge.test", "token": token}}
    )
    verifier = DockerVerifier(
        docker,
        store,
        OWNER,
        CheckLogs(Path(forge["logs"])),
        remote=lambda _: (f"{forge['host']}/o/r.git", forge["host"]),
    )
    setting = MergeQueueSetting.model_validate(
        {
            "mode": "shadow",
            "base": "main",
            "forge_checks": ["x"],
            "checks": [
                {"name": f"c{n}", "command": c, "timeout_s": timeout_s}
                for n, c in enumerate(commands)
            ],
            "resources": {"cpus": 1, "memory_mb": 256, "disk_mb": 512},
        }
    )
    ready = ReadyImage(
        image,
        (await docker.daemon()).id,
        "1000:1000",
        resolve("demo", spec or RuntimeSpec()),
    )
    assert await verifier.has_image(ready)
    assert not await verifier.has_image(replace(ready, image_id="sha256:" + "0" * 64))
    ref = PrRef("forge.test", "o", "r", pr)
    out = await verifier.verify(Job(1, "demo", ref, forge[str(pr)], setting, ready))
    left = ["--filter", f"label={OWNER_LABEL}={OWNER}"]
    assert sh("docker", "ps", "-aq", *left) == ""
    assert sh("docker", "volume", "ls", "-q", *left) == ""
    return out


async def test_checks_see_the_merged_tree_and_no_token_network_or_root(
    image: str, forge: dict[str, str]
) -> None:
    out = await verify(
        image,
        forge,
        'test "$(cat a.txt)" = two && test "$(cat b.txt)" = "from pr 1"',
        f"! grep -r '{TOKEN}\\|Authorization' /work && ! env | grep -i auth",
        'test "$(ls /sys/class/net)" = lo && test "$(id -u)" = 1000',
        "! touch /etc/x && ! ls /var/run/docker.sock",
        "seq 20000",
        "git rev-parse 'HEAD^{tree}'",
    )
    assert out.verdict is Verdict.PASSED, (out.reason, out.checks)
    assert out.base_sha == forge["main"]
    assert out.checks[-1].log_tail.strip() == out.tree_sha
    # The whole output, not the tail an entry keeps.
    seq = CheckLogs(Path(forge["logs"])).path(1, "c4").read_text().split()
    assert seq == [str(n) for n in range(1, 20001)]


async def test_the_dependencies_step_cannot_change_the_tree_under_test(
    image: str, forge: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    script = "! touch /work/repo/x && mkdir ro && touch ro/f /work/deps/f && chmod 0 ro"
    monkeypatch.setitem(mv.SEED, "uv", script)
    spec = RuntimeSpec(
        components=[ComponentRef(id="python")],
        ecosystems=[EcosystemRef(id="uv", lockfile="uv.lock")],
    )
    out = await verify(
        image,
        forge,
        'test -z "$(git status --porcelain)" && touch x',
        "test -f /work/deps/f && test ! -e /work/seed",
        spec=spec,
    )
    assert out.verdict is Verdict.PASSED, (out.reason, out.checks)


async def test_verdicts_of_a_real_daemon(image: str, forge: dict[str, str]) -> None:
    failed = await verify(image, forge, "echo why; exit 3", "true")
    assert failed.verdict is Verdict.FAILED
    assert [(c.exit_code, c.log_tail) for c in failed.checks] == [(3, "why\n")]
    slow = await verify(image, forge, "echo hung; sleep 600", timeout_s=3)
    assert slow.verdict is Verdict.TIMED_OUT
    assert slow.checks[0].log_tail.startswith("hung\n")
    clash = await verify(image, forge, "true", pr=2)
    assert (clash.verdict, clash.base_sha) == (Verdict.CONFLICT, forge["main"])
    assert clash.reason == "conflicts with main in a.txt"
    denied = await verify(image, forge, "true", token="wrong")
    assert denied.verdict is Verdict.INFRA_ERROR
    # /tmp is memory: more than memory_mb of it runs the container out of memory.
    hungry = await verify(image, forge, "dd if=/dev/zero of=/tmp/x bs=1M count=400")
    assert hungry.verdict is Verdict.INFRA_ERROR
    assert "memory" in (hungry.reason or "")
