"""Host-prepared dependency ecosystems (dependency-cache spec 3.6): the prep
container runs the tools, the published store is reused per lockfile digest,
and each attempt gets a private copy. Docker is faked; the real offline
uv/pnpm behavior is covered by the opt-in Docker test at the bottom."""

import contextlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from argus_core.runtime import EcosystemRef
from argus_worker.runner import SubprocessDocker
from argus_worker.workspace.depcache import DepCache, DepScope
from argus_worker.workspace.depprep import DepPrep


class FakePrepDocker:
    """`docker run` for prep containers: fills the out mount's store."""

    def __init__(
        self,
        *,
        fail: bool = False,
        payload: bytes = b"x" * 100,
        symlink_into: Path | None = None,
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail = fail
        self.payload = payload
        self.symlink_into = symlink_into

    async def run(
        self,
        *args: str,
        stdin: str | None = None,
        on_stdout: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        self.calls.append(args)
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
        bin_dir = store / "bin"
        bin_dir.mkdir(exist_ok=True)
        tool = bin_dir / "fixture-tool"
        tool.write_text("#!/bin/sh\nprintf prep-exec-ok\n")
        os.chmod(tool, 0o755)
        if self.symlink_into is not None:
            (store / "hostile").symlink_to(self.symlink_into)
        return 0, "", ""

    def prep_calls(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if "--rm" in c]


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
    return DepPrep(cache, docker), cache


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


async def test_prep_container_is_credential_free_and_isolated(tmp_path: Path) -> None:
    docker = FakePrepDocker()
    prep, _ = _prep(tmp_path, docker)
    await _prepare(prep, tmp_path, _uv_workspace(tmp_path))
    for call in docker.prep_calls():
        flat = " ".join(call)
        assert "--read-only" in flat and "no-new-privileges" in flat
        assert "1000:1000" in flat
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


_SESSION_CONTAINER_TEST_UID = 1001


def _docker_prep_image() -> str:
    return os.environ.get(
        "ARGUS_DEPPREP_TEST_IMAGE", "ghcr.io/astral-sh/uv:python3.12-bookworm"
    )


def _session_exec_purge_tree(
    cache: DepCache, container: str, attempt_dir: Path
) -> None:
    roots = cache.collect_attempt_purge_roots(attempt_dir)
    for operand in cache.collect_attempt_purge_chmod_operands(attempt_dir):
        subprocess.run(
            ["docker", "exec", container, "chmod", "-R", "u+rwX", operand],
            capture_output=True,
            text=True,
            timeout=120,
        )
    proc = subprocess.run(
        ["docker", "exec", container, "rm", "-rf", *roots],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not on PATH")
def test_prep_attempt_cache_cross_uid_rw_on_copied_files(
    tmp_path: Path, owned_dep_cache_stores: list[Path]
) -> None:
    """Session uid 1001 with the host owner's gid exercises group-before-other permission checks."""
    if os.getuid() == 0:
        pytest.skip(reason="root bypasses realistic session uid checks")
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
    image = _docker_prep_image()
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
        assert str(cache_dir.resolve()) in cache.collect_attempt_purge_roots(
            attempt_dir
        )
        _session_exec_purge_tree(cache, container, attempt_dir)
        cache.discard_dir(attempt_dir)
        assert not attempt_dir.exists()
        assert sentinel.read_bytes() == b"keep"
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        if attempt_dir.exists():
            cache.discard_dir(attempt_dir)


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not on PATH")
def test_session_exec_purge_survives_failure_then_retries(
    tmp_path: Path, owned_dep_cache_stores: list[Path]
) -> None:
    """Host discard alone cannot remove mode 000 debris; exec purge then discard succeeds."""
    if os.getuid() == 0:
        pytest.skip(reason="root bypasses realistic session uid checks")
    host_gid = os.getgid()
    store_root = tmp_path / "store"
    store_root.mkdir(mode=0o700)
    cache = DepCache(store_root)
    owned_dep_cache_stores.append(cache.root.resolve())
    from argus_worker.workspace.depcache import _session_mount_mode

    cache.use_store()
    attempt_dir = cache.root / "scratch" / "inst-1" / "retry-probe"
    cache_dir = attempt_dir / "cache"
    cache._mkdir_private(attempt_dir.parent)
    cache._mkdir_private(attempt_dir)
    cache._mkdir_private(cache_dir)
    os.chmod(attempt_dir, _session_mount_mode(attempt_dir.stat(), is_dir=True))
    os.chmod(cache_dir, _session_mount_mode(cache_dir.stat(), is_dir=True))
    image = _docker_prep_image()
    container = f"argus-depprep-retry-{os.getpid()}"
    mount_arg = f"{attempt_dir}:{attempt_dir}"
    try:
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
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert start.returncode == 0
        assert (
            subprocess.run(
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
            ).returncode
            == 0
        )
        assert (
            subprocess.run(
                ["docker", "exec", container, "chmod", "000", f"{cache_dir}/mode000"],
                capture_output=True,
                text=True,
                timeout=60,
            ).returncode
            == 0
        )
        subprocess.run(["docker", "stop", container], check=True, capture_output=True)
        with pytest.raises(OSError):
            cache.discard_dir(attempt_dir)
        subprocess.run(["docker", "start", container], check=True, capture_output=True)
        _session_exec_purge_tree(cache, container, attempt_dir)
        cache.discard_dir(attempt_dir)
        assert not attempt_dir.exists()
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        if attempt_dir.exists():
            with contextlib.suppress(OSError):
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
    hostile = DepPrep(cache, FakePrepDocker(symlink_into=secret))
    first = await _prepare(hostile, tmp_path, ws)
    assert first.prepared == [] and len(first.failures) == 1
    published = [
        d
        for d in (cache.root / "preps").glob("*/*/*")
        if d.is_dir() and len(d.name) == 64
    ]
    assert published == []
    clean = DepPrep(cache, FakePrepDocker())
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
    prep = DepPrep(cache, SubprocessDocker())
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
