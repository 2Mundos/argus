"""Command guard presence check (port of `integrations/nanoclaw/argus-guard.ts`).

A guarded engine must not start unless its image registers `command_guard.py` as a
PreToolUse Bash hook (command guard spec 3, failure class 3.3).
"""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Engines whose image registers the command guard hook (command guard spec 3).
GUARDED_ENGINES = frozenset({"claude"})

# Where Claude Code reads managed settings on Linux; the tools layer installs them here.
DEFAULT_MANAGED_SETTINGS_PATH = "/etc/claude-code/managed-settings.json"

_IMAGE_READ_TIMEOUT_S = 60.0
_IMAGE_READ_MAX_BYTES = 1024 * 1024


@dataclass(frozen=True)
class GuardBlock:
    reason: str
    error: str


def registers_command_guard(settings: Any) -> bool:
    """True when the managed settings register `command_guard.py` as a PreToolUse
    Bash hook."""
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    pre = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    if not isinstance(pre, list):
        return False
    for entry in pre:
        if not isinstance(entry, dict):
            continue
        matcher = entry.get("matcher")
        if not isinstance(matcher, str) or "Bash" not in matcher.split("|"):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list) and any(
            isinstance(h, dict)
            and isinstance(h.get("command"), str)
            and "command_guard.py" in h["command"]
            for h in inner
        ):
            return True
    return False


def _guarded(engine: str, env: Mapping[str, str]) -> bool:
    """False when the guard is off (`ARGUS_COMMAND_GUARD=0|off`) or the engine has no
    hook."""
    off = env.get("ARGUS_COMMAND_GUARD", "").strip().lower()
    return off not in ("0", "off") and engine in GUARDED_ENGINES


def _block_unless_registered(
    engine: str, where: str, read: Callable[[], str]
) -> GuardBlock | None:
    registered = False
    try:
        registered = registers_command_guard(json.loads(read()))
    except Exception:
        # Unreadable or malformed settings: the hook is not in effect.
        registered = False
    if registered:
        return None
    return GuardBlock(
        reason="env_guard_missing",
        error=(
            f"the {engine} engine would start without the command guard hook "
            f"({where} does not register command_guard.py as a PreToolUse Bash hook)"
        ),
    )


def _read_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def command_guard_block(
    engine: str,
    settings_path: str | None,
    env: Mapping[str, str] | None = None,
    read: Callable[[str], str] = _read_text,
) -> GuardBlock | None:
    """`env_guard_missing` when a guarded engine would start without the hook.

    None when the guard is off, the engine is not guarded, or the hook is registered.
    An unset or empty `settings_path` checks `DEFAULT_MANAGED_SETTINGS_PATH`.
    """
    env = os.environ if env is None else env
    if not _guarded(engine, env):
        return None
    path = (settings_path or "").strip() or DEFAULT_MANAGED_SETTINGS_PATH
    return _block_unless_registered(engine, path, lambda: read(path))


def worker_command_guard_block(
    engine: str,
    configured_path: str | None,
    env: Mapping[str, str] | None = None,
    read: Callable[[str], str] = _read_text,
) -> GuardBlock | None:
    """The check on this process's own filesystem: the channel's path, else
    `ARGUS_CLAUDE_MANAGED_SETTINGS`, else the default."""
    env = os.environ if env is None else env
    path = (
        configured_path
        if configured_path is not None
        else env.get("ARGUS_CLAUDE_MANAGED_SETTINGS", "").strip()
    )
    return command_guard_block(engine, path, env, read)


async def read_image_file(image: str, path: str, bin: str | None = None) -> str:
    """`path` inside `image`, printed by a throwaway container with no network that
    never pulls (`CONTAINER_RUNTIME_BIN`, default `docker`). Raises when the image is
    not on this daemon or the file is not in it."""
    if not image or image.startswith("-"):
        raise ValueError(f"not an image reference: {image}")
    runtime = bin or os.environ.get("CONTAINER_RUNTIME_BIN", "").strip() or "docker"
    argv = [
        runtime,
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--entrypoint",
        "cat",
        image,
        path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), _IMAGE_READ_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        detail = err.decode(errors="replace").strip()
        raise RuntimeError(f"{runtime} exited {proc.returncode}: {detail}")
    if len(out) > _IMAGE_READ_MAX_BYTES:
        raise RuntimeError("image file exceeds the size limit")
    return out.decode(errors="replace")


async def session_image_command_guard_block(
    engine: str,
    image: Callable[[], Awaitable[str]],
    read: Callable[[str, str], Awaitable[str]] = read_image_file,
    env: Mapping[str, str] | None = None,
) -> GuardBlock | None:
    """The check against the image the agent session will run (command guard spec 3).

    `image` names the session's image and `read` prints a file from it; either
    failing blocks, as a file without the hook does.
    """
    env = os.environ if env is None else env
    if not _guarded(engine, env):
        return None
    where = f"{DEFAULT_MANAGED_SETTINGS_PATH} in the agent image"
    text = ""
    try:
        ref = await image()
        where = f"{DEFAULT_MANAGED_SETTINGS_PATH} in image {ref}"
        text = await read(ref, DEFAULT_MANAGED_SETTINGS_PATH)
    except Exception as err:
        first = (str(err).split("\n") or [""])[0][:300]
        where += f" (unreadable: {first})"
    return _block_unless_registered(engine, where, lambda: text)
