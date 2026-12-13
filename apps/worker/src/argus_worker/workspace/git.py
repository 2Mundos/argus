"""Hardened host git for a workspace the worker does not trust.

Port of `defaultGit` in `integrations/nanoclaw/argus-workspace.ts`: no hooks, no
fsmonitor, no background maintenance, no inherited `GIT_*` redirection, no
discovery above the workspaces root.
"""

import asyncio
import contextlib
import os
import shutil
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence

GIT_TIMEOUT_S = 30.0
# A first fetch and checkout move a whole repository.
TRANSFER_TIMEOUT_S = 600.0


class GitError(Exception):
    """git exited non-zero, timed out or could not start."""

    def __init__(self, message: str, *, code: int | None = None, stderr: str = ""):
        super().__init__(message)
        self.code = code
        self.stderr = stderr


class GitTimeout(GitError):
    """A git command outran its limit; its whole process group was killed."""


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


async def _settle[T](future: asyncio.Future[T]) -> bool:
    """Wait for `future` to finish whatever cancellations arrive; True if one did."""
    cancelled = False
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


async def _kill_group(proc: asyncio.subprocess.Process) -> bool:
    """SIGKILL the process's group and reap it; True if a cancellation arrived."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    # Reading the pipes to their end means every process holding them has exited.
    reaped = asyncio.ensure_future(proc.communicate())
    cancelled = await _settle(reaped)
    reaped.result()
    return cancelled


async def run_in_group(
    argv: Sequence[str],
    timeout_s: float,
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int | None, bytes, bytes]:
    """Run a command in its own process group: (exit code, stdout, stderr). On a
    timeout or a cancellation the whole group, with any helper the command started,
    is killed and reaped before `TimeoutError` or `CancelledError` leaves."""
    spawning = asyncio.ensure_future(
        asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    )
    if await _settle(spawning):
        if spawning.exception() is None:
            await _kill_group(spawning.result())
        raise asyncio.CancelledError
    proc = spawning.result()
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except BaseException:
        if await _kill_group(proc):
            raise asyncio.CancelledError from None
        raise
    return proc.returncode, out, err


_CONTAINER_GIT_WRAPPER = "/usr/local/lib/argus/bin/git"
_REAL_GIT = "/usr/bin/git"


def _host_git_bin() -> str:
    """Resolve host git, bypassing the in-container `argus-git` wrapper when tests
    run inside a worker-agent container (host git passes `-c core.hooksPath=/dev/null`
    intentionally for untrusted workspaces)."""
    if shutil.which("git") == _CONTAINER_GIT_WRAPPER and os.access(_REAL_GIT, os.X_OK):
        return _REAL_GIT
    return "git"


async def default_git(
    args: list[str],
    cwd: str,
    ceiling: str,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> str:
    argv = [
        _host_git_bin(),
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
    transfer = args[:1] in (["fetch"], ["checkout"])
    try:
        code, out, err_out = await run_in_group(
            argv,
            TRANSFER_TIMEOUT_S if transfer else GIT_TIMEOUT_S,
            cwd=cwd,
            env=git_env(ceiling, extra_env),
        )
    except TimeoutError as err:
        raise GitTimeout(f"git {args[0] if args else ''} timed out") from err
    except OSError as err:
        raise GitError(f"git failed to start: {err}") from err
    stderr = err_out.decode(errors="replace")
    if code:
        raise GitError(
            f"git {args[0] if args else ''} exited {code}: {stderr.strip()}",
            code=code,
            stderr=stderr,
        )
    return out.decode(errors="replace").strip()


def git_with_env(extra_env: Mapping[str, str]) -> GitRunner:
    """Return a `GitRunner` that applies `extra_env` (e.g. `HTTPS_PROXY`, `GIT_SSL_CAINFO`)."""
    captured = dict(extra_env)

    async def _run(args: list[str], cwd: str, ceiling: str) -> str:
        return await default_git(args, cwd, ceiling, extra_env=captured)

    return _run
