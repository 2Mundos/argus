"""Host-prepared dependency ecosystems (dependency-cache spec 3.6).

For each ecosystem a project declares, the supervisor runs the ecosystem's own
tool once — in a credential-free, one-shot prep container from the attempt's
project image, never in the supervisor process — against a copy of the
checked-out workspace. The seed run has network; a second run with
`--network none` must reproduce the install offline from the produced store
before anything is published. The published store is content-keyed by the
lockfile and manifest hashes, the platform, and the image id, inside the
dependency cache's trust scope. Each attempt then receives a private
copy (uv refuses a read-only cache directory; pnpm's store is immutable but
one rule covers both). Never a hardlink: a session could rewrite the shared
file through it.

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
import sys
import threading
import uuid
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from argus_core.runtime import EcosystemRef, tool_commands

from argus_worker.launch_write import DurableWriteOutcome, join_durable_write
from argus_worker.runner import (
    INSTANCE_LABEL,
    LAUNCH_LABEL,
    ContainerRunner,
    DockerCli,
    DockerError,
    LaunchTokenLookup,
    Mount,
)
from argus_worker.workspace.depcache import (
    DepCache,
    DepScope,
    StoreUntrusted,
    read_capped,
)

log = logging.getLogger("argus_worker")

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
    # part of the key: bump when this adapter's seed/probe scripts or key parts change
    schema: int

    @staticmethod
    def _enter_copy(rel_dir: str, name: str) -> str:
        """Both tools write next to the manifests they install: pnpm `node_modules`,
        and a build backend such as setuptools its `*.egg-info` for an editable
        workspace member. The input is mounted read-only, so each run works in a fresh
        copy of it below the output mount (on disk; `/tmp` is a small tmpfs), which is
        never published."""
        work = Path(OUT_DIR) / name
        cwd = work / Path(rel_dir).relative_to(INPUT_DIR)
        return (
            f"set -eu; rm -rf {work}; cp -RP {INPUT_DIR} {work}; "
            # the copy keeps read-only directories, which no later run could remove
            f"chmod -R u+rwX {work}; cd {shlex.quote(str(cwd))}; "
        )

    def seed_script(self, rel_dir: str, tools: list[str]) -> str:
        raise NotImplementedError

    def probe_script(self, rel_dir: str, tools: list[str]) -> str:
        raise NotImplementedError

    def prep_env(self) -> dict[str, str]:
        return {"HOME": "/tmp/argus-home"}  # noqa: S108 - a container tmpfs path

    def session_env(self, store_path: Path) -> dict[str, str]:
        raise NotImplementedError

    def hint(self) -> str:
        """How a session installs from its copy; goes into the task prompt."""
        raise NotImplementedError


# A `uvx` run leaves its environment in the cache, linked to the image's interpreter:
# a link out of the store, which publication refuses. Only the downloads are kept; a
# session builds the environment again from them.
_DROP_TOOL_ENVS = (
    'for cfg in "$UV_CACHE_DIR"/archive-v*/*/pyvenv.cfg; do '
    '[ ! -f "$cfg" ] || rm -rf "${cfg%/pyvenv.cfg}"; done; '
    'rm -rf "$UV_CACHE_DIR"/environments-v*'
)


def _run_tools(tools: list[str], flags: str = "") -> str:
    if not tools:
        return ""
    return "; " + "; ".join((*tool_commands(tools, flags), _DROP_TOOL_ENVS))


@dataclass(frozen=True)
class _UvAdapter(Adapter):
    def seed_script(self, rel_dir: str, tools: list[str]) -> str:
        return (
            self._enter_copy(rel_dir, "work")
            + "uv sync --frozen --all-packages"
            + _run_tools(tools)
        )

    def probe_script(self, rel_dir: str, tools: list[str]) -> str:
        # Another path than the seed's, as a task workspace is: uv keys what it built
        # from a local tree by path, so the probe builds those again from the store.
        return (
            self._enter_copy(rel_dir, "probe") + f"rm -rf {OUT_DIR}/venv; "
            "uv sync --frozen --offline --all-packages; "
            'uv run --frozen --offline python -c "import sys; print(sys.executable)"'
            + _run_tools(tools, "--offline ")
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

    def hint(self) -> str:
        return (
            "run `uv sync --frozen` before tests and linters "
            "(to change a dependency, unset UV_OFFLINE and UV_FROZEN)"
        )


@dataclass(frozen=True)
class _PnpmAdapter(Adapter):
    def seed_script(self, rel_dir: str, tools: list[str]) -> str:
        return (
            self._enter_copy(rel_dir, "work")
            + f"pnpm fetch --store-dir {OUT_DIR}/store"
        )

    def probe_script(self, rel_dir: str, tools: list[str]) -> str:
        # Later pnpm 10 releases register each project that used the store as a link in
        # `store/<version>/projects`. It leads out of the store, to the copy above, so
        # it is dropped; only `pnpm store prune` reads it.
        return self._enter_copy(rel_dir, "work") + (
            f"pnpm install --frozen-lockfile --offline --ignore-scripts "
            f"--store-dir {OUT_DIR}/store; rm -rf {OUT_DIR}/store/*/projects"
        )

    def prep_env(self) -> dict[str, str]:
        return {**super().prep_env(), "npm_config_store_dir": f"{OUT_DIR}/store"}

    def session_env(self, store_path: Path) -> dict[str, str]:
        return {
            "npm_config_store_dir": str(store_path),
            "npm_config_offline": "true",
        }

    def hint(self) -> str:
        return (
            "run `pnpm install --frozen-lockfile` before checks and before "
            "`argus-task deliver`, whose pre-push hook may need `node_modules` "
            "(to change a dependency, set npm_config_offline=false)"
        )


ADAPTERS: dict[str, Adapter] = {
    "uv": _UvAdapter("uv", frozenset({"pyproject.toml"}), "cache", 4),
    "pnpm": _PnpmAdapter("pnpm", frozenset({"package.json", "pnpm-workspace.yaml"}), "store", 3),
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


def dependency_lines(
    preps: Sequence[PreparedEco], failures: Sequence[PrepFailure]
) -> tuple[str, ...]:
    """Trusted prompt lines. A failure's reason stays out: it can quote the output
    of project code."""
    return (
        *(
            f"Argus prepared the dependencies of `{got.ref.lockfile}` for offline "
            f"use: in its directory, {ADAPTERS[got.ref.id].hint()}."
            for got in preps
        ),
        *(
            "Argus also prepared these tools for offline use: "
            + ", ".join(f"`uvx {tool}`" for tool in got.ref.tools)
            + "."
            for got in preps
            if got.ref.tools
        ),
        *(
            f"Argus could not prepare the dependencies of `{failed.ref.lockfile}` "
            "(the reason is in the task's progress notes): installing them may fail "
            "here. Say which checks you could not run."
            for failed in failures
        ),
    )


def failure_note(failures: Sequence[PrepFailure]) -> str:
    return "; ".join(
        f"dependencies not prepared for {f.ref.id} ({f.ref.lockfile}): {f.error}"
        for f in failures
    )[:2000]


class PrepError(RuntimeError):
    pass


PREP_CREATE_TIMEOUT_S = 60
PREP_REMOVE_TIMEOUT_S = 10


@dataclass
class _PrepRun:
    """Whether a prep container of this run may still exist or start: then its
    mounted per-run directory must not be touched."""

    unsettled: bool = False


def _manifest_paths(workspace: Path, names: frozenset[str]) -> list[str]:
    """The manifests, and every linked directory: a manifest may be reached through it."""
    found: list[str] = []
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in _EXCLUDED_DIRS]
        found.extend(
            (Path(root) / name).relative_to(workspace).as_posix()
            for name in (
                *(f for f in files if f in names),
                *(d for d in dirs if (Path(root) / d).is_symlink()),
            )
        )
    return sorted(found)


def _manifest_key(workspace: Path, rel: str) -> list[str | None]:
    """One manifest's part of the key: its path, link text and content. The container
    follows a link within its copy of the workspace, so the file it leads to there is
    hashed; one that leads out is not read (the image id stands for what it finds)."""
    path = workspace / rel
    real = Path(os.path.realpath(path))
    inside = real.is_relative_to(os.path.realpath(workspace))
    data = read_capped(real) if inside else None
    return [
        rel,
        os.readlink(path) if path.is_symlink() else None,
        None if data is None else hashlib.sha256(data).hexdigest(),
    ]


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
    manifests = [
        _manifest_key(workspace, rel)
        for rel in _manifest_paths(workspace, adapter.manifests)
    ]
    doc = {
        "schema": adapter.schema,
        "adapter": eco.id,
        "lockfile": eco.lockfile,
        "lock": hashlib.sha256(lock).hexdigest(),
        "manifests": manifests,
        "platform": scope.platform,
        "image": image_id,
    }
    if eco.tools:  # absent otherwise: preparations without tools keep their keys
        doc["tools"] = sorted(eco.tools)
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


def _ignore_input(_dirpath: str, names: list[str]) -> list[str]:
    """What the prep container never sees: generated trees and secret files. `.env*` is
    meant literally and so covers `.envrc`: direnv files export credentials as a matter
    of course, and neither uv nor pnpm reads them."""
    return [
        name
        for name in names
        if name in _EXCLUDED_DIRS or name == ".npmrc" or name.startswith(".env")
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


class DepPrep:
    """Prepares declared ecosystems into the dependency cache's store and
    hands each attempt a private copy. Reuses the cache's root and quota."""

    def __init__(
        self,
        cache: DepCache,
        docker: DockerCli,
        instance_id: str,
        limits: tuple[str, ...] = (),
    ) -> None:
        # `docker create` resource flags: prep runs project code (build backends)
        self.limits = limits
        self.cache = cache
        self.docker = docker
        self.instance_id = instance_id
        # launch tokens of prep containers this process is running right now; the
        # worker's recovery pass must leave those alone
        self.active_launches: set[str] = set()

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
            except Exception as err:  # whatever a workspace or a tool can provoke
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
        reused = self._published_ok(published, digest, adapter)
        if not reused:
            reused = await self._publish(
                adapter, eco, scope, workspace, image, image_id, digest, published
            )
        attempt_dir = scratch / f"{eco.id}-{digest[:12]}"
        store_rel = self.cache.prep_store_relpath(published, adapter.store_name)
        dest = attempt_dir / adapter.store_name
        try:
            await asyncio.to_thread(self.cache.link_prep_store, store_rel, dest)
        except Exception:
            await self._discard(attempt_dir)  # a partial copy, which nobody else knows
            raise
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

    def _published_ok(self, published: Path, digest: str, adapter: Adapter) -> bool:
        try:
            rel = self.cache._assert_under_store(published)
            if not rel.parts or rel.parts[0] != "preps":
                return False
            self.cache.prep_store_relpath(published, adapter.store_name)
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
        return meta.get("digest") == digest and meta.get("schema") == adapter.schema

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
            if self._published_ok(published, digest, adapter):
                return True
            tmp = base / "tmp"
            self.cache._mkdir_private(tmp)
            work = tmp / f"{digest[:12]}-{uuid.uuid4().hex}"
            self.cache._mkdir_private(work)
            run = _PrepRun()
            try:
                in_dir, out_dir = work / "input", work / "out"
                await asyncio.to_thread(
                    shutil.copytree,
                    workspace,
                    in_dir,
                    symlinks=True,
                    ignore=_ignore_input,
                )
                # Never widened for another uid: a bind mount is entered without
                # passing the private directories above it, so this mode alone keeps a
                # foreign container from leaving files the worker cannot remove.
                self.cache._mkdir_private(out_dir)
                rel_dir = (Path(INPUT_DIR) / eco.lockfile).parent.as_posix()
                await self._run_prep(
                    adapter,
                    image,
                    in_dir,
                    out_dir,
                    digest,
                    adapter.seed_script(rel_dir, eco.tools),
                    offline=False,
                    run=run,
                )
                await self._run_prep(
                    adapter,
                    image,
                    in_dir,
                    out_dir,
                    digest,
                    adapter.probe_script(rel_dir, eco.tools),
                    offline=True,
                    run=run,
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
                    "schema": adapter.schema,
                    "adapter": eco.id,
                    "lockfile": eco.lockfile,
                    "digest": digest,
                    "image_id": image_id,
                }
                (stage / "meta.json").write_text(
                    json.dumps(meta, sort_keys=True) + "\n"
                )
                if self._published_ok(published, digest, adapter):
                    return True
                if await asyncio.to_thread(published.exists):
                    await asyncio.to_thread(self.cache.remove_under_store, published)
                os.rename(stage, published)
                # the ecosystems of a scope share one quota: one evictor at a time
                async with _alocked(self.cache, base.parent):
                    self._evict(base.parent, published)
                return False
            finally:
                if run.unsettled:
                    # a prep container may still exist or start and holds this
                    # directory open: it is left exactly as it is (the durable launch
                    # record keeps scratch and later preps blocked until it is gone)
                    log.warning("prep directory %s kept: container unsettled", work)
                else:
                    await self._discard(work)

    async def _discard(self, path: Path) -> None:
        """Remove a directory of this run; what stays is logged and fails nothing."""
        try:
            await asyncio.to_thread(self.cache.remove_under_store, path)
        except OSError as err:
            log.warning("prep directory %s not removed: %s", path, err)

    def _evict(self, scope_dir: Path, keep: Path) -> None:
        """Hold the scope's preparations, of all ecosystems together, to the quota.
        Least recently published go first. The newest of each ecosystem always stays,
        even over the quota, so two ecosystems cannot evict each other on every
        attempt; `keep` (the one just published) is one of them."""
        self.cache.use_store()
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for eco_dir in (scope_dir / eco for eco in ADAPTERS):
            if not eco_dir.is_dir():
                continue
            published: list[tuple[float, int, Path]] = []
            for child in eco_dir.iterdir():
                if child.name in ("tmp", ".lock") or not child.is_dir():
                    continue
                with contextlib.suppress(OSError):
                    published.append((child.stat().st_mtime, _tree_bytes(child), child))
            total += sum(size for _t, size, _p in published)
            published.sort(key=lambda e: (e[2] == keep, e[0]))
            entries.extend(published[:-1])
        for _mtime, size, path in sorted(entries):
            if total <= self.cache.max_bytes:
                break
            try:
                self.cache.remove_under_store(path)
            except OSError as err:
                log.warning("preparation %s not evicted: %s", path, err)
            else:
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
        run: _PrepRun,
    ) -> None:
        name = f"argus-prep-{digest[:12]}-{uuid.uuid4().hex[:8]}"
        token = uuid.uuid4().hex
        args: list[str] = [
            "--name",
            name,
            "--label",
            f"{INSTANCE_LABEL}={self.instance_id}",
            "--label",
            f"{LAUNCH_LABEL}={token}",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            *self.limits,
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
        remover = ContainerRunner(self.docker, self.instance_id)

        # Durable first: a container that may come to exist is recorded before the
        # daemon is asked, so a crash or a lost client cannot make it invisible.
        self.active_launches.add(token)
        create_issued = False
        cid: str | None = None
        refused = False
        launch_begin_handled = False
        try:
            begin = await self._join_launch_begin(adapter.id, token, remover)
            if begin.cancelled:
                # an unsettled write is settled by `late` once it lands
                launch_begin_handled = True
                if begin.settled and begin.fault is None:
                    await self._abort_launch_before_create(token, run, remover)
                else:
                    run.unsettled = True
                raise asyncio.CancelledError
            run.unsettled = True
            made: tuple[int, str, str] | None = None
            create = asyncio.ensure_future(self.docker.run("create", *args))
            create_issued = True
            try:
                made = await asyncio.wait_for(
                    asyncio.shield(create), PREP_CREATE_TIMEOUT_S
                )
            except (TimeoutError, DockerError, OSError) as err:
                log.warning("prep create did not answer: %r", err)
            except asyncio.CancelledError:
                raise
            finally:
                if not create.done():
                    create.cancel()  # kills and reaps the docker client
                    with contextlib.suppress(BaseException):
                        await create
            if made is not None and made[0] == 0 and made[1].strip():
                cid = await remover.prove_launch_container(
                    made[1].strip(),
                    token,
                    call_timeout_s=PREP_REMOVE_TIMEOUT_S,
                )
                if cid is None:
                    cid = await self._find_by_label(token, remover)
            elif made is not None and "error response from daemon" in made[2].lower():
                # the daemon's own refusal: nothing was or will be created
                await asyncio.to_thread(self.cache.launch_end, self.instance_id, token)
                refused = True
                run.unsettled = False
                raise PrepError(
                    f"{adapter.id} prep container refused: {made[2].strip()[-300:]}"
                )
            else:
                # unknown: look for it by label; absence proves nothing
                cid = await self._find_by_label(token, remover)
                if cid is None:
                    raise PrepError(f"{adapter.id} prep container creation unsettled")
            if cid is None:
                raise PrepError(f"{adapter.id} prep container id unsettled")
            # nothing of the image has run yet: what the daemon recorded must be what
            # was asked for (the store admits no symlink, so each path is its own real
            # path); otherwise the container is removed below, never started
            if not await remover.created_as_validated(
                cid,
                token,
                (
                    Mount(str(in_dir), INPUT_DIR, read_only=True),
                    Mount(str(out_dir), OUT_DIR),
                ),
                call_timeout_s=PREP_REMOVE_TIMEOUT_S,
            ):
                raise PrepError(
                    f"{adapter.id} prep container mounts are not the intended ones"
                )
            try:
                code, _out, err_text = await asyncio.wait_for(
                    self.docker.run("start", "-a", cid, on_stdout=lambda _line: None),
                    PREP_TIMEOUT_S,
                )
            except TimeoutError:
                raise PrepError(
                    f"{adapter.id} preparation timed out after {PREP_TIMEOUT_S}s"
                ) from None
            if code != 0:
                tail = " ".join((err_text or _out).split())[-400:]
                raise PrepError(f"{adapter.id} prep container exited {code}: {tail}")
        except asyncio.CancelledError:
            raise
        finally:
            try:
                if refused:
                    pass  # launch already dropped; mount was never at risk
                elif not create_issued and cid is None and not launch_begin_handled:
                    await self._abort_launch_before_create(token, run, remover)
                elif cid is not None:
                    # whatever happened (exit, timeout, cancellation, error) the
                    # container is removed by its exact id and confirmed gone before
                    # anything that it mounts may be touched — no shield (background
                    # removal is not proof)
                    run.unsettled = True
                    gone = False
                    try:
                        gone = await remover.remove_created(
                            cid, call_timeout_s=PREP_REMOVE_TIMEOUT_S
                        )
                    except asyncio.CancelledError:
                        run.unsettled = True
                        raise
                    except Exception as err:
                        log.warning("prep container %s not removed: %s", cid, err)
                    if gone:
                        await self._drop_launch(token, run)
                    else:
                        run.unsettled = True
                        if sys.exc_info()[0] is None:
                            raise PrepError(
                                f"{adapter.id} prep container not confirmed removed"
                            )
            finally:
                # always hand off: recovery must see the durable record when this
                # process is cancelled mid-removal or mid-launch_end
                self.active_launches.discard(token)

    async def _join_launch_begin(
        self, adapter_id: str, token: str, remover: ContainerRunner
    ) -> DurableWriteOutcome:
        """Durably record a launch; cancellation is joined (bounded) before the outcome
        is returned."""
        finished = threading.Event()
        fault: list[BaseException] = []

        def write() -> None:
            try:
                self.cache.launch_begin(self.instance_id, token)
            except BaseException as exc:
                fault.append(exc)
            finally:
                finished.set()

        writing = asyncio.ensure_future(asyncio.to_thread(write))
        outcome = await join_durable_write(
            writing,
            finished,
            fault,
            # the run is over by then: its directory stays, only the record is dropped
            late=lambda: self._abort_launch_before_create(token, _PrepRun(), remover),
        )
        if outcome.fault and not outcome.cancelled:
            exc = outcome.fault
            if isinstance(exc, OSError):
                raise PrepError(
                    f"{adapter_id} prep not started: launch not recorded"
                ) from exc
            raise exc
        return outcome

    async def _abort_launch_before_create(
        self, token: str, run: _PrepRun, remover: ContainerRunner
    ) -> None:
        """`docker create` was never issued for this token: drop the record only when
        docker confirms nothing carries it. Ambiguity or errors keep the fence."""
        looked = await self._lookup_launch(token, remover)
        if looked.kind != "absent":
            run.unsettled = True
            return
        await self._drop_launch(token, run)

    async def _lookup_launch(
        self, token: str, runner: ContainerRunner
    ) -> LaunchTokenLookup:
        try:
            return await runner.resolve_launch_token(
                token, call_timeout_s=PREP_REMOVE_TIMEOUT_S
            )
        except asyncio.CancelledError:
            raise

    async def _find_by_label(self, token: str, runner: ContainerRunner) -> str | None:
        """The proved container id for this launch token and instance, or None when
        not proved (including confirmed absence and unsettled lookups)."""
        looked = await self._lookup_launch(token, runner)
        if looked.kind == "proved":
            return looked.container_id
        return None

    async def _drop_launch(self, token: str, run: _PrepRun) -> None:
        try:
            await asyncio.to_thread(self.cache.launch_end, self.instance_id, token)
        except asyncio.CancelledError:
            run.unsettled = True
            raise
        except OSError as err:
            log.warning("prep launch record %s stays: %s", token, err)
            run.unsettled = True  # the record blocks scratch; keep the directory too
            return
        run.unsettled = False
