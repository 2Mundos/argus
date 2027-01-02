"""Host-prepared dependency ecosystems (dependency-cache spec 3.6): the prep
container runs the tools, the published store is reused per lockfile digest,
and each attempt gets a private copy. Docker is faked; the real offline
uv/pnpm behavior is covered by the opt-in Docker test at the bottom."""

import asyncio
import contextlib
import errno
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from functools import partial, partialmethod
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from argus_core.runtime import EcosystemRef
from argus_worker import cli, launch_write
from argus_worker import runner as runner_mod
from argus_worker.runner import ContainerRunner, LaunchTokenLookup, SubprocessDocker
from argus_worker.sessions.paired import NativeSessionFactory
from argus_worker.workspace import depprep
from argus_worker.workspace.depcache import DepCache, DepScope, store_from_env
from argus_worker.workspace.depprep import DepPrep
from test_depcache import dig, make_wheel
from worker_support import StubDocker, make_settings


class FakePrepDocker(StubDocker):
    """A daemon for prep containers: `create` makes one, `start -a` runs it (fills
    the out mount's store), `rm` removes it."""

    def __init__(
        self,
        *,
        fail: bool = False,
        payload: bytes = b"x" * 100,
        symlink_into: Path | None = None,
    ) -> None:
        super().__init__()
        self.fail = fail
        self.payload = payload
        self.symlink_into = symlink_into
        self.pending: dict[str, tuple[str, ...]] = {}

    async def run(
        self,
        *args: str,
        stdin: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        if args[0] == "create" and any(a.endswith(":/prep/out") for a in args):
            code, out, err = await super().run(*args)
            self.pending[out.strip()] = args
            return code, out, err
        if args[0] == "start" and args[-1] in self.pending:
            self.calls.append(args)
            return self._play(self.pending[args[-1]])
        return await super().run(*args)

    def _play(self, args: tuple[str, ...]) -> tuple[int, str, str]:
        if self.fail:
            return 3, "", "index unreachable"
        mounts = {
            args[i + 1].split(":")[1]: Path(args[i + 1].split(":")[0])
            for i, a in enumerate(args)
            if a == "-v"
        }
        script = args[-1]
        store = mounts["/prep/out"] / ("cache" if "uv" in script else "store")
        store.mkdir(parents=True, exist_ok=True)
        (store / "marker").write_bytes(self.payload)
        # older uv releases link a wheel to its archive by the path they see
        (store / "wheel").unlink(missing_ok=True)
        (store / "wheel").symlink_to(f"/prep/out/{store.name}/marker")
        bin_dir = store / "bin"
        bin_dir.mkdir(exist_ok=True)
        tool = bin_dir / "fixture-tool"
        tool.write_text("#!/bin/sh\nprintf prep-exec-ok\n")
        os.chmod(tool, 0o755)
        if self.symlink_into is not None:
            (store / "hostile").symlink_to(self.symlink_into)
        return 0, "", ""

    def prep_calls(self) -> list[tuple[str, ...]]:
        return [
            c
            for c in self.calls
            if c[0] == "create" and any(a.endswith(":/prep/out") for a in c)
        ]


def _uv_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nrequires-python = ">=3.12"\n'
    )
    (ws / "uv.lock").write_text('version = 1\nrequires-python = ">=3.12"\n')
    return ws


def _prep_scratch(cache: DepCache, name: str, instance: str = "inst-1") -> Path:
    return cache.root / "scratch" / instance / name


def _prep(
    tmp_path: Path, docker: FakePrepDocker, *, max_bytes: int | None = None
) -> tuple[DepPrep, DepCache]:
    cache = (
        DepCache(tmp_path / "store")
        if max_bytes is None
        else DepCache(tmp_path / "store", max_bytes=max_bytes)
    )
    return DepPrep(cache, docker, "inst-1"), cache


async def _prepare(
    prep: DepPrep,
    tmp_path: Path,
    ws: Path,
    *,
    scope: DepScope | None = None,
    ecosystems: list[EcosystemRef] | None = None,
    scratch: Path | None = None,
):
    return await prep.prepare(
        scope=scope or DepScope("demo", "orchestrator"),
        workspace=ws,
        image="agent:test",
        image_id="sha256:" + "a" * 64,
        ecosystems=ecosystems or [EcosystemRef(id="uv", lockfile="uv.lock")],
        scratch=scratch or _prep_scratch(prep.cache, "attempt"),
    )


async def test_uv_prep_publishes_once_then_reuses(tmp_path: Path) -> None:
    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    ws = _uv_workspace(tmp_path)

    first = await _prepare(prep, tmp_path, ws)
    assert first.failures == [] and len(first.prepared) == 1
    got = first.prepared[0]
    assert got.env["UV_OFFLINE"] == "1" and got.env["UV_FROZEN"] == "true"
    assert got.env["UV_CACHE_DIR"].endswith("/cache")
    assert (got.attempt_dir / "cache" / "marker").exists()
    # the published link keeps the container's path; the attempt's leads into its copy
    link = Path("cache") / "wheel"
    assert os.readlink(got.published / link) == "/prep/out/cache/marker"
    assert os.readlink(got.attempt_dir / link) == "marker"
    assert _unusable_by_worker(cache.root) == []
    assert (got.published / "cache" / "marker").exists()
    assert got.attempt_dir != got.published  # the attempt never shares the store
    runs = len(docker.prep_calls())
    assert runs == 2  # seed online, then probe with --network none

    second = await _prepare(
        prep, tmp_path, ws, scratch=_prep_scratch(cache, "attempt2")
    )
    assert second.prepared[0].reused
    assert len(docker.prep_calls()) == runs  # no new prep container
    assert cache.root.is_dir()


async def test_prep_key_changes_with_manifests_and_scope(tmp_path: Path) -> None:
    docker = FakePrepDocker()
    prep, _ = _prep(tmp_path, docker)
    ws = _uv_workspace(tmp_path)
    await _prepare(prep, tmp_path, ws)
    runs = len(docker.prep_calls())

    (ws / "pyproject.toml").write_text(
        '[project]\nname = "y"\nrequires-python = ">=3.12"\n'
    )
    await _prepare(prep, tmp_path, ws, scratch=_prep_scratch(prep.cache, "s2"))
    assert len(docker.prep_calls()) > runs  # a changed manifest is a new key

    runs = len(docker.prep_calls())
    await _prepare(
        prep,
        tmp_path,
        ws,
        scope=DepScope("other", "orchestrator"),
        scratch=_prep_scratch(prep.cache, "s3"),
    )
    assert len(docker.prep_calls()) > runs  # scopes never share a preparation


@pytest.mark.parametrize("linked", ["manifest", "directory"])
async def test_a_symlinked_manifest_counts_in_the_prep_key(
    tmp_path: Path, linked: str
) -> None:
    ws = _uv_workspace(tmp_path)
    for name in ("one", "two"):
        (ws / name).mkdir()
        (ws / name / "project.txt").write_text(name)
    link, manifest = ws / "pkg" / "pyproject.toml", ws / "one" / "project.txt"
    if linked == "manifest":
        link.parent.mkdir()
        targets = ["../one/project.txt", "../two/project.txt"]
    else:
        link, targets = ws / "pkg", ["one", "two"]
        manifest = manifest.rename(ws / "one" / "pyproject.toml")
    link.symlink_to(targets[0])
    outside = tmp_path / "outside.toml"
    outside.write_text("1")
    (ws / "one" / "pyproject.toml").unlink(missing_ok=linked == "manifest")
    if linked == "manifest":
        (ws / "one" / "pyproject.toml").symlink_to(outside)
    else:
        manifest.write_text("one")

    def key() -> str | None:
        eco = EcosystemRef(id="uv", lockfile="uv.lock")
        return depprep.prep_digest(ws, eco, DepScope("demo", "worker"), "image")

    first = key()
    outside.write_text("2")  # the container never sees it: neither read nor counted
    assert key() == first
    manifest.write_text("changed")
    second = key()
    assert second != first
    link.unlink()
    link.symlink_to(targets[1])
    assert key() not in (first, second)


async def test_required_failure_fails_and_optional_failure_is_recorded(
    tmp_path: Path,
) -> None:
    ws = _uv_workspace(tmp_path)
    prep, _ = _prep(tmp_path, FakePrepDocker(fail=True))
    required = await _prepare(prep, tmp_path, ws)
    assert required.prepared == []
    assert required.failures[0].ref.id == "uv" and required.failures[0].required
    assert "index unreachable" in required.failures[0].error

    optional = await _prepare(
        prep,
        tmp_path,
        ws,
        ecosystems=[EcosystemRef(id="uv", lockfile="uv.lock", required=False)],
        scratch=_prep_scratch(prep.cache, "s2"),
    )
    assert optional.prepared == [] and not optional.failures[0].required


async def test_missing_lockfile_is_a_prep_failure(tmp_path: Path) -> None:
    prep, _ = _prep(tmp_path, FakePrepDocker())
    ws = tmp_path / "empty"
    ws.mkdir()
    outcome = await _prepare(prep, tmp_path, ws)
    assert outcome.prepared == [] and outcome.failures[0].required
    assert "uv.lock" in outcome.failures[0].error


async def test_pnpm_adapter_points_the_store_offline(tmp_path: Path) -> None:
    docker = FakePrepDocker()
    prep, _ = _prep(tmp_path, docker)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "package.json").write_text('{\n"name": "x",\n"version": "1.0.0"\n}\n')
    (ws / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    outcome = await _prepare(
        prep,
        tmp_path,
        ws,
        ecosystems=[EcosystemRef(id="pnpm", lockfile="pnpm-lock.yaml")],
    )
    assert outcome.failures == []
    env = outcome.prepared[0].env
    assert env["npm_config_offline"] == "true"
    assert env["npm_config_store_dir"].endswith("/store")
    scripts = " ".join(c[-1] for c in docker.prep_calls())
    assert "pnpm fetch --store-dir /prep/out/store" in scripts
    assert "pnpm install --frozen-lockfile --offline" in scripts


class ScriptPrepDocker(FakePrepDocker):
    """Runs the prep scripts for real, against the host paths of the mounts."""

    def _play(self, args: tuple[str, ...]) -> tuple[int, str, str]:
        script = args[-1]
        for mount in (args[i + 1] for i, a in enumerate(args) if a == "-v"):
            source, target = mount.removesuffix(":ro").split(":")
            script = script.replace(target, source)
        done = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        return done.returncode, done.stdout, done.stderr


@pytest.mark.parametrize("lock_dir", ["", "web app"])
async def test_pnpm_prep_works_from_a_read_only_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_dir: str
) -> None:
    """pnpm writes `node_modules` next to the lockfile, and since 10.x also registers
    the project in the store with a link that leads out of it. The stand-in does both,
    failing as pnpm does when it runs in the input, which the container mounts
    read-only. Neither may fail the preparation or reach the published store."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pnpm = bin_dir / "pnpm"
    pnpm.write_text(
        "#!/bin/sh\nset -eu\n"
        'for last; do :; done; store="$last/v10"\n'
        "test -f pnpm-lock.yaml\n"
        'case "$PWD/" in */input/*) echo EACCES >&2; exit 243 ;; esac\n'
        "mkdir node_modules\n"
        'mkdir -p "$store/files" "$store/projects"\n'
        'echo x > "$store/files/blob"\n'
        'ln -sfn "$PWD" "$store/projects/$1"\n'
    )
    pnpm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    prep, _ = _prep(tmp_path, ScriptPrepDocker())
    ws = tmp_path / "ws"
    (ws / lock_dir).mkdir(parents=True)
    (ws / lock_dir / "package.json").write_text('{"name": "x"}')
    (ws / lock_dir / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (ws / "generated").mkdir()
    (ws / "generated" / "f").write_text("x")
    (ws / "generated").chmod(0o555)  # its copy goes with the work directory
    lockfile = (Path(lock_dir) / "pnpm-lock.yaml").as_posix()
    outcome = await _prepare(
        prep, tmp_path, ws, ecosystems=[EcosystemRef(id="pnpm", lockfile=lockfile)]
    )
    assert outcome.failures == []
    store = outcome.prepared[0].published / "store" / "v10"
    assert [p.name for p in store.iterdir()] == ["files"]
    assert not (ws / lock_dir / "node_modules").exists()


async def test_prep_input_excludes_secret_files_and_generated_trees(
    tmp_path: Path,
) -> None:
    seen: set[str] = set()

    class InputDocker(FakePrepDocker):
        def _play(self, args: tuple[str, ...]) -> tuple[int, str, str]:
            source = next(a for a in args if a.endswith(":/prep/input:ro"))
            top = Path(source.split(":")[0])
            seen.update(p.relative_to(top).as_posix() for p in top.rglob("*"))
            return super()._play(args)

    prep, _ = _prep(tmp_path, InputDocker())
    ws = _uv_workspace(tmp_path)
    (ws / "pkg" / "node_modules").mkdir(parents=True)
    for name in (
        ".env", ".env.local", ".env-prod", ".env_prod", ".envrc", ".npmrc",
        "environment.py",
    ):  # fmt: skip
        (ws / name).write_text("SECRET=1\n")
        (ws / "pkg" / name).write_text("SECRET=1\n")
    assert (await _prepare(prep, tmp_path, ws)).failures == []
    assert seen == {
        "pyproject.toml", "uv.lock", "environment.py", "pkg", "pkg/environment.py",
    }  # fmt: skip


async def test_prep_container_is_credential_free_and_isolated(tmp_path: Path) -> None:
    docker = FakePrepDocker()
    prep, _ = _prep(tmp_path, docker)
    await _prepare(prep, tmp_path, _uv_workspace(tmp_path))
    for call in docker.prep_calls():
        flat = " ".join(call)
        assert "--read-only" in flat and "no-new-privileges" in flat
        assert f"{os.getuid()}:{os.getgid()}" in flat  # the worker's own identity
        for secret in ("TOKEN", "Bearer", "PROXY", "Authorization"):
            assert secret not in flat
        mount_args = [call[i + 1] for i, a in enumerate(call) if a == "-v"]
        assert any(m.endswith(":/prep/input:ro") for m in mount_args)
        assert any(m.endswith(":/prep/out") for m in mount_args)
    assert any(
        call[i + 1] == "none"
        for call in docker.prep_calls()
        for i, a in enumerate(call)
        if a == "--network"
    )  # the probe runs offline
    seeds = [c for c in docker.prep_calls() if "--network" not in c]
    assert seeds and "uv sync --frozen --all-packages" in seeds[0][-1]


async def test_an_incomplete_published_dir_is_reprepared(tmp_path: Path) -> None:
    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    ws = _uv_workspace(tmp_path)
    await _prepare(prep, tmp_path, ws)
    published = next(d for d in cache.root.glob("preps/*/*/*") if len(d.name) == 64)
    (published / "meta.json").unlink()  # a crash between store and publish
    runs = len(docker.prep_calls())
    await _prepare(prep, tmp_path, ws, scratch=_prep_scratch(cache, "s2"))
    assert len(docker.prep_calls()) > runs
    meta = json.loads((published / "meta.json").read_text())
    assert meta["adapter"] == "uv" and len(meta["digest"]) == 64


def _local_prep_image() -> str:
    """The prep test image, or skip: these tests never pull it."""
    image = os.environ.get(
        "ARGUS_DEPPREP_TEST_IMAGE", "ghcr.io/astral-sh/uv:python3.12-bookworm"
    )
    if shutil.which("docker") is None or (
        subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, check=False
        ).returncode
        != 0
    ):
        pytest.skip(reason="docker or the prep test image is not available")
    return image


class _ForeignUidDocker(FakePrepDocker):
    """A prep container whose uid is not the worker's. The bind mount puts it straight
    into the output directory, past the private directories above, so only that
    directory's own mode stops it. What it writes is not the worker's to remove; a
    directory without the write bit stands in for the other owner."""

    def _play(self, args: tuple[str, ...]) -> tuple[int, str, str]:
        out = next(Path(a.split(":")[0]) for a in args if a.endswith(":/prep/out"))
        if out.stat().st_mode & 0o003 != 0o003:
            return 2, "", "Permission denied (os error 13)"
        if (out / "cache").exists():  # the probe, after the seed
            (out / "cache").chmod(0o755)
        result = super()._play(args)
        (out / "cache").chmod(0o555)
        return result


async def test_a_foreign_prep_uid_cannot_write_and_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prep, cache = _prep(tmp_path, _ForeignUidDocker())
    ws = _uv_workspace(tmp_path)
    monkeypatch.setattr(depprep, "prep_identity", lambda: (os.getuid() + 234, 1234))
    outcome = await _prepare(prep, tmp_path, ws)
    assert outcome.prepared == [] and len(outcome.failures) == 1
    assert _run_dirs(cache) == [] and _published(cache) == []
    assert "exited 2: Permission denied" in outcome.failures[0].error


# never the worker's own uid, which on a GitHub runner is 1001
_SESSION_CONTAINER_TEST_UID = 1002 if os.getuid() == 1001 else 1001


def test_prep_attempt_cache_cross_uid_rw_on_copied_files(
    tmp_path: Path, owned_dep_cache_stores: list[Path]
) -> None:
    """A foreign session uid with the host owner's gid exercises group-before-other
    permission checks."""
    if os.getuid() == 0:
        pytest.skip(reason="root bypasses realistic session uid checks")
    image = _local_prep_image()
    host_gid = os.getgid()
    store_root = tmp_path / "store"
    store_root.mkdir(mode=0o700)
    cache = DepCache(store_root)
    owned_dep_cache_stores.append(cache.root.resolve())
    digest = "9" * 64
    published = (
        cache.root
        / "preps"
        / DepScope("demo", "orchestrator", "linux-x86_64").key
        / "uv"
        / digest
    )
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    published_cache = published / "cache"
    published_cache.mkdir(mode=0o700)
    published_marker = b"published-plain"
    published_runner = b"#!/bin/sh\npublished-exec\n"
    (published_cache / "marker").write_bytes(published_marker)
    os.chmod(published_cache / "marker", 0o644)
    (published_cache / "runner").write_bytes(published_runner)
    os.chmod(published_cache / "runner", 0o755)
    rel = cache.prep_store_relpath(published, "cache")
    attempt_dir = cache.root / "scratch" / "inst-1" / "probe"
    container = f"argus-depprep-cross-uid-{os.getpid()}"
    mount_arg = f"{attempt_dir}:{attempt_dir}"
    try:
        cache.link_prep_store(rel, attempt_dir / "cache")
        sentinel = attempt_dir.parent / "sentinel-sibling"
        sentinel.write_bytes(b"keep")
        cache_dir = attempt_dir / "cache"
        marker_mode = (cache_dir / "marker").stat().st_mode & 0o777
        runner_mode = (cache_dir / "runner").stat().st_mode & 0o777
        assert marker_mode == 0o666
        assert runner_mode == 0o777
        start = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container,
                "--network",
                "none",
                "--user",
                f"{_SESSION_CONTAINER_TEST_UID}:{host_gid}",
                "-v",
                mount_arg,
                image,
                "sleep",
                "300",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert start.returncode == 0, start.stderr
        script = (
            f"test -r {cache_dir}/marker && test -x {cache_dir}/runner && "
            f"printf %s container-plain > {cache_dir}/marker && "
            f"printf '%s\\n' '#!/bin/sh' 'container-exec' > {cache_dir}/runner && "
            f"test -x {cache_dir}/runner && "
            f"touch {cache_dir}/brand-new"
        )
        probe = subprocess.run(
            ["docker", "exec", container, "sh", "-c", script],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert probe.returncode == 0, probe.stderr
        assert (cache_dir / "marker").read_bytes() == b"container-plain"
        assert (cache_dir / "runner").read_bytes() == b"#!/bin/sh\ncontainer-exec\n"
        assert (cache_dir / "brand-new").is_file()
        assert (published_cache / "marker").read_bytes() == published_marker
        assert (published_cache / "runner").read_bytes() == published_runner
        for ent in attempt_dir.rglob("*"):
            if ent.is_file() or ent.is_dir():
                assert ent.lstat().st_mode & 0o7000 == 0
        assert published_cache.stat().st_mode & 0o777 == 0o700
        mkdir = subprocess.run(
            [
                "docker",
                "exec",
                container,
                "mkdir",
                "-p",
                f"{cache_dir}/mode000/nested",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert mkdir.returncode == 0, mkdir.stderr
        chmod0 = subprocess.run(
            ["docker", "exec", container, "chmod", "000", f"{cache_dir}/mode000"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert chmod0.returncode == 0, chmod0.stderr
        with pytest.raises(OSError):
            os.listdir(cache_dir / "mode000")
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        # the dead container's uid owns the mode 000 tree: only it can be reported
        assert cache.discard_attempt(attempt_dir) == {
            (_SESSION_CONTAINER_TEST_UID, host_gid)
        }
        reown = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                f"{_SESSION_CONTAINER_TEST_UID}:{host_gid}",
                "--entrypoint",
                "chmod",
                "-v",
                f"{attempt_dir}:/attempt",
                image,
                "-R",
                "a+rwX",
                "/attempt",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert reown.returncode in (0, 1), reown.stderr  # 1: worker-owned dirs
        assert cache.discard_attempt(attempt_dir) == frozenset()
        assert not attempt_dir.exists()
        assert sentinel.read_bytes() == b"keep"
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        if attempt_dir.exists():
            cache.discard_dir(attempt_dir)


async def test_prep_copy_keeps_bin_executables_runnable(tmp_path: Path) -> None:
    docker = FakePrepDocker()
    prep, _cache = _prep(tmp_path, docker)
    ws = _uv_workspace(tmp_path)
    outcome = await _prepare(prep, tmp_path, ws)
    assert outcome.failures == []
    cache_dir = Path(outcome.prepared[0].env["UV_CACHE_DIR"])
    tool = cache_dir / "bin" / "fixture-tool"
    assert tool.stat().st_mode & 0o111
    ran = subprocess.run([str(tool)], capture_output=True, text=True, check=True)
    assert ran.stdout.strip() == "prep-exec-ok"


async def test_hostile_prep_output_leaves_no_published_key_then_clean_prep_wins(
    tmp_path: Path,
) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "token").write_text("leak\n")
    cache = DepCache(tmp_path / "store")
    ws = _uv_workspace(tmp_path)
    hostile = DepPrep(cache, FakePrepDocker(symlink_into=secret), "inst-1")
    first = await _prepare(hostile, tmp_path, ws)
    assert first.prepared == [] and len(first.failures) == 1
    published = [
        d
        for d in (cache.root / "preps").glob("*/*/*")
        if d.is_dir() and len(d.name) == 64
    ]
    assert published == []
    clean = DepPrep(cache, FakePrepDocker(), "inst-1")
    second = await _prepare(clean, tmp_path, ws, scratch=_prep_scratch(cache, "s2"))
    assert second.failures == [] and second.prepared
    assert (secret / "token").read_text() == "leak\n"


async def test_scratch_trust_failure_records_every_ecosystem(tmp_path: Path) -> None:
    prep, cache = _prep(tmp_path, FakePrepDocker())
    victim = tmp_path / "victim"
    victim.mkdir()
    outside = cache.root / "scratch" / "inst-1"
    outside.parent.mkdir(parents=True, mode=0o700)
    os.chmod(outside.parent, 0o700)
    if outside.exists():
        shutil.rmtree(outside)
    outside.symlink_to(victim)
    ws = _uv_workspace(tmp_path)
    outcome = await _prepare(prep, tmp_path, ws)
    assert outcome.prepared == []
    assert len(outcome.failures) == 1
    assert outcome.failures[0].required
    assert "dependency cache" in outcome.failures[0].error.lower()


async def test_a_preps_scope_symlink_refuses_publish_and_spares_victim(
    tmp_path: Path,
) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "marker").write_text("safe\n")
    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    ws = _uv_workspace(tmp_path)
    first = await _prepare(prep, tmp_path, ws)
    assert first.failures == []
    scope = cache.root / "preps" / DepScope("demo", "orchestrator", "linux-x86_64").key
    assert scope.is_dir()
    real = scope.rename(victim / "backing")
    scope.symlink_to(real)
    second = await _prepare(prep, tmp_path, ws, scratch=_prep_scratch(cache, "s2"))
    assert second.prepared == [] and len(second.failures) == 1
    assert (victim / "marker").read_text() == "safe\n"


async def test_a_symlinked_prep_store_is_not_copied_to_the_attempt(
    tmp_path: Path,
) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "leak.txt").write_bytes(b"leaked\n")
    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    ws = _uv_workspace(tmp_path)
    first = await _prepare(prep, tmp_path, ws)
    assert first.failures == []
    published = first.prepared[0].published
    cache_dir = published / "cache"
    if cache_dir.is_symlink() or cache_dir.is_dir():
        shutil.rmtree(cache_dir, ignore_errors=True)
    cache_dir.symlink_to(secret)
    second = await _prepare(prep, tmp_path, ws, scratch=_prep_scratch(cache, "s2"))
    assert second.prepared == []
    assert (secret / "leak.txt").read_bytes() == b"leaked\n"
    attempt = cache.root / "scratch" / "inst-1"
    assert not any(attempt.rglob("leak.txt"))


async def test_uv_and_pnpm_prepare_side_by_side_in_one_pass(tmp_path: Path) -> None:
    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nrequires-python = ">=3.12"\n'
    )
    (ws / "uv.lock").write_text('version = 1\nrequires-python = ">=3.12"\n')
    (ws / "package.json").write_text('{"name":"x","version":"1.0.0"}\n')
    (ws / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    outcome = await _prepare(
        prep,
        tmp_path,
        ws,
        ecosystems=[
            EcosystemRef(id="uv", lockfile="uv.lock", required=False),
            EcosystemRef(id="pnpm", lockfile="pnpm-lock.yaml", required=False),
        ],
    )
    assert outcome.failures == []
    assert {p.ref.id for p in outcome.prepared} == {"uv", "pnpm"}
    assert all(
        p.attempt_dir.is_relative_to(cache.root / "scratch" / "inst-1")
        for p in outcome.prepared
    )


class ReadOnlyOutputDocker(FakePrepDocker):
    """Leaves the store and a directory in it without the write bit."""

    def _play(self, args: tuple[str, ...]) -> tuple[int, str, str]:
        out = next(Path(a.split(":")[0]) for a in args if a.endswith(":/prep/out"))
        store = out / "cache"
        if store.exists():  # the probe, after the seed
            for path in (store, store / "bin"):
                path.chmod(0o755)
        result = super()._play(args)
        for path in (store / "bin", store):
            path.chmod(0o555)
        return result


async def test_a_read_only_directory_fails_no_attempt_and_is_evicted(
    tmp_path: Path,
) -> None:
    prep, cache = _prep(tmp_path, ReadOnlyOutputDocker(), max_bytes=150)
    ws = _uv_workspace(tmp_path)
    (ws / "generated").mkdir()
    (ws / "generated" / "f").write_text("x")
    (ws / "generated").chmod(0o555)
    first = await _prepare(prep, tmp_path, ws)
    assert first.failures == []
    assert (first.prepared[0].attempt_dir / "cache" / "bin" / "fixture-tool").is_file()
    assert _run_dirs(cache) == []
    (ws / "pyproject.toml").write_text('[project]\nname = "z"\n')
    second = await _prepare(prep, tmp_path, ws, scratch=_prep_scratch(cache, "s2"))
    assert _published(cache) == [second.prepared[0].published]
    for got in (first, second):
        assert cache.discard_attempt(got.prepared[0].attempt_dir) == frozenset()


async def test_a_preparation_that_stays_is_not_counted_as_freed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prep, cache = _prep(tmp_path, FakePrepDocker())
    ws = _uv_workspace(tmp_path)
    published: list[Path] = []
    for i in range(3):
        (ws / "pyproject.toml").write_text(f'[project]\nname = "p{i}"\n')
        got = await _prepare(prep, tmp_path, ws, scratch=_prep_scratch(cache, f"s{i}"))
        published.append(got.prepared[0].published)
        os.utime(published[-1], (i + 1, i + 1))
    stuck, middle, newest = published
    remove = cache.remove_under_store

    def refuse(path: Path) -> None:
        if path == stuck:
            raise PermissionError("another user owns it")
        remove(path)

    monkeypatch.setattr(cache, "remove_under_store", refuse)
    cache.max_bytes = depprep._tree_bytes(newest) * 2  # room for two of the three
    prep._evict(newest.parent.parent, newest)
    assert stuck.exists() and newest.exists() and not middle.exists()


class DeepOutputDocker(FakePrepDocker):
    def _play(self, args: tuple[str, ...]) -> tuple[int, str, str]:
        result = super()._play(args)
        out = next(Path(a.split(":")[0]) for a in args if a.endswith(":/prep/out"))
        if not (out / "cache" / "d").exists():
            dig(out / "cache", 1500)
        return result


@pytest.mark.parametrize("deep", ["workspace", "output"])
async def test_a_very_deep_tree_runs_cold(tmp_path: Path, deep: str) -> None:
    docker = DeepOutputDocker() if deep == "output" else FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    ws = _uv_workspace(tmp_path)
    if deep == "workspace":
        dig(ws, 1500)
    outcome = await _prepare(prep, tmp_path, ws)
    assert outcome.prepared == [] and len(outcome.failures) == 1
    assert _run_dirs(cache) == [] and _published(cache) == []


async def test_a_failed_copy_leaves_nothing_in_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prep, cache = _prep(tmp_path, FakePrepDocker())
    copy = depprep.shutil.copyfileobj

    def full(*args: object, **kwargs: object) -> None:
        copy(*args, **kwargs)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(depprep.shutil, "copyfileobj", full)
    outcome = await _prepare(prep, tmp_path, _uv_workspace(tmp_path))
    assert len(outcome.failures) == 1
    assert list(_prep_scratch(cache, "attempt").iterdir()) == []


async def test_quota_evicts_the_least_recent_preparation(tmp_path: Path) -> None:
    docker = FakePrepDocker(payload=b"x" * 100)
    prep, cache = _prep(tmp_path, docker, max_bytes=150)
    ws = _uv_workspace(tmp_path)
    await _prepare(prep, tmp_path, ws)
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "z"\nrequires-python = ">=3.12"\n'
    )
    await _prepare(prep, tmp_path, ws, scratch=_prep_scratch(cache, "s2"))
    digests = [
        d
        for d in (cache.root / "preps").glob("*/*/*")
        if d.is_dir() and len(d.name) == 64
    ]
    assert len(digests) == 1  # the older preparation was evicted to fit the quota


async def test_the_prep_quota_covers_every_ecosystem_of_a_scope(
    tmp_path: Path,
) -> None:
    prep, cache = _prep(tmp_path, FakePrepDocker(payload=b"x" * 100), max_bytes=850)
    ws = _uv_workspace(tmp_path)
    (ws / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (ws / "package.json").write_text("{}")
    ecos = [
        EcosystemRef(id="uv", lockfile="uv.lock"),
        EcosystemRef(id="pnpm", lockfile="pnpm-lock.yaml"),
    ]

    def published(eco: str) -> int:
        top = cache.root / "preps" / DepScope("demo", "orchestrator").key / eco
        return sum(1 for d in top.iterdir() if len(d.name) == 64)

    await _prepare(prep, tmp_path, ws, ecosystems=ecos)
    (ws / "pyproject.toml").write_text('[project]\nname = "z"\n')
    await _prepare(
        prep, tmp_path, ws, ecosystems=ecos[:1], scratch=_prep_scratch(cache, "s2")
    )
    # one budget for the scope: uv's older entry goes, pnpm's only one stays
    assert (published("uv"), published("pnpm")) == (1, 1)


class HostPrepDocker(FakePrepDocker):
    """Runs the prep scripts with the host's real tools against the mounted paths."""

    def _play(self, args: tuple[str, ...]) -> tuple[int, str, str]:
        mounts = {
            args[i + 1].split(":")[1]: args[i + 1].split(":")[0]
            for i, a in enumerate(args)
            if a == "-v"
        }

        def host(text: str) -> str:
            for inside, outside in mounts.items():
                text = text.replace(inside, outside)
            return text

        env = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-e")
        run = subprocess.run(
            ["sh", "-c", host(args[-1])],
            env=_uv_env(**{key: host(value) for key, value in env.items()}),
            capture_output=True,
            text=True,
            timeout=120,
        )
        return run.returncode, run.stdout, run.stderr


def _uv_env(**extra: str) -> dict[str, str]:
    """No inherited uv settings or proxy: only the fixture index is reachable."""
    return {
        "PATH": os.environ["PATH"],
        "UV_PYTHON": sys.executable,
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_NO_CONFIG": "1",
        **extra,
    }


@contextlib.contextmanager
def _package_index(
    root: Path, name: str = "argusfix", source: str | None = None, **spec: str
) -> Iterator[str]:
    """A one-package simple index on localhost, gone when the block ends."""
    wheel = make_wheel(root / "simple" / name, name, source=source, **spec)
    (wheel.parent / "index.html").write_text(f'<a href="{wheel.name}">{wheel.name}</a>')

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(root)))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/simple"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


async def test_a_default_worker_serves_an_offline_frozen_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owned_dep_cache_stores: list[Path]
) -> None:
    """`cli.serve` with no `ARGUS_DEP_CACHE_DIR`, the launcher's configuration: the
    declared lockfile is prepared, and the attempt's copy alone satisfies
    `uv sync --frozen --offline` once the index is gone."""
    store = store_from_env(
        {"ARGUS_WORKER_SCRATCH_DIR": str(tmp_path / "store")}, str(tmp_path / "wsr")
    )
    assert store is not None and not store.blobs
    owned_dep_cache_stores.append(store.root.resolve())
    wired: dict[str, Any] = {}

    class CapturingWorker:
        def __init__(self, *_args: object, **kwargs: Any) -> None:
            wired.update(kwargs)

        async def run(self) -> None:
            return None

    async def no_harnesses(*_args: object) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(cli, "Worker", CapturingWorker)
    monkeypatch.setattr(cli, "probed_harnesses", no_harnesses)
    monkeypatch.setattr(cli, "install_signals", lambda *_: None)
    await cli.serve(make_settings(), NativeSessionFactory(), store=store)
    prep = wired["dep_prep"]
    assert prep is not None, "declared ecosystems are never prepared"
    prep.docker = HostPrepDocker()

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["argusfix"]\n\n[tool.uv]\npackage = false\n'
    )
    sync = ["uv", "sync", "--frozen", "--offline"]
    with _package_index(tmp_path / "index") as url:
        subprocess.run(
            ["uv", "lock"],
            cwd=ws,
            env=_uv_env(UV_DEFAULT_INDEX=url, UV_CACHE_DIR=str(tmp_path / "lock")),
            check=True,
            capture_output=True,
            timeout=120,
        )
        outcome = await _prepare(prep, tmp_path, ws)
    assert outcome.failures == [], outcome.failures
    env = outcome.prepared[0].env

    def session_sync(cache_dir: str) -> subprocess.CompletedProcess[str]:
        shutil.rmtree(ws / ".venv", ignore_errors=True)
        return subprocess.run(
            sync,
            cwd=ws,
            env=_uv_env(**env | {"UV_CACHE_DIR": cache_dir}),
            capture_output=True,
            text=True,
            timeout=120,
        )

    assert session_sync(str(tmp_path / "cold")).returncode != 0  # no other source
    got = session_sync(env["UV_CACHE_DIR"])
    assert got.returncode == 0, got.stderr
    assert list((ws / ".venv").rglob("argusfix/__init__.py"))
    for created in prep.docker.prep_calls():  # project code runs bounded
        assert {"--cpus", "--memory", "--pids-limit"} <= set(created)


async def test_a_pinned_uvx_tool_runs_offline_from_a_pre_push_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repository's pre-push hook runs `uvx ruff@0.15.11`, which is not a project
    dependency: the declared tool is served from the attempt's copy with the index
    gone, and any other version still fails the push."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        "\n[tool.uv]\npackage = false\n"
    )
    subprocess.run(
        ["uv", "lock"],
        cwd=ws,
        env=_uv_env(UV_CACHE_DIR=str(tmp_path / "lock")),
        check=True,
        capture_output=True,
        timeout=120,
    )
    prep, cache = _prep(tmp_path, HostPrepDocker())

    def eco(tool: str) -> list[EcosystemRef]:
        return [EcosystemRef(id="uv", lockfile="uv.lock", tools=[tool])]

    ruff = "#!/bin/sh\necho ruff 0.15.11\n"
    with _package_index(
        tmp_path / "index", "ruff", version="0.15.11", script=ruff
    ) as url:
        monkeypatch.setattr(
            depprep._UvAdapter,
            "prep_env",
            partialmethod(_with_index, depprep._UvAdapter.prep_env, url),
        )
        outcome = await _prepare(prep, tmp_path, ws, ecosystems=eco("ruff@0.15.11"))
        absent = await _prepare(
            prep,
            tmp_path,
            ws,
            ecosystems=eco("ruff@0.15.12"),
            scratch=_prep_scratch(cache, "absent"),
        )
    assert outcome.failures == [], outcome.failures
    assert not absent.prepared and absent.failures[0].required
    assert len(list(cache.root.glob("preps/*/uv/*/meta.json"))) == 1

    env = _uv_env(
        **outcome.prepared[0].env,
        UV_DEFAULT_INDEX=url,  # the index the tool came from, now unreachable
        HOME=str(tmp_path / "home"),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"

    def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
            cwd=repo if repo.is_dir() else tmp_path,
            env=env,
            check=check,
            capture_output=True,
            text=True,
            timeout=120,
        )

    git("init", "-q", "--bare", str(remote))
    git("init", "-q", str(repo))
    git("remote", "add", "origin", str(remote))
    hook = repo / ".git" / "hooks" / "pre-push"

    def push(tool: str) -> subprocess.CompletedProcess[str]:
        hook.write_text(f"#!/bin/sh\nexec uvx {tool} --version >&2\n")
        hook.chmod(0o755)
        git("commit", "-q", "--allow-empty", "-m", tool)
        return git("push", "origin", "HEAD:refs/heads/main", check=False)

    accepted = push("ruff@0.15.11")
    assert accepted.returncode == 0, accepted.stderr
    assert "ruff 0.15.11" in accepted.stderr

    assert push("--offline ruff@0.15.11").returncode == 0
    pushed = git("ls-remote", "origin").stdout
    refused = push("ruff@0.15.12")  # never prepared
    assert refused.returncode != 0
    assert git("ls-remote", "origin").stdout == pushed


# A build backend that writes into the tree it builds, as setuptools does.
_EGG_INFO_BACKEND = """
import pathlib
import zipfile


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    pathlib.Path("src/asset_pipeline.egg-info").mkdir(exist_ok=True)
    name = "asset_pipeline-0.1.0-py3-none-any.whl"
    info = "asset_pipeline-0.1.0.dist-info/"
    with zipfile.ZipFile(pathlib.Path(wheel_directory) / name, "w") as z:
        z.writestr("asset_pipeline.pth", str(pathlib.Path("src").resolve()))
        z.writestr(info + "METADATA", "Name: asset-pipeline\\nVersion: 0.1.0\\n")
        z.writestr(info + "WHEEL", "Wheel-Version: 1.0\\nTag: py3-none-any\\n")
        z.writestr(info + "RECORD", "")
    return name
"""


class ReadOnlyInputDocker(HostPrepDocker):
    """The host's tools, with the input as unwritable as the `:ro` mount makes it."""

    def _play(self, args: tuple[str, ...]) -> tuple[int, str, str]:
        source = next(a for a in args if a.endswith(":/prep/input:ro")).split(":")[0]
        subprocess.run(["chmod", "-R", "a-w", source], check=True)
        try:
            return super()._play(args)
        finally:
            subprocess.run(["chmod", "-R", "u+w", source], check=True)


@pytest.mark.skipif(os.getuid() == 0, reason="root writes through a read-only tree")
@pytest.mark.parametrize("lock_dir", ["", "web app"])
async def test_uv_prep_of_an_editable_member_serves_a_fresh_offline_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_dir: str
) -> None:
    """Building an editable member writes into its source tree, which the input does
    not allow. A fresh workspace at another path builds the member again, so the
    attempt's copy has to hold the build requirements, with the index gone."""
    ws = tmp_path / "ws"
    member = ws / lock_dir / "packages" / "asset-pipeline"
    (member / "src" / "asset_pipeline").mkdir(parents=True)
    (member / "src" / "asset_pipeline" / "__init__.py").write_text("")
    (member / "pyproject.toml").write_text(
        '[project]\nname = "asset-pipeline"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\n\n[build-system]\n'
        'requires = ["argusbackend"]\nbuild-backend = "argusbackend"\n'
    )
    (ws / lock_dir / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["asset-pipeline"]\n\n[tool.uv]\npackage = false\n\n'
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n\n'
        "[tool.uv.sources]\nasset-pipeline = { workspace = true }\n"
    )
    subprocess.run(
        ["uv", "lock"],
        cwd=ws / lock_dir,
        env=_uv_env(UV_CACHE_DIR=str(tmp_path / "lock")),
        check=True,
        capture_output=True,
        timeout=120,
    )
    session_ws = tmp_path / "session"
    shutil.copytree(ws, session_ws)
    prep, _ = _prep(tmp_path, ReadOnlyInputDocker())
    lockfile = (Path(lock_dir) / "uv.lock").as_posix()
    with _package_index(tmp_path / "index", "argusbackend", _EGG_INFO_BACKEND) as url:
        monkeypatch.setattr(
            depprep._UvAdapter,
            "prep_env",
            partialmethod(_with_index, depprep._UvAdapter.prep_env, url),
        )
        outcome = await _prepare(
            prep,
            tmp_path,
            ws,
            ecosystems=[EcosystemRef(id="uv", lockfile=lockfile)],
        )
    assert outcome.failures == [], outcome.failures

    got = subprocess.run(
        ["uv", "sync", "--frozen", "--offline"],
        cwd=session_ws / lock_dir,
        env=_uv_env(**outcome.prepared[0].env, UV_DEFAULT_INDEX=url),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert got.returncode == 0, got.stderr
    pth = next((session_ws / lock_dir / ".venv").rglob("asset_pipeline.pth"))
    assert Path(pth.read_text()).is_relative_to(session_ws)
    assert not list(ws.rglob("*.egg-info"))


def _with_index(
    adapter: depprep.Adapter,
    original: Callable[[depprep.Adapter], dict[str, str]],
    url: str,
) -> dict[str, str]:
    return {**original(adapter), "UV_DEFAULT_INDEX": url}


@pytest.mark.skipif(
    not os.environ.get("ARGUS_DEPPREP_DOCKER_TESTS"),
    reason="opt-in real-Docker prep test (ARGUS_DEPPREP_DOCKER_TESTS=1)",
)
async def test_real_prep_container_seeds_an_offline_uv_cache(
    tmp_path: Path, owned_dep_cache_stores: list[Path]
) -> None:
    """One real prep container (seed + offline probe), then a host `uv sync`
    offline from the attempt's private cache copy."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["packaging"]\n\n[tool.uv]\npackage = false\n'
    )
    lock = subprocess.run(
        ["uv", "lock"], cwd=ws, capture_output=True, text=True, timeout=120
    )
    assert lock.returncode == 0, lock.stderr
    cache = DepCache(tmp_path / "store")
    owned_dep_cache_stores.append(cache.root.resolve())
    prep = DepPrep(cache, SubprocessDocker(), "inst-1")
    image = os.environ.get(
        "ARGUS_DEPPREP_TEST_IMAGE", "ghcr.io/astral-sh/uv:python3.12-bookworm"
    )
    outcome = await prep.prepare(
        scope=DepScope("demo", "orchestrator"),
        workspace=ws,
        image=image,
        image_id="sha256:" + "b" * 64,
        ecosystems=[EcosystemRef(id="uv", lockfile="uv.lock")],
        scratch=_prep_scratch(cache, "scratch"),
    )
    assert outcome.failures == [], outcome.failures
    prepared = outcome.prepared[0]
    env = prepared.env
    session_ws = tmp_path / "session"
    shutil.copytree(ws, session_ws, ignore=shutil.ignore_patterns(".venv"))
    session_uid = os.getuid()
    session_gid = os.getgid()
    # The session sync runs in the same image as the prep (one uv version and
    # one cache format), offline, against the attempt's private cache copy.
    try:
        run = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                f"{session_uid}:{session_gid}",
                "-v",
                f"{session_ws}:/work",
                "-v",
                f"{env['UV_CACHE_DIR']}:/uvcache",
                "-e",
                "UV_CACHE_DIR=/uvcache",
                "-e",
                "HOME=/tmp",
                image,
                "sh",
                "-c",
                "cd /work && uv sync --frozen --offline "
                "&& uv run --frozen --offline python -c "
                "'import packaging; print(packaging.__version__)'",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert run.returncode == 0, run.stderr
        assert run.stdout.strip()
    finally:
        cache.discard_dir(prepared.attempt_dir)
        if session_ws.is_dir():
            shutil.rmtree(session_ws, ignore_errors=True)


def test_prep_identity_is_the_workers_own_and_never_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(depprep.os, "getuid", lambda: 4242)
    monkeypatch.setattr(depprep.os, "getgid", lambda: 4343)
    assert depprep.prep_identity() == (4242, 4343)
    monkeypatch.setattr(depprep.os, "getuid", lambda: 0)
    assert depprep.prep_identity() == (1000, 1000)  # a root worker is not mirrored


_REAL = pytest.mark.skipif(
    not os.environ.get("ARGUS_DEPPREP_DOCKER_TESTS"),
    reason="opt-in real-Docker prep test (ARGUS_DEPPREP_DOCKER_TESTS=1)",
)


def _real_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["packaging"]\n\n[tool.uv]\npackage = false\n'
    )
    lock = subprocess.run(
        ["uv", "lock"], cwd=ws, capture_output=True, text=True, timeout=120
    )
    assert lock.returncode == 0, lock.stderr
    return ws


async def _real_prepare(
    prep: DepPrep, ws: Path, cache: DepCache, image: str, tools: tuple[str, ...] = ()
):
    return await prep.prepare(
        scope=DepScope("demo", "orchestrator"),
        workspace=ws,
        image=image,
        image_id="sha256:" + "b" * 64,
        ecosystems=[EcosystemRef(id="uv", lockfile="uv.lock", tools=list(tools))],
        scratch=_prep_scratch(cache, "scratch"),
    )


def _published(cache: DepCache) -> list[Path]:
    return [
        p for p in cache.root.glob("preps/*/uv/*") if p.name not in ("tmp", ".lock")
    ]


def _run_dirs(cache: DepCache) -> list[Path]:
    return list(cache.root.glob("preps/*/uv/tmp/*"))


def _unusable_by_worker(root: Path) -> list[str]:
    """What the worker cannot read or remove. Links are not followed: one that uv wrote
    as an absolute container path dangles on the host by design (spec 3.7)."""
    return [
        str(p)
        for p in root.rglob("*")
        if not p.is_symlink()
        and not os.access(p, os.R_OK | (os.W_OK | os.X_OK if p.is_dir() else 0))
    ]


def _editable_workspace(tmp_path: Path) -> Path:
    """A uv workspace with one editable setuptools member in a `src` layout."""
    ws = tmp_path / "ws"
    member = ws / "packages" / "asset-pipeline"
    (member / "src" / "asset_pipeline").mkdir(parents=True)
    (member / "src" / "asset_pipeline" / "__init__.py").write_text("")
    (member / "pyproject.toml").write_text(
        '[project]\nname = "asset-pipeline"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\n\n[build-system]\n'
        'requires = ["setuptools>=68"]\nbuild-backend = "setuptools.build_meta"\n'
    )
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["asset-pipeline"]\n\n[tool.uv]\npackage = false\n\n'
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n\n'
        "[tool.uv.sources]\nasset-pipeline = { workspace = true }\n"
    )
    lock = subprocess.run(
        ["uv", "lock"], cwd=ws, capture_output=True, text=True, timeout=120
    )
    assert lock.returncode == 0, lock.stderr
    return ws


class _RecordingDocker(SubprocessDocker):
    """Keeps a failed prep run's stderr whole: the recorded failure is only a tail."""

    stderr = ""

    async def run(
        self,
        *args: str,
        stdin: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        code, out, err = await super().run(*args, stdin=stdin, on_stdout=on_stdout)
        if args[0] == "start" and code != 0:
            self.stderr = err
        return code, out, err


@_REAL
@pytest.mark.skipif(os.getuid() == 0, reason="root is not a supported prep identity")
async def test_real_prep_of_an_editable_workspace_serves_a_fresh_offline_sync(
    tmp_path: Path, owned_dep_cache_stores: list[Path]
) -> None:
    """setuptools writes `src/*.egg-info` into the tree it builds, and the prep input
    is mounted read-only. A fresh workspace at another path has to build the member
    again, offline, from the attempt's cache copy alone."""
    image = _local_prep_image()
    ws = _editable_workspace(tmp_path)
    session_ws = tmp_path / "session"
    shutil.copytree(ws, session_ws)
    cache = DepCache(tmp_path / "store")
    owned_dep_cache_stores.append(cache.root.resolve())
    docker = _RecordingDocker()
    outcome = await _real_prepare(DepPrep(cache, docker, "inst-1"), ws, cache, image)
    assert outcome.failures == [], docker.stderr
    prepared = outcome.prepared[0]
    try:
        run = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-v",
                f"{session_ws}:/work",
                "-v",
                f"{prepared.env['UV_CACHE_DIR']}:/uvcache",
                "-e",
                "UV_CACHE_DIR=/uvcache",
                "-e",
                "HOME=/tmp",
                image,
                "sh",
                "-c",
                "cd /work && uv sync --frozen --offline "
                "&& uv run --frozen --offline python -c "
                "'import asset_pipeline; print(asset_pipeline.__file__)'",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert run.returncode == 0, run.stderr
        assert run.stdout.startswith("/work/packages/asset-pipeline/src/")
    finally:
        cache.discard_dir(prepared.attempt_dir)
        shutil.rmtree(session_ws, ignore_errors=True)


@_REAL
@pytest.mark.skipif(os.getuid() == 0, reason="root is not a supported prep identity")
@pytest.mark.parametrize("umask", [0o022, 0o077])
async def test_real_prep_publishes_and_a_distinct_session_uid_reuses_it_offline(
    tmp_path: Path, owned_dep_cache_stores: list[Path], umask: int
) -> None:
    """Real container prep (seed + offline probe) under a restrictive umask, host
    validation and publication, then a session container as a *different* uid (with
    the host gid) running `uv sync` and a pinned `uvx` tool offline from the attempt's
    private copy."""
    ws = _real_workspace(tmp_path)
    cache = DepCache(tmp_path / "store")
    owned_dep_cache_stores.append(cache.root.resolve())
    image = os.environ.get(
        "ARGUS_DEPPREP_TEST_IMAGE", "ghcr.io/astral-sh/uv:python3.12-bookworm"
    )
    old = os.umask(umask)
    try:
        outcome = await _real_prepare(
            DepPrep(cache, SubprocessDocker(), "inst-1"),
            ws,
            cache,
            image,
            tools=("ruff@0.15.11",),
        )
    finally:
        os.umask(old)
    assert outcome.failures == [], outcome.failures
    assert _unusable_by_worker(cache.root) == []
    assert _run_dirs(cache) == []  # per-run directory removed
    prepared = outcome.prepared[0]
    session_ws = tmp_path / "session"
    shutil.copytree(ws, session_ws, ignore=shutil.ignore_patterns(".venv"))
    session_ws.chmod(0o777)
    try:
        run = subprocess.run(
            [
                "docker", "run", "--rm", "--network", "none",
                "--user", f"{os.getuid() + 1}:{os.getgid()}",
                "-v", f"{session_ws}:/work",
                "-v", f"{prepared.env['UV_CACHE_DIR']}:/uvcache",
                "-e", "UV_CACHE_DIR=/uvcache", "-e", "HOME=/tmp",
                image, "sh", "-c",
                # `uvx` adds directories owned by this uid to the copy; in a real attempt
                # the worker's re-own helper opens them up like this before removal
                "trap 'chmod -f -R a+rwX /uvcache' EXIT; "
                "cd /work && uv sync --frozen --offline && uv run --frozen "
                "--offline python -c 'import packaging; print(packaging.__version__)' "
                "&& uvx --offline ruff@0.15.11 --version",
            ],
            capture_output=True, text=True, timeout=180,
        )  # fmt: skip
        assert run.returncode == 0, run.stderr
        assert "ruff 0.15.11" in run.stdout
    finally:
        cache.discard_dir(prepared.attempt_dir)
        shutil.rmtree(session_ws, ignore_errors=True)


@_REAL
@pytest.mark.skipif(os.getuid() == 0, reason="root is not a supported prep identity")
async def test_real_prep_with_a_foreign_uid_fails_closed_and_publishes_nothing(
    tmp_path: Path, owned_dep_cache_stores: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mismatch this design removes: a prep container whose uid is not the
    worker's cannot write to the worker's private output directory. It must fail and
    leave nothing published or behind (no widening of the private store)."""
    ws = _real_workspace(tmp_path)
    cache = DepCache(tmp_path / "store")
    owned_dep_cache_stores.append(cache.root.resolve())
    image = os.environ.get(
        "ARGUS_DEPPREP_TEST_IMAGE", "ghcr.io/astral-sh/uv:python3.12-bookworm"
    )
    monkeypatch.setattr(depprep, "prep_identity", lambda: (os.getuid() + 234, 1234))
    outcome = await _real_prepare(
        DepPrep(cache, SubprocessDocker(), "inst-1"), ws, cache, image
    )
    assert outcome.prepared == [] and len(outcome.failures) == 1
    assert _published(cache) == [] and _run_dirs(cache) == []
    assert _unusable_by_worker(cache.root) == []


class _HostileRealDocker(SubprocessDocker):
    """Runs the real seed container, then a second real one (same uid) that plants
    malformed symlinks in its output, as a compromised prep could."""

    def __init__(self, image: str) -> None:
        self.image = image
        self.created: dict[str, tuple[str, ...]] = {}

    async def run(self, *args, **kw):  # type: ignore[no-untyped-def] -- passthrough of docker CLI args
        result = await super().run(*args, **kw)
        if args[0] == "create" and result[0] == 0:
            self.created[result[1].strip()] = args
        made = self.created.get(args[-1]) if args[0] == "start" else None
        if made is not None and "--network" not in made and result[0] == 0:
            out = next(a for a in made if a.endswith(":/prep/out")).split(":")[0]
            plant = (
                "ln -s /etc/passwd /prep/out/cache/abs-link; "
                "ln -s ../../../../../etc /prep/out/cache/up-link; "
                "ln -s loop /prep/out/cache/loop"
            )
            await super().run(
                "run", "--rm", "--user", "{}:{}".format(*depprep.prep_identity()),
                "-v", f"{out}:/prep/out", self.image, "sh", "-c", plant,
            )  # fmt: skip
        return result


async def test_run_prep_cancelled_before_launch_begin_thread_keeps_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When `to_thread` is cancelled before the write callable runs, join must not
    hang and must not drop a record that was never durably written."""
    import threading

    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    prep.cache.use_store()
    in_dir, out_dir = tmp_path / "in", tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    run = depprep._PrepRun()
    real_to_thread = asyncio.to_thread
    submit_block = asyncio.Event()

    async def gated_to_thread(fn, /, *args, **kwargs):  # type: ignore[no-untyped-def]  # Test shim preserves to_thread's generic signature.
        if isinstance(getattr(fn, "__self__", None), threading.Event):
            return await real_to_thread(fn, *args, **kwargs)
        await submit_block.wait()
        return await real_to_thread(fn, *args, **kwargs)

    dropped: list[str] = []
    real_end = cache.launch_end

    def track_end(instance: str, token: str) -> None:
        dropped.append(token)
        real_end(instance, token)

    monkeypatch.setattr(asyncio, "to_thread", gated_to_thread)
    monkeypatch.setattr(cache, "launch_end", track_end)
    task = asyncio.ensure_future(
        prep._run_prep(
            depprep.ADAPTERS["uv"],
            "img",
            in_dir,
            out_dir,
            "d" * 64,
            "true",
            offline=True,
            run=run,
        )
    )
    await asyncio.sleep(0)
    task.cancel()
    submit_block.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)
    assert not any(call[0] == "create" for call in docker.calls)
    assert cache.launch_tokens("inst-1") == []
    assert prep.active_launches == set()


async def test_run_prep_cancelled_during_launch_begin_keeps_fence_when_lookup_unsettled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    prep.cache.use_store()
    in_dir, out_dir = tmp_path / "in", tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    run = depprep._PrepRun()
    real_begin = cache.launch_begin
    loop = asyncio.get_running_loop()
    begin_seen = asyncio.Event()
    begin_gate = threading.Event()

    def gated_begin(instance: str, token: str) -> None:
        loop.call_soon_threadsafe(begin_seen.set)  # called in a thread
        begin_gate.wait()
        real_begin(instance, token)

    async def unsettled_lookup(
        self, *args: object, **kwargs: object
    ) -> LaunchTokenLookup:
        return LaunchTokenLookup.unsettled()

    monkeypatch.setattr(cache, "launch_begin", gated_begin)
    monkeypatch.setattr(ContainerRunner, "resolve_launch_token", unsettled_lookup)
    task = asyncio.ensure_future(
        prep._run_prep(
            depprep.ADAPTERS["uv"],
            "img",
            in_dir,
            out_dir,
            "d" * 64,
            "true",
            offline=True,
            run=run,
        )
    )
    await begin_seen.wait()
    task.cancel()
    begin_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cache.launch_tokens("inst-1")
    assert run.unsettled is True


@pytest.mark.parametrize("overruns", [False, True])
async def test_run_prep_cancelled_during_launch_begin_drops_orphan_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overruns: bool
) -> None:
    """Also when the write outlives the bounded join: the run is over and its directory
    stays, and the record that lands afterwards is dropped the same way."""
    import threading

    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    prep.cache.use_store()
    in_dir, out_dir = tmp_path / "in", tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    run = depprep._PrepRun()
    real_begin = cache.launch_begin
    loop = asyncio.get_running_loop()
    begin_seen = asyncio.Event()
    begin_gate = threading.Event()

    def gated_begin(instance: str, token: str) -> None:
        loop.call_soon_threadsafe(begin_seen.set)  # called in a thread
        begin_gate.wait()
        real_begin(instance, token)

    monkeypatch.setattr(cache, "launch_begin", gated_begin)
    if overruns:
        monkeypatch.setattr(launch_write, "JOIN_TIMEOUT_S", 0)
    task = asyncio.ensure_future(
        prep._run_prep(
            depprep.ADAPTERS["uv"],
            "img",
            in_dir,
            out_dir,
            "d" * 64,
            "true",
            offline=True,
            run=run,
        )
    )
    await begin_seen.wait()
    task.cancel()
    if not overruns:
        begin_gate.set()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert run.unsettled is overruns
    finally:
        begin_gate.set()
    await asyncio.gather(*launch_write._late)
    assert not any(c[0] == "create" for c in docker.calls)
    assert cache.launch_tokens("inst-1") == []
    assert prep.active_launches == set()


async def test_run_prep_never_starts_when_create_id_cannot_be_proved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakePrepDocker()
    prep, cache = _prep(tmp_path, docker)
    prep.cache.use_store()
    in_dir, out_dir = tmp_path / "in", tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    run = depprep._PrepRun()

    async def _never_prove(self, *args: object, **kwargs: object) -> None:
        return None

    async def _unsettled_lookup(
        self, *args: object, **kwargs: object
    ) -> LaunchTokenLookup:
        return LaunchTokenLookup.unsettled()

    monkeypatch.setattr(ContainerRunner, "prove_launch_container", _never_prove)
    monkeypatch.setattr(ContainerRunner, "resolve_launch_token", _unsettled_lookup)
    with pytest.raises(depprep.PrepError, match="id unsettled"):
        await prep._run_prep(
            depprep.ADAPTERS["uv"], "img", in_dir, out_dir, "d" * 64, "true",
            offline=True, run=run,
        )  # fmt: skip
    assert not any(c[0] == "start" for c in docker.calls)
    assert cache.launch_tokens("inst-1")


@pytest.mark.parametrize("outcome", ["mismatch", "unconfirmed", "cancelled"])
async def test_run_prep_never_starts_a_container_whose_mounts_are_not_proved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """The image's code must not run on mounts the daemon recorded differently, nor
    while they are still unread. The container is removed by id; when that cannot be
    confirmed the launch record stays and the directory counts as unsettled."""
    reading = asyncio.Event()

    class MountsDocker(FakePrepDocker):
        async def run(self, *args: str, **kwargs: object) -> tuple[int, str, str]:
            if outcome == "cancelled" and runner_mod.CREATED_FORMAT in args:
                reading.set()
                await asyncio.Event().wait()
            if outcome == "unconfirmed" and args[0] == "rm":
                return 1, "", "error during connect: EOF"
            return await super().run(*args)

    docker = MountsDocker()
    docker.tamper = lambda _cid, made: made["mounts"][0].update(RW=True)
    prep, cache = _prep(tmp_path, docker)
    prep.cache.use_store()
    in_dir, out_dir = tmp_path / "in", tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    run = depprep._PrepRun()
    running = asyncio.ensure_future(
        prep._run_prep(
            depprep.ADAPTERS["uv"], "img", in_dir, out_dir, "d" * 64, "true",
            offline=False, run=run,
        )
    )  # fmt: skip
    if outcome == "cancelled":
        await reading.wait()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        with pytest.raises(depprep.PrepError, match="not the intended ones"):
            await running
    assert not any(c[0] == "start" for c in docker.calls)
    kept = outcome == "unconfirmed"
    assert run.unsettled is kept and bool(docker.by_id) is kept
    assert bool(cache.launch_tokens("inst-1")) is kept
    assert prep.active_launches == set()  # the recovery pass owns what is left


async def test_run_prep_fails_closed_when_removal_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class RmHangDocker(FakePrepDocker):
        async def run(self, *args: str, **kwargs: object) -> tuple[int, str, str]:
            if args[0] == "rm":
                await asyncio.Event().wait()
            return await super().run(*args)

    docker = RmHangDocker()
    prep, cache = _prep(tmp_path, docker)
    prep.cache.use_store()
    in_dir, out_dir = tmp_path / "in", tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    monkeypatch.setattr(depprep, "PREP_REMOVE_TIMEOUT_S", 0.05)
    run = depprep._PrepRun()
    with pytest.raises(depprep.PrepError, match="not confirmed removed"):
        await prep._run_prep(
            depprep.ADAPTERS["uv"], "img", in_dir, out_dir, "d" * 64, "true",
            offline=True, run=run,
        )  # fmt: skip
    assert run.unsettled is True
    assert cache.launch_tokens("inst-1")


@_REAL
@pytest.mark.skipif(os.getuid() == 0, reason="root is not a supported prep identity")
async def test_real_prep_with_malformed_symlinks_publishes_nothing_and_cleans_up(
    tmp_path: Path, owned_dep_cache_stores: list[Path]
) -> None:
    ws = _real_workspace(tmp_path)
    cache = DepCache(tmp_path / "store")
    owned_dep_cache_stores.append(cache.root.resolve())
    image = os.environ.get(
        "ARGUS_DEPPREP_TEST_IMAGE", "ghcr.io/astral-sh/uv:python3.12-bookworm"
    )
    outcome = await _real_prepare(
        DepPrep(cache, _HostileRealDocker(image), "inst-1"), ws, cache, image
    )
    assert outcome.prepared == [] and len(outcome.failures) == 1
    assert "untrusted" in outcome.failures[0].error
    assert _published(cache) == []  # no published key
    assert _run_dirs(cache) == []  # the per-run directory is gone


@_REAL
@pytest.mark.skipif(os.getuid() == 0, reason="root is not a supported prep identity")
async def test_real_prep_that_overruns_is_removed_by_id_before_its_directory_goes(
    tmp_path: Path, owned_dep_cache_stores: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real container that never finishes: the deadline cancels the docker client,
    the container is then removed by its exact id and confirmed gone (checked with the
    real daemon), the launch record is dropped and nothing is left unsettled."""
    cache = DepCache(tmp_path / "store")
    cache.use_store()
    owned_dep_cache_stores.append(cache.root.resolve())
    image = os.environ.get(
        "ARGUS_DEPPREP_TEST_IMAGE", "ghcr.io/astral-sh/uv:python3.12-bookworm"
    )
    inst = f"t{os.urandom(4).hex()}"
    prep = DepPrep(cache, SubprocessDocker(), inst)
    in_dir, out_dir = tmp_path / "in", tmp_path / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    monkeypatch.setattr(depprep, "PREP_TIMEOUT_S", 1)
    run = depprep._PrepRun()
    with pytest.raises(depprep.PrepError, match="timed out"):
        await prep._run_prep(
            depprep.ADAPTERS["uv"], image, in_dir, out_dir, "d" * 64, "sleep 60",
            offline=True, run=run,
        )  # fmt: skip
    assert run.unsettled is False
    assert cache.launch_tokens(inst) == []
    left = subprocess.run(
        ["docker", "ps", "-a", "-q", "--filter", f"label=argus.worker.instance={inst}"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert left.stdout.strip() == ""
