"""The Docker calls project runtimes need, behind a small protocol so tests can
fake the daemon. Every call is a subprocess (never inside a database
transaction) with a minimal environment: no Argus token, account secret or
provider credential is visible to Docker or to a build."""

import asyncio
import contextlib
import os
import secrets
import signal
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from argus_core.runtime import Probe

OWNER_KEY = "dev.argus.runtime.owner"
KEY_LABEL = "dev.argus.runtime.key"
# Docker reads these to find the daemon; nothing else of Argus's environment passes.
_ENV_KEEP = (
    "PATH",
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "XDG_RUNTIME_DIR",
)


@dataclass(frozen=True)
class Daemon:
    id: str
    platform: str  # os/arch as Docker names them, e.g. linux/amd64


@dataclass(frozen=True)
class BuildResult:
    ok: bool
    log_tail: str


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    output: str


class Docker(Protocol):
    async def daemon(self) -> Daemon: ...
    async def image_id(self, ref: str) -> str | None: ...
    async def image_label(self, ref: str, label: str) -> str | None: ...
    async def tag(self, image_id: str, ref: str) -> None: ...
    async def build(
        self,
        *,
        dockerfile: str,
        files: dict[str, bytes],
        base: str,
        ref: str,
        key: str,
        timeout_s: int,
    ) -> BuildResult: ...
    async def probe(self, ref: str, probe: Probe, run_as: str) -> ProbeResult: ...
    async def remove_owned_containers(self) -> int: ...


class DockerError(Exception):
    pass


class DockerTimeout(DockerError):
    def __init__(self, message: str, output: str = "") -> None:
        super().__init__(message)
        self.output = output  # what the command printed before it was stopped


async def _output(
    proc: asyncio.subprocess.Process,
    stdin: bytes | None,
    keep: int | None,
    out: bytearray,
) -> None:
    async def feed() -> None:
        if proc.stdin is not None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(stdin or b"")
                await proc.stdin.drain()
            proc.stdin.close()

    async def read() -> None:
        assert proc.stdout is not None
        while chunk := await proc.stdout.read(65536):
            out.extend(chunk)
            if keep is not None:
                del out[: max(0, len(out) - keep)]

    # Together: a child that answers while it reads would block on a full pipe.
    await asyncio.gather(read(), feed())
    await proc.wait()


class CliDocker:
    """`docker` on PATH against the daemon this process is configured for."""

    def __init__(self, owner: str, binary: str = "docker") -> None:
        # Probe containers carry this Argus's label, so cleanup removes only its own.
        self.binary = binary
        self.owner_label = f"{OWNER_KEY}={owner}"
        self._env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}

    async def run(
        self,
        *args: str,
        timeout_s: float = 60,
        stdin: bytes | None = None,
        keep: int | None = None,
    ) -> tuple[int, str]:
        """(exit code, output) of one docker command; `keep` bounds the output held in
        memory to its last bytes. The client never outlives the call: a timeout or a
        cancellation kills it (the daemon may still finish what it was asked)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                self.binary,
                *args,
                stdin=asyncio.subprocess.PIPE
                if stdin is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self._env,
                start_new_session=True,
            )
        except OSError as e:
            raise DockerError(f"docker is not available: {e.strerror or e}") from e
        out = bytearray()
        try:
            await asyncio.wait_for(_output(proc, stdin, keep, out), timeout_s)
        except TimeoutError:
            raise DockerTimeout(
                f"docker {args[0]} timed out after {timeout_s:.0f}s",
                out.decode(errors="replace"),
            ) from None
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    # Its group: a plugin (buildx) would keep the output open.
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        return proc.returncode or 0, out.decode(errors="replace")

    async def daemon(self) -> Daemon:
        code, out = await self.run(
            "info", "--format", "{{.ID}}|{{.OSType}}/{{.Architecture}}"
        )
        ident, _, platform = out.strip().partition("|")
        if code != 0 or not ident or not platform:
            raise DockerError(f"cannot read the Docker daemon: {out.strip()[:200]}")
        arch = {"x86_64": "amd64", "aarch64": "arm64"}
        os_name, _, machine = platform.partition("/")
        return Daemon(ident, f"{os_name}/{arch.get(machine, machine)}")

    async def image_id(self, ref: str) -> str | None:
        code, out = await self.run("image", "inspect", "--format", "{{.Id}}", ref)
        return out.strip() if code == 0 and out.strip().startswith("sha256:") else None

    async def image_label(self, ref: str, label: str) -> str | None:
        code, out = await self.run(
            "image",
            "inspect",
            "--format",
            f'{{{{index .Config.Labels "{label}"}}}}',
            ref,
        )
        return out.strip() or None if code == 0 else None

    async def tag(self, image_id: str, ref: str) -> None:
        code, out = await self.run("tag", image_id, ref)
        if code != 0:
            raise DockerError(f"docker tag failed: {out.strip()[:200]}")

    async def build(
        self,
        *,
        dockerfile: str,
        files: dict[str, bytes],
        base: str,
        ref: str,
        key: str,
        timeout_s: int,
    ) -> BuildResult:
        """Build in a fresh context that holds the Dockerfile and `files` only. `base`
        must be a tag of the exact base image (BuildKit cannot take an image id)."""
        with tempfile.TemporaryDirectory(prefix="argus-runtime-ctx-") as tmp:
            ctx = Path(tmp)
            (ctx / "Dockerfile").write_text(dockerfile)
            for name, data in files.items():
                (ctx / name).write_bytes(data)
            code, out = await self.run(
                "build",
                "--build-arg",
                f"BASE={base}",
                "--label",
                f"{KEY_LABEL}={key}",
                "--provenance=false",
                "--sbom=false",
                "-t",
                ref,
                str(ctx),
                timeout_s=timeout_s,
            )
        return BuildResult(code == 0, out[-2000:])

    async def probe(self, ref: str, probe: Probe, run_as: str) -> ProbeResult:
        """Run one probe like a task container runs: its uid, every capability dropped,
        no new privileges, no network, read-only root with scratch space in tmpfs."""
        name = f"argus-rt-probe-{secrets.token_hex(4)}"
        args = [
            "run",
            "--rm",
            "--name",
            name,
            "--label",
            self.owner_label,
            "--user",
            run_as,
            "--cap-drop=ALL",
            "--security-opt",
            "no-new-privileges",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,size=512m",  # noqa: S108 - a tmpfs inside the probe container
            "--pids-limit",
            "512",
            "--memory",
            "2g",
            "-e",
            "HOME=/home/node",
            "-e",
            "UV_CACHE_DIR=/tmp/uv-cache",
            "--entrypoint",
            probe.argv[0],
            ref,
            *probe.argv[1:],
        ]
        try:
            code, out = await self.run(*args, timeout_s=180)
        except DockerError as e:
            await self.run("rm", "-f", name)
            return ProbeResult(False, str(e))
        return ProbeResult(code == 0, out[-1500:])

    async def remove_owned_containers(self) -> int:
        code, out = await self.run("ps", "-aq", "--filter", f"label={self.owner_label}")
        ids = out.split() if code == 0 else []
        if ids:
            await self.run("rm", "-f", *ids)
        return len(ids)
