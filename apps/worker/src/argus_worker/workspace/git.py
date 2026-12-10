"""Hardened host git for a workspace the worker does not trust.

Port of `defaultGit` in `integrations/nanoclaw/argus-workspace.ts`: no hooks, no
fsmonitor, no background maintenance, no inherited `GIT_*` redirection, no
discovery above the workspaces root.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping

GIT_TIMEOUT_S = 30.0


class GitError(Exception):
    """git exited non-zero, timed out or could not start."""

    def __init__(self, message: str, *, code: int | None = None, stderr: str = ""):
        super().__init__(message)
        self.code = code
        self.stderr = stderr


# (args, cwd, ceiling) -> stripped stdout; raises GitError on a non-zero exit.
GitRunner = Callable[[list[str], str, str], Awaitable[str]]


def git_env(ceiling: str, extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CEILING_DIRECTORIES=ceiling,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    if extra_env:
        env.update(extra_env)
    return env


async def default_git(
    args: list[str],
    cwd: str,
    ceiling: str,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> str:
    argv = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "maintenance.auto=false",
        "-c",
        "gc.auto=0",
        *args,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=git_env(ceiling, extra_env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as err:
        raise GitError(f"git failed to start: {err}") from err
    try:
        out, err_out = await asyncio.wait_for(proc.communicate(), GIT_TIMEOUT_S)
    except TimeoutError as err:
        proc.kill()
        await proc.wait()
        raise GitError("git timed out") from err
    stderr = err_out.decode(errors="replace")
    if proc.returncode:
        raise GitError(
            f"git {args[0] if args else ''} exited {proc.returncode}: {stderr.strip()}",
            code=proc.returncode,
            stderr=stderr,
        )
    return out.decode(errors="replace").strip()


def git_with_env(extra_env: Mapping[str, str]) -> GitRunner:
    """Return a `GitRunner` that applies `extra_env` (e.g. `HTTPS_PROXY`, `GIT_SSL_CAINFO`)."""
    captured = dict(extra_env)

    async def _run(args: list[str], cwd: str, ceiling: str) -> str:
        return await default_git(args, cwd, ceiling, extra_env=captured)

    return _run
