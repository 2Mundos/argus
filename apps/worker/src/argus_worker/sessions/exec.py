"""Run a command inside the attempt's container.

Engines run in the container, not on the host: the supervisor reaches them with
`docker exec`. The env of an exec goes through the same credential check as the
container's own, plus an allow-list of the opaque values (a proxy lease token or a
sentinel) an engine's credential-named variable may carry.
"""

import shlex
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from argus_worker.runner import DockerCli, DockerError, DockerProcess, check_env


@dataclass(frozen=True)
class ExecResult:
    code: int
    stdout: str
    stderr: str


class Exec(Protocol):
    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        cwd: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
    ) -> ExecResult:
        """Run to the end; `on_stdout` also gets each stdout line as it arrives."""
        ...

    async def start(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> DockerProcess:
        """Start a command with stdin open; the caller must `stop()` it."""
        ...

    async def write_file(self, path: str, content: str, mode: str = "600") -> None: ...

    def allow(self, values: Collection[str]) -> None: ...


class DockerExec:
    """`Exec` over `docker exec` into one container."""

    def __init__(
        self,
        docker: DockerCli,
        container: str,
        *,
        opaque_values: Collection[str] = (),
        forbidden_values: Sequence[str] = (),
        proxy_urls: Collection[str] = (),
    ) -> None:
        self.docker = docker
        self.container = container
        self.opaque_values = set(opaque_values)
        self.forbidden_values = tuple(forbidden_values)
        self._ensured_tmpdirs: set[str] = set()
        self.proxy_urls = set(proxy_urls)

    def allow(self, values: Collection[str]) -> None:
        """Accept more opaque values (the token of a lease applied mid-attempt)."""
        self.opaque_values |= set(values)

    async def _exec_args(
        self, argv: Sequence[str], env: Mapping[str, str] | None, cwd: str | None
    ) -> list[str]:
        env = env or {}
        check_env(
            env,
            self.forbidden_values,
            self.opaque_values,
            proxy_urls=self.proxy_urls,
        )
        if (tmpdir := env.get("TMPDIR")) and tmpdir not in self._ensured_tmpdirs:
            self._ensured_tmpdirs.add(tmpdir)
            code, _out, err = await self.docker.run(
                "exec", self.container, "mkdir", "-p", tmpdir
            )
            if code != 0:
                raise DockerError(f"creating {tmpdir} failed: {err.strip()[:200]}")
        args = ["exec", "-i"]
        if cwd:
            args += ["-w", cwd]
        for name, value in sorted(env.items()):
            args += ["-e", f"{name}={value}"]
        return [*args, self.container, *argv]

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        cwd: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
    ) -> ExecResult:
        args = await self._exec_args(argv, env, cwd)
        stdin = stdin if stdin is not None else ""
        if on_stdout is None:
            code, out, err = await self.docker.run(*args, stdin=stdin)
        else:
            code, out, err = await self.docker.run(
                *args, stdin=stdin, on_stdout=on_stdout
            )
        return ExecResult(code, out, err)

    async def start(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> DockerProcess:
        return await self.docker.start(*await self._exec_args(argv, env, cwd))

    async def write_file(self, path: str, content: str, mode: str = "600") -> None:
        """Write a file inside the container (its tmpfs), never on the host."""
        q = shlex.quote(path)
        script = (
            f'mkdir -p "$(dirname {q})" && umask 077 && cat > {q} && chmod {mode} {q}'
        )
        result = await self.run(["sh", "-c", script], stdin=content)
        if result.code != 0:
            raise DockerError(f"writing {path} failed: {result.stderr.strip()[:200]}")


__all__ = ["DockerExec", "Exec", "ExecResult"]
