"""Verifies one merge queue entry in throwaway containers on Argus's Docker daemon
(docs/specs/merge-queue.spec.md 3.3 to 3.5).

Three containers from the project's runtime image share the entry's volumes, in turn:

1. checkout: network and the read-only checkout credential (over stdin, so it is in no
   argument, environment or file); fetches and merges, runs nothing of the PR's.
2. dependencies, for declared ecosystems: network, no credential.
3. checks: no network, no credential, every check in order.

Nothing is bind-mounted, because the daemon may not see Argus's file system. Everything
created carries this Argus's label and is removed by it, also after a restart."""

import asyncio
import json
import logging
import re
import shlex
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from argus_core.runtime import contract_services, declaration, tool_commands

from argus_api.merge_queue import LOG_TAIL_CAP, CheckResult, Job, Outcome, Verdict
from argus_api.merge_queue_credentials import basic_auth
from argus_api.merge_queue_logs import LOG_CAP, CheckLogs
from argus_api.runtime.docker import CliDocker, DockerError, DockerTimeout
from argus_api.runtime.service import ReadyImage
from argus_api.secrets import SecretStore
from argus_api.tasks.delivery import PrRef

log = logging.getLogger(__name__)

OWNER_LABEL = "dev.argus.merge-queue.owner"
WORK = "/work"
REPO = f"{WORK}/repo"
CHECKOUT_TIMEOUT_S = 900
DEPENDENCIES_TIMEOUT_S = 1800
SERVICES_TIMEOUT_S = 120
DISK_CHECK_S = 15.0
CONFLICT, HEAD_MOVED = 10, 11  # exit codes of CHECKOUT

ENV = {
    "HOME": f"{WORK}/home",
    "TMPDIR": f"{WORK}/tmp",  # on the volume: /tmp is memory  # noqa: S108
    "CI": "true",
    "ARGUS_TEST_SERVICES_ROOT": f"{WORK}/services",
    "ARGUS_TEST_SERVICES_SPEC_FILE": f"{WORK}/test-services.json",
    "UV_CACHE_DIR": f"{WORK}/deps/uv",
    "UV_PYTHON_DOWNLOADS": "never",
    "npm_config_store_dir": f"{WORK}/deps/pnpm",
}
OFFLINE = {"UV_OFFLINE": "1", "UV_FROZEN": "true", "npm_config_offline": "true"}

# $1 URL, $2 host URL, $3 base branch, $4 PR number, $5 head SHA; stdin: Basic
# credentials or an empty line. The credential is only in git's environment, for that
# host, and is gone before the merge.
CHECKOUT = r"""
set -u
IFS= read -r auth || auth=
mkdir -p /work/home /work/tmp /work/deps /work/services || exit 1
err=/work/tmp/checkout.err
fail() { tail -c 1500 "$err"; exit 1; }
export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_LFS_SKIP_SMUDGE=1
git init -q /work/repo 2>"$err" && cd /work/repo || fail
git remote add origin "$1" 2>"$err" || fail
(
  if [ -n "$auth" ]; then
    export GIT_CONFIG_COUNT=2
    export GIT_CONFIG_KEY_0="http.$2/.extraHeader"
    export GIT_CONFIG_VALUE_0="Authorization: Basic $auth"
    export GIT_CONFIG_KEY_1=http.followRedirects GIT_CONFIG_VALUE_1=false
  fi
  exec git fetch -q --no-tags origin "+refs/heads/$3:refs/remotes/origin/$3" \
    "+refs/pull/$4/head:refs/argus/head"
) 2>"$err" || fail
auth=
[ "$(git rev-parse refs/argus/head)" = "$5" ] || exit 11
git checkout -q --detach "refs/remotes/origin/$3" 2>"$err" || fail
echo "argus-base=$(git rev-parse HEAD)"
if ! git -c user.name=argus -c user.email=argus@localhost \
  merge -q --no-edit --no-ff "$5" >"$err" 2>&1; then
  [ -n "$(git ls-files -u)" ] || fail
  # Bounded, so that the base printed above stays in the output that is kept.
  git diff --name-only --diff-filter=U >"$err"
  echo "argus-conflicts=$(wc -l <"$err")"
  head -n 20 "$err" | cut -c1-200 | sed 's/^/argus-conflict=/'
  exit 10
fi
echo "argus-tree=$(git rev-parse 'HEAD^{tree}')"
rm -f "$err"
"""

# Per ecosystem: fill the store the offline install reads (dependency cache spec 3.6).
# It works on a copy; the tree under test is mounted read-only meanwhile.
SEED = {
    "uv": "uv sync --frozen --all-packages",
    "pnpm": "pnpm fetch",
}
# A build may leave directories it made read-only.
_CLEAR = f"chmod -R u+rwX {WORK}/seed 2>/dev/null; rm -rf {WORK}/seed"
_COPY = f"{{ {_CLEAR}; }} && cp -a {REPO} {WORK}/seed && cd {WORK}/seed"


class InfraError(Exception):
    """No trustworthy result (3.5)."""


class HeadMovedError(Exception):
    """The pull request got a new head: ordinary work, not a failure."""


def remote_url(ref: PrRef) -> tuple[str, str]:
    """(repository URL, host URL) the checkout reads."""
    host = f"https://{ref.host}"
    return f"{host}/{ref.owner}/{ref.repo}.git", host


def _marker(output: str, name: str) -> str | None:
    found = re.search(rf"^argus-{name}=([0-9a-f]{{40,64}})$", output, re.M)
    return found[1] if found else None


def _conflict_reason(output: str, base: str) -> str:
    """The files that conflict. Their names are the pull request's: untrusted text."""
    files = re.findall(r"^argus-conflict=(.+)$", output, re.M)
    total = re.search(r"^argus-conflicts= *([0-9]+)$", output, re.M)
    more = int(total[1]) - len(files) if total else 0
    listed = ", ".join(files) + (f" and {more} more" if more > 0 else "")
    return f"conflicts with {base} in {listed}" if files else f"conflicts with {base}"


class DockerVerifier:
    def __init__(
        self,
        docker: CliDocker,
        secrets: SecretStore,
        owner: str,
        logs: CheckLogs,
        *,
        remote=remote_url,
    ) -> None:
        self.docker = docker
        self.secrets = secrets
        self.label = f"{OWNER_LABEL}={owner}"
        self.prefix = f"argus-mq-{owner[:12]}"
        self.logs = logs
        self.remote = remote

    async def verify(self, job: Job) -> Outcome:
        base = tree = None
        try:
            await self.logs.start(job.entry_id)
            await self.sweep()
            daemon = await self.docker.daemon()
            if daemon.id != job.image.host_id:
                raise InfraError("the runtime image was built on another Docker daemon")
            volume = f"{self.prefix}-{job.entry_id}"
            for name in (volume, f"{volume}-repo"):
                await self._ok("volume", "create", "--label", self.label, name)
            await self._own(job, volume)
            async with self._container(job, volume, network=True) as box:
                conflict, base, tree = await self._checkout(job, box)
            if conflict:
                return Outcome(Verdict.CONFLICT, base_sha=base, reason=conflict)
            if job.image.recipe.ecosystems:
                async with self._container(job, volume, network=True, repo="ro") as box:
                    await self._dependencies(job, box)
            async with self._container(job, volume, network=False) as box:
                await self._services(job, box)
                verdict, checks = await self._checks(job, box)
            return Outcome(verdict, base, tree, tuple(checks))
        except HeadMovedError:
            return Outcome(Verdict.CANCELLED, reason="the pull request has a new head")
        except (InfraError, DockerError) as exc:
            return Outcome(Verdict.INFRA_ERROR, base, tree, reason=str(exc)[:1000])
        finally:
            try:
                await self.sweep()
            except (InfraError, DockerError):
                log.warning("merge-queue: entry %s left containers", job.entry_id)

    async def has_image(self, image: ReadyImage) -> bool:
        return (
            await self.docker.daemon()
        ).id == image.host_id and await self.docker.image_id(
            image.image_id
        ) == image.image_id

    async def sweep(self) -> None:
        """Remove every container and volume of this Argus's verifier. Only one
        verification runs at a time, so nothing of it is in use."""
        mine = ("--filter", f"label={self.label}")
        if ids := (await self._ok("ps", "-aq", *mine)).split():
            await self._ok("rm", "-f", "-v", *ids)
        if names := (await self._ok("volume", "ls", "-q", *mine)).split():
            await self._ok("volume", "rm", "-f", *names)

    async def _ok(self, *args: str) -> str:
        code, out = await self.docker.run(*args, timeout_s=120)
        if code != 0:
            raise InfraError(f"docker {args[0]} failed: {out.strip()[-300:]}")
        return out

    async def _own(self, job: Job, volume: str) -> None:
        """New volumes belong to root; hand their top directories to the task uid. Every
        mount is `nocopy`: otherwise Docker resets an empty volume's owner from the
        image each time a container is created."""
        await self._ok(
            "run", "--rm", "--label", self.label, "--network", "none",
            "--user", "0:0", "--cap-drop=ALL", "--cap-add=CHOWN",
            "--security-opt", "no-new-privileges", "--read-only",
            *self._mounts(volume, "rw"), "--entrypoint", "chown",
            job.image.image_id, job.image.run_as, WORK, REPO,
        )  # fmt: skip

    def _mounts(self, volume: str, repo: str) -> tuple[str, ...]:
        """The merged tree has its own volume, so that the dependencies step, which can
        run a PR's build code with network, cannot change what is tested."""
        return (
            "-v", f"{volume}:{WORK}:nocopy",
            "-v", f"{volume}-repo:{REPO}:nocopy,{repo}",
        )  # fmt: skip

    @asynccontextmanager
    async def _container(
        self, job: Job, volume: str, *, network: bool, repo: str = "rw"
    ) -> AsyncGenerator[str]:
        """An idle container the steps are `docker exec`ed in."""
        limits = job.setting.resources
        assert limits is not None  # a queue that is on has them
        memory = f"{limits.memory_mb}m"
        env = {**ENV, **({} if network else OFFLINE)}
        out = await self._ok(
            "run", "-d", "--init", "--label", self.label,
            "--network", "bridge" if network else "none",
            "--user", job.image.run_as, "--cap-drop=ALL",
            "--security-opt", "no-new-privileges", "--read-only",
            "--tmpfs", "/tmp:rw,exec,nosuid,size=512m",  # noqa: S108 - in the container
            "--pids-limit", "4096", "--cpus", str(limits.cpus),
            "--memory", memory, "--memory-swap", memory,
            *self._mounts(volume, repo), "-w", WORK,
            *(a for k, v in env.items() for a in ("-e", f"{k}={v}")),
            "--entrypoint", "sleep", job.image.image_id, "infinity",
        )  # fmt: skip
        # A daemon warning may be printed around the id.
        created = re.search(r"^[0-9a-f]{64}$", out, re.M)
        if created is None:
            raise InfraError(f"docker run returned no container: {out.strip()[-300:]}")
        box = created[0]
        yield box
        # On an error or a cancellation the sweep in `verify` removes it.
        await self._ok("rm", "-f", "-v", box)

    async def _exec(
        self,
        job: Job,
        box: str,
        *argv: str,
        timeout_s: float,
        stdin: bytes | None = None,
        cwd: str = WORK,
        keep: int = 4 * LOG_TAIL_CAP,
    ) -> tuple[int, str]:
        """Run one step, and stop it when the volume passes `disk_mb`. Writes may pass
        the limit until the next measurement; the last one is after the step."""
        assert job.setting.resources is not None
        limit = job.setting.resources.disk_mb
        step = asyncio.create_task(
            self.docker.run(
                "exec",
                *(["-i"] if stdin is not None else []),
                "-w",
                cwd,
                box,
                *argv,
                timeout_s=timeout_s,
                stdin=stdin,
                keep=keep,
            )
        )
        try:
            ended = False
            while not ended:
                ended = bool((await asyncio.wait({step}, timeout=DISK_CHECK_S))[0])
                if await self._used_mb(box) > limit:
                    raise InfraError(f"used more than disk_mb ({limit} MB)")
            return step.result()
        finally:
            if not step.done():
                step.cancel()
                await asyncio.wait({step})
            if not step.cancelled():
                step.exception()  # read it: the disk limit may be raised instead

    async def _used_mb(self, box: str) -> int:
        try:
            _, out = await self.docker.run("exec", box, "du", "-sm", WORK, keep=4096)
        except DockerError:
            return 0  # the step itself reports a daemon that is gone
        found = re.search(rf"^(\d+)\s+{WORK}$", out, re.M)
        return int(found[1]) if found else 0

    async def _checkout(
        self, job: Job, box: str
    ) -> tuple[str | None, str | None, str | None]:
        """(why it conflicts, base SHA, tree SHA)."""
        url, host = self.remote(job.ref)
        auth = basic_auth(self.secrets, job.project, job.ref.host) or ""
        assert job.setting.base is not None
        code, out = await self._exec(
            job, box, "sh", "-c", CHECKOUT, "checkout",
            url, host, job.setting.base, str(job.ref.number), job.head_sha,
            timeout_s=CHECKOUT_TIMEOUT_S, stdin=f"{auth}\n".encode(),
        )  # fmt: skip
        base, tree = _marker(out, "base"), _marker(out, "tree")
        if code == CONFLICT and base:
            return _conflict_reason(out, job.setting.base), base, None
        if code == HEAD_MOVED:
            raise HeadMovedError
        if code != 0 or not (base and tree):
            raise InfraError(f"checkout failed: {out.strip()[-800:]}")
        return None, base, tree

    async def _dependencies(self, job: Job, box: str) -> None:
        for eco in job.image.recipe.ecosystems:
            folder = shlex.quote(eco.lockfile.rpartition("/")[0] or ".")
            seed = " && ".join((SEED[eco.id], *tool_commands(eco.tools)))
            script = f"{_COPY} && cd {folder} && {seed}"
            code, out = await self._exec(
                job, box, "sh", "-c", script, timeout_s=DEPENDENCIES_TIMEOUT_S
            )
            if code != 0 and eco.required:
                raise InfraError(f"{eco.id} dependencies failed: {out.strip()[-800:]}")
        await self._exec(job, box, "sh", "-c", _CLEAR, timeout_s=300)

    async def _services(self, job: Job, box: str) -> None:
        """Start the declared test services once, for every check."""
        services = contract_services(job.image.recipe)
        spec = declaration(f"mq-{job.entry_id}", services)
        script = 'cat > "$ARGUS_TEST_SERVICES_SPEC_FILE" && : > /work/services.env' + (
            " && argus-test-services up > /work/services.env" if services else ""
        )
        code, out = await self._exec(
            job, box, "sh", "-c", script,
            timeout_s=SERVICES_TIMEOUT_S, stdin=json.dumps(spec).encode(),
        )  # fmt: skip
        if code != 0:
            raise InfraError(f"test services failed: {out.strip()[-800:]}")

    async def _checks(self, job: Job, box: str) -> tuple[Verdict, list[CheckResult]]:
        done: list[CheckResult] = []
        for check in job.setting.checks:
            started = time.monotonic()
            code, out = None, ""
            try:
                code, out = await self._exec(
                    job, box, "sh", "-c",
                    '. /work/services.env; exec sh -c "$1"', "check", check.command,
                    timeout_s=check.timeout_s, cwd=REPO, keep=LOG_CAP,
                )  # fmt: skip
            except DockerTimeout as exc:
                out = f"{exc.output}\ntimed out after {check.timeout_s} s"
            await self.logs.write(job.entry_id, check.name, out)
            done.append(
                CheckResult(check.name, code, round(time.monotonic() - started, 1), out)
            )
            if code != 0:
                await self._trust(box)
                return (
                    Verdict.TIMED_OUT if code is None else Verdict.FAILED,
                    done,
                )
        return Verdict.PASSED, done

    async def _trust(self, box: str) -> None:
        """A check that did not pass counts against the PR only when the container is
        still there and nothing in it ran out of memory."""
        state = await self._ok(
            "inspect", "--format", "{{.State.Running}} {{.State.OOMKilled}}", box
        )
        running, _, oom = state.strip().partition(" ")
        if oom == "true":
            raise InfraError("a check ran out of memory (memory_mb)")
        if running != "true":
            raise InfraError("the container was lost during a check")
        code, events = await self.docker.run(
            "exec", box, "cat", "/sys/fs/cgroup/memory.events"
        )
        if code != 0:  # files left in /tmp are memory and can starve this too
            raise InfraError("no answer after a check; out of memory (memory_mb)?")
        if re.search(r"^oom_kill [1-9]", events, re.M):
            raise InfraError("a check ran out of memory (memory_mb)")
