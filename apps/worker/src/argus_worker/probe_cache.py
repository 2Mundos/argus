"""Outcomes of the capability probes, kept on disk (native-worker 3.14).

Every worker of this host shares one file. A pass holds until something the probe depends
on changes; a failure is forgotten after an hour, so a repaired host needs no cleanup."""

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import time
from collections.abc import AsyncGenerator
from dataclasses import asdict, replace
from pathlib import Path
from typing import TextIO

from argus_worker import __version__
from argus_worker.runner import ContainerSpec

log = logging.getLogger("argus_worker")

FAILURE_TTL_S = 3600.0
LOCK_WAIT_S = 180.0  # another worker's probes; after that this one runs its own
MAX_ENTRIES = 64
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def fingerprint(spec: ContainerSpec, image_id: str) -> str:
    """Everything that can change a probe's answer: the image, the container profile, the
    whole command (probe script, CLI arguments, bridge source), this version and the boot."""
    seccomp = spec.seccomp_profile.read_bytes() if spec.seccomp_profile else b""
    boot = _BOOT_ID.read_text().strip() if _BOOT_ID.exists() else ""
    fields = asdict(replace(spec, name="", instance_id="", seccomp_profile=None))
    parts = [image_id, hashlib.sha256(seccomp).hexdigest(), boot, __version__, fields]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


class ProbeCache:
    """`known[key]` is why the probe failed, or None when it passed."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._entries: dict[str, tuple[str | None, float]] = {}

    def _load(self) -> None:
        now = time.time()
        try:
            saved = json.loads(self.path.read_text())
            entries = {k: (e["why"], float(e["at"])) for k, e in saved.items()}
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            log.warning("probe cache ignored: %s", exc)
            return
        self._entries = {
            k: (why, at)
            for k, (why, at) in entries.items()
            if why is None or 0 <= now - at < FAILURE_TTL_S
        }

    def __contains__(self, key: str) -> bool:
        return key in self._entries

    def __getitem__(self, key: str) -> str | None:
        return self._entries[key][0]

    def __setitem__(self, key: str, why: str | None) -> None:
        self._entries[key] = (why, time.time())

    def _save(self) -> None:
        newest = sorted(self._entries.items(), key=lambda e: e[1][1])[-MAX_ENTRIES:]
        text = json.dumps({k: {"why": why, "at": at} for k, (why, at) in newest})
        part = self.path.with_name(f"{self.path.name}.{os.getpid()}.part")
        part.write_text(text)
        part.chmod(0o600)
        part.replace(self.path)

    @contextlib.asynccontextmanager
    async def locked(self) -> AsyncGenerator[None]:
        """Load, let the caller fill in what is missing, save. Workers that start together
        take turns, so the first one probes and the others read. A cache that cannot be
        opened only costs the probes."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock = self.path.with_suffix(".lock").open("w")
        except OSError as exc:
            log.warning("probe cache not used: %s", exc)
            yield
            return
        with lock:
            await self._acquire(lock)
            self._load()
            yield
            try:
                self._save()
            except OSError as exc:
                log.warning("probe cache not saved: %s", exc)

    async def _acquire(self, lock: TextIO) -> None:
        deadline = time.monotonic() + LOCK_WAIT_S
        while time.monotonic() < deadline:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                await asyncio.sleep(0.5)
            else:
                return
        log.warning("probe cache is busy; probing without waiting")
