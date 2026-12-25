"""Async Docker lifecycle for the task container.

The supervisor starts the agent container itself, with a hardened profile and a
label that lets a restarted worker find and remove what a crash left behind. The
Docker CLI sits behind `DockerCli` so tests assert the exact arguments against a
stub. The container never gets the Docker socket and never gets a host-held secret.
"""

import asyncio
import contextlib
import json
import os
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, Self

INSTANCE_LABEL = "argus.worker.instance"
_INSPECT_FORMAT = (
    '{{.Id}}|{{.Name}}|{{index .Config.Labels "'
    + INSTANCE_LABEL
    + '"}}|{{.State.Running}}'
)
TASK_LABEL = "argus.worker.task"
LAUNCH_LABEL = "argus.worker.launch"  # one unique token per `docker run`
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_EXIT_FORMAT = "{{.State.Running}}|{{.State.ExitCode}}|{{.State.OOMKilled}}|{{.Name}}"
LAUNCH_PROOF_FORMAT = (
    '{{.Id}}|{{index .Config.Labels "'
    + INSTANCE_LABEL
    + '"}}|{{index .Config.Labels "'
    + LAUNCH_LABEL
    + '"}}'
)

# One JSON object, so a label or a path can hold any character without being misread.
CREATED_FORMAT = (
    '{"id":{{json .Id}},"labels":{{json .Config.Labels}},"mounts":{{json .Mounts}}}'
)


@dataclass(frozen=True, slots=True)
class LaunchTokenLookup:
    """Result of listing containers for one launch token.

    `absent` means docker answered successfully and none match; `unsettled` means
    anything else (timeout, error, ambiguous ids, failed inspect)."""

    kind: Literal["proved", "absent", "unsettled"]
    container_id: str | None = None

    @classmethod
    def unsettled(cls) -> Self:
        return cls("unsettled")

    @classmethod
    def absent(cls) -> Self:
        return cls("absent")

    @classmethod
    def proved(cls, container_id: str) -> Self:
        return cls("proved", container_id)


# Env names that never belong in the container, except the opaque proxy lease token
# and the exact names in `_NON_SECRET_NAMES`.
_SECRET_NAME = re.compile(
    r"(KEY|SECRET|PASSWORD|OAUTH|CREDENTIAL|TOKEN)", re.IGNORECASE
)
_ALLOWED_TOKEN_PREFIX = "ARGUS_PROXY_TOKEN"  # noqa: S105 - an env name, not a secret
_FORBIDDEN_NAMES = frozenset({"ARGUS_AGENT_TOKEN", "ARGUS_BOOTSTRAP_TOKEN"})
_NON_SECRET_NAMES = frozenset(
    {
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
        "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS",
        # Random, minted by this worker for one attempt; opens nothing outside it
        # (`delivery.scope_merge_authorization`).
        "ARGUS_MERGE_AUTH_KEY",
    }
)
_PROXY_ENV_NAMES = frozenset({"HTTPS_PROXY", "https_proxy"})
# The session drives the container through `docker exec`, so it must outlive the
# image's own CMD (`node` in the worker-agent image exits at once without a TTY).
KEEPALIVE_COMMAND = ("sleep", "infinity")


class SpecError(ValueError):
    """The container spec would hand the task something it must never hold."""


@dataclass(frozen=True)
class Mount:
    source: str
    target: str
    read_only: bool = False


def session_tmpfs(size: str = "512m") -> tuple[str, ...]:
    """The memory-backed mounts of a session container; `size` bounds `/tmp`."""
    return (
        f"/tmp:rw,nosuid,size={size}",  # noqa: S108 - a container path
        "/run:rw,nosuid,size=16m",
    )


@dataclass(frozen=True)
class ContainerSpec:
    name: str
    image: str
    instance_id: str
    task_id: str
    env: dict[str, str] = field(default_factory=dict)
    mounts: tuple[Mount, ...] = ()
    command: tuple[str, ...] = KEEPALIVE_COMMAND
    cpus: str = "2"
    memory: str = "4g"
    pids_limit: int = 512
    tmpfs: tuple[str, ...] = session_tmpfs()
    seccomp_profile: Path | None = None
    apparmor_profile: str | None = None
    codex_bwrap: bool = False
    host_gateway: bool = False  # resolve host.docker.internal to the Docker host
    launch_token: str | None = None  # label that finds the container without its id


class DockerProcess(Protocol):
    """A started `docker <args>` with stdin open: line-oriented, bounded, killable."""

    async def send(self, line: str) -> None:
        """Write one line (a newline is added) to stdin; a closed pipe is ignored."""
        ...

    async def read_line(self) -> str | None:
        """The next stdout line, or None once stdout is closed."""
        ...

    def stderr_tail(self) -> str:
        """The last bytes of stderr read so far (bounded)."""
        ...

    async def wait(self) -> int:
        """The exit code, once the process has exited."""
        ...

    async def stop(self, *, grace: float = 0.0) -> None:
        """Close stdin, give the process `grace` seconds to exit, then kill and reap."""
        ...


class DockerCli(Protocol):
    async def run(
        self,
        *args: str,
        stdin: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        """Run `docker <args>`: (exit code, stdout, stderr). `stdin` is piped in;
        `on_stdout`, when given, also gets each stdout line as it arrives."""
        ...

    async def start(self, *args: str) -> DockerProcess:
        """Spawn `docker <args>` with stdin open, for a request/response exchange."""
        ...


STDERR_KEEP = 4096
STDOUT_LINE_LIMIT = 16 * 1024 * 1024
STREAM_LINE_MAX = 1024 * 1024  # longer stdout lines are not handed to `on_stdout`


class SubprocessDockerProcess:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        self._err = bytearray()
        self._drain = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        stream = self._proc.stderr
        assert stream is not None
        while chunk := await stream.read(4096):
            self._err += chunk
            del self._err[:-STDERR_KEEP]

    async def send(self, line: str) -> None:
        stdin = self._proc.stdin
        assert stdin is not None
        # a gone process is reported by the reader as its exit
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            stdin.write(line.encode() + b"\n")
            await stdin.drain()

    async def read_line(self) -> str | None:
        stdout = self._proc.stdout
        assert stdout is not None
        line = await stdout.readline()
        return line.decode(errors="replace") if line else None

    def stderr_tail(self) -> str:
        return bytes(self._err).decode(errors="replace")

    async def wait(self) -> int:
        return await self._proc.wait()

    async def stop(self, *, grace: float = 0.0) -> None:
        stdin = self._proc.stdin
        if stdin is not None:
            with contextlib.suppress(OSError):
                stdin.close()
        try:
            if grace > 0 and self._proc.returncode is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._proc.wait(), grace)
        finally:
            if self._proc.returncode is None:
                self._proc.kill()
            await self._proc.wait()
            self._drain.cancel()
            await asyncio.gather(self._drain, return_exceptions=True)


async def _stream_lines(
    stream: asyncio.StreamReader, on_line: Callable[[str], None]
) -> bytes:
    """All of `stream`, handing each complete line (up to `STREAM_LINE_MAX` bytes) to
    `on_line` as it arrives. A failing callback is ignored: it never loses output."""
    out = bytearray()
    start = 0  # where the unfinished line begins in `out`
    while chunk := await stream.read(65536):
        out += chunk
        while (nl := out.find(b"\n", start)) >= 0:
            if nl - start <= STREAM_LINE_MAX:
                with contextlib.suppress(Exception):
                    on_line(out[start:nl].decode(errors="replace"))
            start = nl + 1
    if len(out) > start and len(out) - start <= STREAM_LINE_MAX:
        with contextlib.suppress(Exception):
            on_line(out[start:].decode(errors="replace"))
    return bytes(out)


def _text(raw: bytes) -> str:
    """Docker's output, which a container may fill with any bytes."""
    return raw.decode(errors="replace")


class SubprocessDocker:
    async def run(
        self,
        *args: str,
        stdin: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if on_stdout is None:
            try:
                out, err = await proc.communicate(
                    stdin.encode() if stdin is not None else None
                )
            finally:
                if proc.returncode is None:  # cancelled: kill and reap our own CLI
                    proc.kill()
                    await proc.wait()
            return proc.returncode or 0, _text(out), _text(err)
        assert proc.stdout is not None and proc.stderr is not None

        async def feed() -> None:
            if proc.stdin is None:
                return
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write((stdin or "").encode())
                await proc.stdin.drain()
            proc.stdin.close()

        try:
            _, out, err = await asyncio.gather(
                feed(), _stream_lines(proc.stdout, on_stdout), proc.stderr.read()
            )
            await proc.wait()
        finally:
            if proc.returncode is None:  # cancelled: never leave the exec running
                proc.kill()
                await proc.wait()
        return proc.returncode or 0, _text(out), _text(err)

    async def start(self, *args: str) -> DockerProcess:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STDOUT_LINE_LIMIT,
        )
        return SubprocessDockerProcess(proc)


class DockerError(RuntimeError):
    pass


class LaunchRefused(DockerError):
    """`docker run` came back with the daemon's own error response: the daemon
    answered the request, so no container of it can appear later. Every other
    failure of a launch (a timeout, a cancelled or killed client, a lost
    connection, an unrecognised exit) leaves the outcome unknown."""


@dataclass(frozen=True)
class ExitInfo:
    code: int | None  # None: Docker did not say
    oom_killed: bool = False


def check_env(
    env: Mapping[str, str],
    forbidden_values: Sequence[str] = (),
    opaque_values: Collection[str] = (),
    *,
    proxy_urls: Collection[str] = (),
) -> None:
    """Refuse an env that would hand a process a credential. A credential-shaped name
    is allowed only as the proxy token prefix, as an exact name in `_NON_SECRET_NAMES`,
    or (`opaque_values`, for an engine's own variable such as `ANTHROPIC_API_KEY`)
    carrying a proxy token or a sentinel. No name may carry one of `forbidden_values`.
    `HTTPS_PROXY` / `https_proxy` may carry a listed `proxy_urls` CONNECT endpoint."""
    for name, value in env.items():
        if name in _FORBIDDEN_NAMES:
            raise SpecError(f"{name} never enters the container")
        if value and value in forbidden_values:
            if name in _PROXY_ENV_NAMES and value in proxy_urls:
                continue
            raise SpecError(f"{name} carries a secret the host holds")
        if (
            name in _NON_SECRET_NAMES
            or not _SECRET_NAME.search(name)
            or name.startswith(_ALLOWED_TOKEN_PREFIX)
        ):
            continue
        if value not in opaque_values:
            raise SpecError(f"{name} looks like a credential; use a proxy lease")


def validate_spec(spec: ContainerSpec, forbidden_values: Sequence[str] = ()) -> None:
    for mount in spec.mounts:
        if "docker.sock" in mount.source or "docker.sock" in mount.target:
            raise SpecError("the Docker socket is never mounted into the container")
    check_env(spec.env, forbidden_values)
    if spec.codex_bwrap and (spec.seccomp_profile is None or not spec.apparmor_profile):
        raise SpecError("the Codex bwrap hook needs the seccomp and AppArmor profiles")


def build_run_args(spec: ContainerSpec) -> list[str]:
    args = [
        "run",
        "-d",
        # docker-init as PID 1 forwards SIGTERM (a bare `sleep` as PID 1 ignores
        # it, so teardown would wait for SIGKILL) and reaps orphaned processes.
        "--init",
        "--name",
        spec.name,
        "--label",
        f"{INSTANCE_LABEL}={spec.instance_id}",
        "--label",
        f"{TASK_LABEL}={spec.task_id}",
        *(
            ("--label", f"{LAUNCH_LABEL}={spec.launch_token}")
            if spec.launch_token
            else ()
        ),
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--cpus",
        spec.cpus,
        "--memory",
        spec.memory,
        "--pids-limit",
        str(spec.pids_limit),
    ]
    for tmpfs in spec.tmpfs:
        args += ["--tmpfs", tmpfs]
    if spec.seccomp_profile is not None:
        args += ["--security-opt", f"seccomp={spec.seccomp_profile}"]
    if spec.apparmor_profile:
        args += ["--security-opt", f"apparmor={spec.apparmor_profile}"]
    if spec.host_gateway:
        args += ["--add-host", "host.docker.internal:host-gateway"]
    env = dict(spec.env)
    if spec.codex_bwrap:
        env["ARGUS_CODEX_SANDBOX"] = "bwrap"
    for mount in spec.mounts:
        suffix = ":ro" if mount.read_only else ""
        args += ["-v", f"{mount.source}:{mount.target}{suffix}"]
    for name, value in sorted(env.items()):
        args += ["-e", f"{name}={value}"]
    return [*args, spec.image, *spec.command]


class ContainerRunner:
    def __init__(
        self,
        docker: DockerCli,
        instance_id: str,
        *,
        forbidden_values: Sequence[str] = (),
    ) -> None:
        self.docker = docker
        self.instance_id = instance_id
        self.forbidden_values = tuple(forbidden_values)

    async def _ok(self, *args: str) -> str:
        code, out, err = await self.docker.run(*args)
        if code != 0:
            raise DockerError(f"docker {args[0]} failed: {err.strip()[:300]}")
        return out

    async def start(self, spec: ContainerSpec) -> str:
        if spec.instance_id != self.instance_id:
            raise SpecError("the container must carry this worker's instance label")
        validate_spec(spec, self.forbidden_values)
        code, out, err = await self.docker.run(*build_run_args(spec))
        if code != 0:
            text = f"docker run failed: {err.strip()[:300]}"
            if "error response from daemon" in err.lower():
                raise LaunchRefused(text)
            raise DockerError(text)
        return out.strip()

    async def create(self, spec: ContainerSpec) -> str:
        """`docker create`: the container exists, stopped, and none of its image's
        code has run. Returns its immutable id. The caller validates what the daemon
        made (`created_as_validated`) and only then calls `begin`."""
        if spec.instance_id != self.instance_id:
            raise SpecError("the container must carry this worker's instance label")
        validate_spec(spec, self.forbidden_values)
        code, out, err = await self.docker.run("create", *build_run_args(spec)[2:])
        if code != 0:
            text = f"docker create failed: {err.strip()[:300]}"
            if "error response from daemon" in err.lower():
                raise LaunchRefused(text)
            raise DockerError(text)
        return out.strip()

    async def probe(
        self, spec: ContainerSpec, *, timeout_s: float
    ) -> tuple[int, str, str]:
        """Run `spec.command` to its end in a throwaway container with the profile of a
        task container but no network, and never pull its image. A container whose
        client was abandoned (timeout, cancellation) is removed by its unique name."""
        if spec.instance_id != self.instance_id:
            raise SpecError("the container must carry this worker's instance label")
        validate_spec(spec, self.forbidden_values)
        flags = ("--rm", "--pull", "never", "--network", "none")
        try:
            return await asyncio.wait_for(
                self.docker.run("run", *flags, *build_run_args(spec)[2:]), timeout_s
            )
        except (TimeoutError, asyncio.CancelledError):
            with contextlib.suppress(TimeoutError, DockerError, OSError):
                await asyncio.wait_for(self.docker.run("rm", "-f", spec.name), 10)
            raise

    async def begin(self, container_id: str) -> None:
        """Start a container made by `create`, by its exact id."""
        code, _out, err = await self.docker.run("start", container_id)
        if code != 0:
            raise DockerError(f"docker start failed: {err.strip()[:300]}")

    async def remove_created(
        self, container_id: str, *, call_timeout_s: float = 10.0
    ) -> bool:
        """Force-remove one container by id after proving it ours, and confirm it is
        gone. True only on that confirmation; a started container is killed by the
        removal, a never-started one simply disappears, so it cannot start later."""
        proof = await self._identify(container_id, None, call_timeout_s=call_timeout_s)
        if proof is None or proof[0] == "foreign":
            return False
        if proof[0] != "absent":
            try:
                await asyncio.wait_for(
                    self.docker.run("rm", "-f", proof[1]), call_timeout_s
                )
            except (TimeoutError, DockerError, OSError):
                return False
            proof = await self._identify(
                container_id, None, call_timeout_s=call_timeout_s
            )
        return proof is not None and proof[0] == "absent"

    async def resolve_launch_token(
        self, launch_token: str, *, call_timeout_s: float = 10.0
    ) -> LaunchTokenLookup:
        """List containers for `launch_token` on this instance.

        `proved` carries the full id after inspect; `absent` is a successful listing
        with zero matches; `unsettled` is any error, ambiguity or failed proof."""
        try:
            code, out, _ = await asyncio.wait_for(
                self.docker.run(
                    "ps",
                    "-a",
                    "-q",
                    "--no-trunc",
                    "--filter",
                    f"label={LAUNCH_LABEL}={launch_token}",
                    "--filter",
                    f"label={INSTANCE_LABEL}={self.instance_id}",
                ),
                call_timeout_s,
            )
        except (TimeoutError, DockerError, OSError):
            return LaunchTokenLookup.unsettled()
        if code != 0:
            return LaunchTokenLookup.unsettled()
        ids = [i for i in out.split() if i]
        if not ids:
            return LaunchTokenLookup.absent()
        if len(ids) != 1:
            return LaunchTokenLookup.unsettled()
        cid = await self.prove_launch_container(
            ids[0], launch_token, call_timeout_s=call_timeout_s
        )
        if cid is None:
            return LaunchTokenLookup.unsettled()
        return LaunchTokenLookup.proved(cid)

    async def prove_launch_container(
        self,
        container_id: str,
        launch_token: str,
        *,
        call_timeout_s: float = 10.0,
    ) -> str | None:
        """Read-only: full id when `inspect` shows this instance and launch token on
        the container `container_id`; None when foreign, malformed or unproved."""
        if not _CONTAINER_ID.fullmatch(container_id):
            return None
        try:
            code, out, _err = await asyncio.wait_for(
                self.docker.run(
                    "inspect",
                    "--type",
                    "container",
                    "-f",
                    LAUNCH_PROOF_FORMAT,
                    container_id,
                ),
                call_timeout_s,
            )
        except (TimeoutError, DockerError, OSError):
            return None
        if code != 0:
            return None
        fields = out.strip().split("|")
        if len(fields) != 3:
            return None
        cid, inst, launch = fields
        if (
            inst != self.instance_id
            or launch != launch_token
            or not cid
            or not cid.startswith(container_id)
        ):
            return None
        return cid

    async def wait(self, name: str) -> ExitInfo:
        """The container's exit, once it ended. `oom_killed` only on the runtime's own
        state of this very container (failure classes 3.2.1); 137 alone is a SIGKILL."""
        out = await self._ok("wait", name)
        code = int(out.strip() or "0")
        rc, state, _ = await self.docker.run(
            "inspect", "--type", "container", "-f", _EXIT_FORMAT, name
        )
        oom = rc == 0 and state.strip() == f"false|137|true|/{name}"
        return ExitInfo(code, oom)

    async def session_state(
        self, container_id: str, *, call_timeout_s: float = 5.0
    ) -> Literal["running", "gone", "unknown"]:
        """Whether this exact container still runs; `unknown` when Docker cannot say
        or the container is not provably this worker's."""
        proof = await self._identify(container_id, None, call_timeout_s=call_timeout_s)
        if proof is None or proof[0] == "foreign":
            return "unknown"
        return "running" if proof[0] == "running" else "gone"

    async def _identify(
        self, ref: str, name: str | None, *, call_timeout_s: float
    ) -> tuple[str, str] | None:
        """Read-only ownership proof for the container `ref` (an id): returns
        ("absent", "") when docker says there is none, ("foreign", "") when it is not
        provably this worker's, ("stopped"|"running", full id) when it is, and None
        when docker cannot say. Never changes anything."""
        try:
            code, out, err = await asyncio.wait_for(
                self.docker.run(
                    "inspect", "--type", "container", "-f", _INSPECT_FORMAT, ref
                ),
                call_timeout_s,
            )
        except (TimeoutError, DockerError, OSError):
            return None
        if code != 0:
            return ("absent", "") if "no such" in err.lower() else None
        fields = out.strip().split("|")
        if len(fields) != 4:
            return ("foreign", "")
        cid, cname, label, running = fields
        if (
            label != self.instance_id
            or not cid
            or not cid.startswith(ref)
            or (name is not None and cname != f"/{name}")
        ):
            return ("foreign", "")
        return ("running" if running != "false" else "stopped", cid)

    async def stop(
        self,
        container_id: str | None,
        grace_s: float,
        *,
        name: str | None = None,
        remove: bool = True,
        call_timeout_s: float = 10.0,
    ) -> bool:
        """SIGTERM, wait up to `grace_s`, then SIGKILL, then remove (unless `remove` is
        off, so its state and logs can still be read): only the
        container with this exact id, and only after it is proved to be ours. A
        missing id (never launched, or a start that never returned one) or a name
        alone is never enough to act on: names are reused.

        Every docker call is bounded by `call_timeout_s` (the wait by `grace_s`); a
        call that overruns is cancelled, which kills and reaps its docker client, and
        the stop gives up. Returns True only when every step answered; a False
        proves nothing, so callers must confirm with `confirm_stopped`."""
        if not container_id:
            return True
        proof = await self._identify(container_id, name, call_timeout_s=call_timeout_s)
        if proof is None or proof[0] in ("absent", "foreign"):
            return proof is not None
        cid = proof[1]
        try:
            await asyncio.wait_for(
                self.docker.run("kill", "--signal", "SIGTERM", cid), call_timeout_s
            )
            try:
                await asyncio.wait_for(self.docker.run("wait", cid), grace_s)
            except TimeoutError:
                await asyncio.wait_for(
                    self.docker.run("kill", "--signal", "SIGKILL", cid), call_timeout_s
                )
            if remove:
                await asyncio.wait_for(self.docker.run("rm", "-f", cid), call_timeout_s)
        except (TimeoutError, DockerError, OSError):
            return False
        return True

    async def confirm_stopped(
        self,
        name: str | None = None,
        *,
        container_id: str | None = None,
        attempts: int = 3,
        call_timeout_s: float = 10.0,
    ) -> bool:
        """True only when this worker's own container is provably not running.

        Anchored on the immutable `container_id` recorded when the worker started
        the container, never on a name. `inspect --type container <id>` must show the
        same id and this instance's label (and `name`, when one is given); only then
        is a running container killed and removed, by id, and re-checked. No such
        container means nothing of ours runs. Without an id (never launched, or the
        start never returned) only a read-only look at the name is allowed: an
        absent name is "nothing there", anything present is "not confirmed" and is
        left alone. A foreign or unlabelled container, an id that does not match, an
        unparseable answer or an unreachable daemon is "not confirmed".
        """
        if name is not None and not name.startswith(f"argus-{self.instance_id}-"):
            return False
        want = (container_id or "").strip()
        if not want:
            if name is None:
                return False
            proof = await self._identify_name(name, call_timeout_s)
            return proof == "absent"
        for _ in range(attempts):
            proof = await self._identify(want, name, call_timeout_s=call_timeout_s)
            if proof is None:
                continue
            state, cid = proof
            if state == "absent":
                return True
            if state == "foreign":
                return False
            if state == "stopped":
                return True
            for args in (("kill", "--signal", "SIGKILL", cid), ("rm", "-f", cid)):
                with contextlib.suppress(TimeoutError, DockerError, OSError):
                    await asyncio.wait_for(self.docker.run(*args), call_timeout_s)
        return False

    async def _identify_name(self, name: str, call_timeout_s: float) -> str | None:
        """Read-only: "absent" when no container carries `name`, else something else."""
        try:
            code, _, err = await asyncio.wait_for(
                self.docker.run(
                    "inspect", "--type", "container", "-f", "{{.Id}}", name
                ),
                call_timeout_s,
            )
        except (TimeoutError, DockerError, OSError):
            return None
        if code != 0 and "no such" in err.lower():
            return "absent"
        return "present"

    async def created_mounts(
        self,
        container_id: str,
        launch_token: str | None,
        *,
        call_timeout_s: float = 10.0,
    ) -> list[Mount] | None:
        """The bind mounts the daemon recorded for this exact container, after proving
        its id, this instance's label and (when one was set) its launch label. None
        when it cannot say, or when any mount is not a bind (an image's `VOLUME`
        included): callers treat that as untrusted. Docker reports a source as it was
        given (a symlink stays a symlink) and resolves it when the container starts."""
        try:
            code, out, _ = await asyncio.wait_for(
                self.docker.run(
                    "inspect",
                    "--type",
                    "container",
                    "-f",
                    CREATED_FORMAT,
                    container_id,
                ),
                call_timeout_s,
            )
        except (TimeoutError, DockerError, OSError):
            return None
        if code != 0:
            return None
        try:
            made = json.loads(out)
            labels = made["labels"] or {}
            if (
                made["id"] != container_id
                or labels.get(INSTANCE_LABEL) != self.instance_id
                or (launch_token and labels.get(LAUNCH_LABEL) != launch_token)
                or any(
                    m["Type"] != "bind" or not isinstance(m["RW"], bool)
                    for m in made["mounts"] or []
                )
            ):
                return None
            return [
                Mount(m["Source"], m["Destination"], read_only=not m["RW"])
                for m in made["mounts"] or []
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            return None

    async def created_as_validated(
        self,
        container_id: str,
        launch_token: str | None,
        validated: Collection[Mount],
        *,
        call_timeout_s: float = 10.0,
    ) -> bool:
        """Between create and start: whether this exact container has the validated
        mounts (`source` canonical) and no other, each with its target and access mode.
        A second look by name, not proof of what start will mount."""
        made = await self.created_mounts(
            container_id, launch_token, call_timeout_s=call_timeout_s
        )
        if made is None:
            return False

        def same() -> bool:
            return sorted(
                (os.path.realpath(m.source), m.target, m.read_only) for m in made
            ) == sorted(
                (m.source, os.path.normpath(m.target), m.read_only) for m in validated
            )

        return await asyncio.to_thread(same)

    async def live_containers(
        self, *, call_timeout_s: float = 10.0
    ) -> list[str] | None:
        """Ids of this instance's containers that may still be using the filesystem
        (running, paused or restarting), by label. None when docker cannot say, which
        callers must treat exactly like "something is alive"."""
        try:
            code, out, _ = await asyncio.wait_for(
                self.docker.run(
                    "ps",
                    "-q",
                    "--no-trunc",
                    "--filter",
                    f"label={INSTANCE_LABEL}={self.instance_id}",
                    "--filter",
                    "status=running",
                    "--filter",
                    "status=paused",
                    "--filter",
                    "status=restarting",
                ),
                call_timeout_s,
            )
        except (TimeoutError, DockerError, OSError):
            return None
        return out.split() if code == 0 else None

    async def reap_orphans(self) -> list[str]:
        """Remove every container labelled for this instance: what a crashed
        predecessor left behind. Returns the removed ids."""
        out = await self._ok(
            "ps", "-aq", "--filter", f"label={INSTANCE_LABEL}={self.instance_id}"
        )
        ids = out.split()
        if ids:
            await self._ok("rm", "-f", *ids)
        return ids
