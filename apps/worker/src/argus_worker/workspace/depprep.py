"""Host-prepared dependency ecosystems (dependency-cache spec 3.6).

For each ecosystem a project declares, the supervisor runs the ecosystem's own
tool once — in a credential-free, one-shot prep container from the attempt's
project image, never in the supervisor process — against a copy of the
checked-out workspace. The seed run has network; a second run with
`--network none` must reproduce the install offline from the produced store
before anything is published. The published store is content-keyed by the
lockfile and manifest hashes, the platform, and the image id, inside the
dependency cache's trust scope. Each attempt then receives a private
hardlinked copy (uv refuses a read-only cache directory; pnpm's store is
immutable but the copy keeps one rule for both).

The supervisor itself never downloads and never holds a registry credential:
a private index therefore misses in prep and surfaces as a prep failure.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shlex
import shutil
import stat
import uuid
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from argus_core.runtime import EcosystemRef

from argus_worker.runner import DockerCli
from argus_worker.workspace.depcache import (
    DepCache,
    DepScope,
    StoreUntrusted,
    read_capped,
)

log = logging.getLogger("argus_worker")

SCHEMA = 1  # bump when an adapter's seed/probe scripts or key parts change
PREP_CONTAINER_UID = (
    1000  # session task images expect this uid on bind-mounted prep trees
)
PREP_TIMEOUT_S = 1800


def prep_identity() -> tuple[int, int]:
    """The uid:gid the prep container runs as: the worker's own, so everything it
    writes is owned by the worker (the private per-run directories stay 0700 and the
    output can be validated, renamed and removed with no widened permissions). A root
    worker keeps the historical unprivileged `PREP_CONTAINER_UID`; the per-run
    directories are then not reachable by it, which is why root is not a supported
    way to run dependency preparation."""
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        return PREP_CONTAINER_UID, PREP_CONTAINER_UID
    return uid, gid


INPUT_DIR = "/prep/input"
OUT_DIR = "/prep/out"
_EXCLUDED_DIRS = {
    ".git", ".venv", "node_modules", "__pycache__", ".ruff_cache",
    ".pytest_cache", ".mypy_cache", ".tox", "target", ".turbo",
}  # fmt: skip


@dataclass(frozen=True)
class Adapter:
    """One approved ecosystem: how to seed its store, how to prove the store
    complete offline, and which env points a session at its private copy."""

    id: str
    manifests: frozenset[str]
    store_name: str  # directory under the published prep and the prep container /out

    def seed_script(self, rel_dir: str) -> str:
        raise NotImplementedError

    def probe_script(self, rel_dir: str) -> str:
        raise NotImplementedError

    def prep_env(self) -> dict[str, str]:
        return {"HOME": "/tmp/argus-home"}  # noqa: S108 - a container tmpfs path

    def session_env(self, store_path: Path) -> dict[str, str]:
        raise NotImplementedError


@dataclass(frozen=True)
class _UvAdapter(Adapter):
    def seed_script(self, rel_dir: str) -> str:
        return f"set -eu; cd {shlex.quote(rel_dir)}; uv sync --frozen --all-packages"

    def probe_script(self, rel_dir: str) -> str:
        return (
            f"set -eu; cd {shlex.quote(rel_dir)}; rm -rf {OUT_DIR}/venv; "
            "uv sync --frozen --offline --all-packages; "
            'uv run --frozen --offline python -c "import sys; print(sys.executable)"'
        )

    def prep_env(self) -> dict[str, str]:
        return {
            **super().prep_env(),
            "UV_CACHE_DIR": f"{OUT_DIR}/cache",
            "UV_PROJECT_ENVIRONMENT": f"{OUT_DIR}/venv",
            "UV_PYTHON_DOWNLOADS": "never",
        }

    def session_env(self, store_path: Path) -> dict[str, str]:
        return {
            "UV_CACHE_DIR": str(store_path),
            "UV_OFFLINE": "1",
            "UV_FROZEN": "true",
        }


@dataclass(frozen=True)
class _PnpmAdapter(Adapter):
    def seed_script(self, rel_dir: str) -> str:
        return (
            f"set -eu; cd {shlex.quote(rel_dir)}; "
            f"pnpm fetch --store-dir {OUT_DIR}/store"
        )

    def probe_script(self, rel_dir: str) -> str:
        return (
            f"set -eu; cd {shlex.quote(rel_dir)}; "
            f"pnpm install --frozen-lockfile --offline --ignore-scripts "
            f"--store-dir {OUT_DIR}/store"
        )

    def prep_env(self) -> dict[str, str]:
        return {**super().prep_env(), "npm_config_store_dir": f"{OUT_DIR}/store"}

    def session_env(self, store_path: Path) -> dict[str, str]:
        return {
            "npm_config_store_dir": str(store_path),
            "npm_config_offline": "true",
        }


ADAPTERS: dict[str, Adapter] = {
    "uv": _UvAdapter("uv", frozenset({"pyproject.toml"}), "cache"),
    "pnpm": _PnpmAdapter("pnpm", frozenset({"package.json", "pnpm-workspace.yaml"}), "store"),
}  # fmt: skip


@dataclass(frozen=True)
class PreparedEco:
    """One attempt's private copy of a published preparation."""

    ref: EcosystemRef
    attempt_dir: Path  # mounted read-write at this same path in the session
    published: Path  # the shared, never-mounted preparation directory
    env: dict[str, str]
    reused: bool = False


@dataclass(frozen=True)
class PrepFailure:
    ref: EcosystemRef
    error: str

    @property
    def required(self) -> bool:
        return self.ref.required


@dataclass
class PrepOutcome:
    prepared: list[PreparedEco]
    failures: list[PrepFailure]


class PrepError(RuntimeError):
    pass


def _manifest_paths(workspace: Path, names: frozenset[str]) -> list[str]:
    found: list[str] = []
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in _EXCLUDED_DIRS]
        found.extend(
            (Path(root) / name).relative_to(workspace).as_posix()
            for name in files
            if name in names
        )
    return sorted(found)


def prep_digest(
    workspace: Path, eco: EcosystemRef, scope: DepScope, image_id: str
) -> str | None:
    """The key of one preparation, or None when its lockfile is unreadable.
    Hashes the lockfile and every manifest of the ecosystem in the workspace,
    plus the platform and the image that will run the tools."""
    adapter = ADAPTERS.get(eco.id)
    if adapter is None:
        return None
    lock = read_capped(workspace / eco.lockfile)
    if lock is None:
        return None
    manifests: list[list[str]] = []
    for rel in _manifest_paths(workspace, adapter.manifests):
        data = read_capped(workspace / rel)
        if data is not None:
            manifests.append([rel, hashlib.sha256(data).hexdigest()])
    doc = {
        "schema": SCHEMA,
        "adapter": eco.id,
        "lockfile": eco.lockfile,
        "lock": hashlib.sha256(lock).hexdigest(),
        "manifests": manifests,
        "platform": scope.platform,
        "image": image_id,
    }
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


def _ignore_input(_dirpath: str, names: list[str]) -> list[str]:
    """What the prep container never sees: generated trees and secret files."""
    return [
        name
        for name in names
        if name in _EXCLUDED_DIRS
        or name in (".env", ".npmrc")
        or name.startswith(".env.")
    ]


def _tree_bytes(top: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(top):
        for name in files:
            with contextlib.suppress(OSError):
                info = os.lstat(Path(root) / name)
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
    return total


@asynccontextmanager
async def _alocked(cache: DepCache, base: Path):
    fd = await asyncio.to_thread(_acquire, cache, base)
    try:
        yield
    finally:
        await asyncio.to_thread(os.close, fd)


def _acquire(cache: DepCache, base: Path) -> int:
    return cache.open_directory_lock(base)


def _make_prep_out_dir(out_dir: Path, *, widen: bool = True) -> None:
    """Create the prep container's output dir, immune to the umask.

    `mkdir(mode=0o777)` is masked by the umask, so a prep container running as a uid
    other than the worker's could not write. With `widen` only this freshly created
    directory is widened, through its own fd; it sits in a private per-run directory
    and is never published (only the store the container produced is moved out of
    it). A container running as the worker's own uid needs no widening (`widen` off)
    and the directory stays 0700.
    """
    os.mkdir(out_dir, 0o700)
    fd = os.open(out_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid():
            raise PrepError("the prep output directory is not owned by the worker")
        if widen:
            os.fchmod(fd, 0o777)
    finally:
        os.close(fd)


class DepPrep:
    """Prepares declared ecosystems into the dependency cache's store and
    hands each attempt a private copy. Reuses the cache's root and quota."""

    def __init__(self, cache: DepCache, docker: DockerCli) -> None:
        self.cache = cache
        self.docker = docker

    def published_dir(self, scope: DepScope, eco_id: str, digest: str) -> Path:
        return self.cache.prep_dir(scope, eco_id, digest)

    async def prepare(
        self,
        *,
        scope: DepScope,
        workspace: Path,
        image: str,
        image_id: str,
        ecosystems: Sequence[EcosystemRef],
        scratch: Path,
    ) -> PrepOutcome:
        outcome = PrepOutcome(prepared=[], failures=[])
        try:
            self.cache.assert_scratch(scratch)
        except StoreUntrusted as err:
            msg = str(err)[:400]
            outcome.failures.extend(PrepFailure(eco, msg) for eco in ecosystems)
            return outcome
        for eco in ecosystems:
            try:
                got = await self._prepare_one(
                    eco,
                    scope=scope,
                    workspace=workspace,
                    image=image,
                    image_id=image_id,
                    scratch=scratch,
                )
                outcome.prepared.append(got)
            except (PrepError, OSError) as err:
                outcome.failures.append(PrepFailure(eco, str(err)[:400]))
                log.warning("dependency prep failed for %s: %s", eco.id, err)
        return outcome

    async def _prepare_one(
        self,
        eco: EcosystemRef,
        *,
        scope: DepScope,
        workspace: Path,
        image: str,
        image_id: str,
        scratch: Path,
    ) -> PreparedEco:
        adapter = ADAPTERS.get(eco.id)
        if adapter is None:
            raise PrepError(f"unknown ecosystem adapter {eco.id!r}")
        digest = await asyncio.to_thread(prep_digest, workspace, eco, scope, image_id)
        if digest is None:
            raise PrepError(
                f"lockfile {eco.lockfile} is missing or unreadable in the workspace"
            )
        published = self.published_dir(scope, eco.id, digest)
        reused = self._published_ok(published, digest, adapter.store_name)
        if not reused:
            reused = await self._publish(
                adapter, eco, scope, workspace, image, image_id, digest, published
            )
        attempt_dir = scratch / f"{eco.id}-{digest[:12]}"
        store_rel = self.cache.prep_store_relpath(published, adapter.store_name)
        dest = attempt_dir / adapter.store_name
        await asyncio.to_thread(self.cache.link_prep_store, store_rel, dest)
        log.info(
            "dependency prep: %s %s (%s) %s",
            eco.id,
            digest[:12],
            eco.lockfile,
            "reused" if reused else "prepared",
        )
        return PreparedEco(
            ref=eco,
            attempt_dir=attempt_dir,
            published=published,
            env=adapter.session_env(attempt_dir / adapter.store_name),
            reused=reused,
        )

    def _published_ok(self, published: Path, digest: str, store_name: str) -> bool:
        try:
            rel = self.cache._assert_under_store(published)
            if not rel.parts or rel.parts[0] != "preps":
                return False
            self.cache.prep_store_relpath(published, store_name)
        except StoreUntrusted:
            raise
        except OSError:
            return False
        try:
            meta = self.cache.read_json_under_store(
                published / "meta.json", what="prep metadata"
            )
        except (OSError, StoreUntrusted):
            return False
        return meta.get("digest") == digest and meta.get("schema") == SCHEMA

    async def _publish(
        self,
        adapter: Adapter,
        eco: EcosystemRef,
        scope: DepScope,
        workspace: Path,
        image: str,
        image_id: str,
        digest: str,
        published: Path,
    ) -> bool:
        """Seed and probe under the per-scope lock, then rename into place.
        Returns True when a concurrent preparation published first."""
        base = published.parent
        async with _alocked(self.cache, base):
            if self._published_ok(published, digest, adapter.store_name):
                return True
            tmp = base / "tmp"
            self.cache._mkdir_private(tmp)
            work = tmp / f"{digest[:12]}-{uuid.uuid4().hex}"
            self.cache._mkdir_private(work)
            try:
                in_dir, out_dir = work / "input", work / "out"
                await asyncio.to_thread(
                    shutil.copytree,
                    workspace,
                    in_dir,
                    symlinks=True,
                    ignore=_ignore_input,
                )
                _make_prep_out_dir(out_dir, widen=prep_identity()[0] != os.getuid())
                rel_dir = (Path(INPUT_DIR) / eco.lockfile).parent.as_posix()
                await self._run_prep(
                    adapter,
                    image,
                    in_dir,
                    out_dir,
                    digest,
                    adapter.seed_script(rel_dir),
                    offline=False,
                )
                await self._run_prep(
                    adapter,
                    image,
                    in_dir,
                    out_dir,
                    digest,
                    adapter.probe_script(rel_dir),
                    offline=True,
                )
                store_src = out_dir / adapter.store_name
                try:
                    await asyncio.to_thread(
                        self.cache.verify_prep_output_store, store_src
                    )
                except StoreUntrusted as err:
                    raise PrepError(
                        f"{eco.id} prep produced an untrusted {adapter.store_name} store"
                    ) from err
                stage = work / "stage"
                self.cache._mkdir_private(stage)
                os.rename(store_src, stage / adapter.store_name)
                meta = {
                    "schema": SCHEMA,
                    "adapter": eco.id,
                    "lockfile": eco.lockfile,
                    "digest": digest,
                    "image_id": image_id,
                }
                (stage / "meta.json").write_text(
                    json.dumps(meta, sort_keys=True) + "\n"
                )
                if self._published_ok(published, digest, adapter.store_name):
                    return True
                if await asyncio.to_thread(published.exists):
                    await asyncio.to_thread(self.cache.remove_under_store, published)
                os.rename(stage, published)
                self._evict(base, published)
                return False
            finally:
                await asyncio.to_thread(self.cache.remove_under_store, work)

    def _evict(self, base: Path, keep: Path) -> None:
        """Least recently published preparations go first; `keep` (the one just
        published) always stays, even when it alone exceeds the quota."""
        self.cache.use_store()
        entries: list[tuple[float, int, Path]] = []
        for child in base.iterdir():
            if child == keep or child.name in ("tmp", ".lock") or not child.is_dir():
                continue
            with contextlib.suppress(OSError):
                entries.append((child.stat().st_mtime, _tree_bytes(child), child))
        total = _tree_bytes(keep) + sum(size for _t, size, _p in entries)
        for _mtime, size, path in sorted(entries):
            if total <= self.cache.max_bytes:
                break
            with contextlib.suppress(OSError):
                self.cache.remove_under_store(path)
            total -= size

    async def _run_prep(
        self,
        adapter: Adapter,
        image: str,
        in_dir: Path,
        out_dir: Path,
        digest: str,
        script: str,
        *,
        offline: bool,
    ) -> None:
        name = f"argus-prep-{digest[:12]}-{uuid.uuid4().hex[:8]}"
        args: list[str] = [
            "run",
            "--rm",
            "--name",
            name,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "{}:{}".format(*prep_identity()),
            "--tmpfs",
            "/tmp:rw,nosuid,size=1g",  # noqa: S108 - a container tmpfs path
        ]
        if offline:
            args += ["--network", "none"]
        args += [
            "-v",
            f"{in_dir}:{INPUT_DIR}:ro",
            "-v",
            f"{out_dir}:{OUT_DIR}",
        ]
        for key, value in sorted(adapter.prep_env().items()):
            args += ["-e", f"{key}={value}"]
        args += [image, "sh", "-c", script]

        async def run() -> tuple[int, str, str]:
            return await self.docker.run(*args, on_stdout=lambda _line: None)

        try:
            code, _out, err = await asyncio.wait_for(run(), PREP_TIMEOUT_S)
        except TimeoutError:
            raise PrepError(
                f"{adapter.id} preparation timed out after {PREP_TIMEOUT_S}s"
            ) from None
        if code != 0:
            tail = " ".join((err or _out).split())[-400:]
            raise PrepError(f"{adapter.id} prep container exited {code}: {tail}")
