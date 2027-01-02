"""The trust-scoped dependency download cache, against fixture packages only.

Nothing here touches a network: the "registry" is a local origin directory, and the
real installers (`uv pip`, `npm ci`) run offline when they are on PATH.
"""

import base64
import contextlib
import hashlib
import io
import json
import os
import resource
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from argus_worker.workspace import depcache
from argus_worker.workspace.depcache import (
    DepCache,
    DepScope,
    StoreUntrusted,
    _session_mount_mode,
    from_env,
    locked_artifacts,
    wheel_fits,
)

PLATFORM = "linux-x86_64"
SCOPE = DepScope("demo", "orchestrator", PLATFORM)


# -- fixtures ------------------------------------------------------------------------


def make_wheel(
    origin: Path,
    name: str = "argusfix",
    version: str = "1.0.0",
    source: str | None = None,
    script: str | None = None,
) -> Path:
    def record(data: bytes) -> str:
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
        return "sha256=" + digest.rstrip(b"=").decode()

    dist = f"{name}-{version}.dist-info"
    files = {
        f"{name}/__init__.py": (source or f"VERSION = {version!r}\n").encode(),
        f"{dist}/METADATA": (
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        ).encode(),
        f"{dist}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\n"
            b"Tag: py3-none-any\n"
        ),
    }
    if script is not None:  # installed as the command `name`, as ruff's binary is
        files[f"{name}-{version}.data/scripts/{name}"] = script.encode()
    origin.mkdir(parents=True, exist_ok=True)
    path = origin / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as z:
        rows = []
        for n, d in files.items():
            z.writestr(n, d)
            rows.append(f"{n},{record(d)},{len(d)}")
        rows.append(f"{dist}/RECORD,,")
        z.writestr(f"{dist}/RECORD", "\n".join(rows) + "\n")
    return path


def make_tarball(origin: Path, name: str = "argus-fix", version: str = "1.0.0") -> Path:
    origin.mkdir(parents=True, exist_ok=True)
    path = origin / f"{name}-{version}.tgz"
    with tarfile.open(path, "w:gz") as tar:
        for member, data in (
            ("package/package.json", json.dumps({"name": name, "version": version})),
            ("package/index.js", f"module.exports = {version!r};\n"),
        ):
            raw = data.encode()
            info = tarfile.TarInfo(member)
            info.size, info.mtime = len(raw), 0
            tar.addfile(info, io.BytesIO(raw))
    return path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def integrity(path: Path) -> str:
    return (
        "sha512-"
        + base64.b64encode(hashlib.sha512(path.read_bytes()).digest()).decode()
    )


def write_uv_lock(workspace: Path, *wheels: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    blocks = []
    for wheel in wheels:
        name, version = wheel.name.split("-")[:2]
        url = f"https://files.example/packages/{wheel.name}"
        blocks.append(
            f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            f'wheels = [{{ url = "{url}", hash = "sha256:{sha256(wheel)}" }}]\n'
        )
    (workspace / "uv.lock").write_text("version = 1\n\n" + "\n".join(blocks))
    reqs = "".join(
        f"{w.name.split('-')[0]}=={w.name.split('-')[1]} --hash=sha256:{sha256(w)}\n"
        for w in wheels
    )
    (workspace / "requirements.txt").write_text(reqs)


def write_npm_lock(workspace: Path, *tarballs: Path, resolved_base: str = "") -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    deps = {t.name.rsplit("-", 1)[0]: t.name.rsplit("-", 1)[1][:-4] for t in tarballs}
    packages: dict[str, dict[str, object]] = {
        "": {"name": "app", "version": "0.0.0", "dependencies": deps}
    }
    for t in tarballs:
        name, version = t.name.rsplit("-", 1)[0], t.name.rsplit("-", 1)[1][:-4]
        packages[f"node_modules/{name}"] = {
            "version": version,
            "resolved": resolved_base
            or f"https://registry.npmjs.org/{name}/-/{t.name}",
            "integrity": integrity(t),
        }
    (workspace / "package.json").write_text(
        json.dumps({"name": "app", "version": "0.0.0", "dependencies": deps})
    )
    (workspace / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "app",
                "version": "0.0.0",
                "lockfileVersion": 3,
                "requires": True,
                "packages": packages,
            }
        )
    )


def npm_content_path(npm_cache: Path, tarball: Path) -> Path:
    d = hashlib.sha512(tarball.read_bytes()).hexdigest()
    return npm_cache / "_cacache/content-v2/sha512" / d[:2] / d[2:4] / d[4:]


def seed_npm(npm_cache: Path, tarball: Path) -> None:
    """What npm writes to its own cache after a registry download."""
    dest = npm_content_path(npm_cache, tarball)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(tarball, dest)


def run(*args: str, cwd: Path, env: dict[str, str] | None = None) -> None:
    full = {**os.environ, **(env or {})}
    out = subprocess.run(args, cwd=cwd, env=full, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr[-2000:]


def attempt_scratch(cache: DepCache, name: str, instance: str = "inst-1") -> Path:
    """Per-attempt scratch under the store, as the worker uses in production."""
    return cache.root / "scratch" / instance / name


# -- two isolated fixture installs: cold fallback, then a warm hit -------------------


needs_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="uv not on PATH")
needs_npm = pytest.mark.skipif(shutil.which("npm") is None, reason="npm not on PATH")


@needs_uv
def test_python_cold_install_then_isolated_warm_install(tmp_path: Path) -> None:
    origin = tmp_path / "origin"  # stands in for the package index
    wheel = make_wheel(origin)
    cache = DepCache(tmp_path / "store")

    # Task A: nothing cached, so the install falls back to its own source.
    ws_a = tmp_path / "task-a"
    write_uv_lock(ws_a, wheel)
    a = cache.prepare(SCOPE, ws_a, attempt_scratch(cache, "a"))
    assert (len(a.report.hits), len(a.report.misses)) == (0, 1)
    install_python(ws_a, a.env(), find_links=origin)
    shutil.copy(
        wheel, a.wheelhouse
    )  # what `pip download -d $ARGUS_DEP_WHEELHOUSE` leaves
    harvested = cache.harvest(a, ws_a)
    cache.discard_attempt(a.dir)
    assert harvested.admitted == 1

    # Task B: a separate workspace and scratch; the index is gone, the install is
    # offline and succeeds only from the copy the cache handed it.
    ws_b = tmp_path / "task-b"
    write_uv_lock(ws_b, wheel)
    digest, size = sha256(wheel), wheel.stat().st_size
    shutil.rmtree(origin)
    b = cache.prepare(SCOPE, ws_b, attempt_scratch(cache, "b"))
    assert (len(b.report.hits), len(b.report.misses)) == (1, 0)
    install_python(ws_b, b.env(), find_links=None)
    assert b.report.bytes == size  # every byte came from the cache

    # Isolation: B got its own copy, not a link to the store, and A's venv is A's.
    served = b.wheelhouse / wheel.name
    blob = cache.blob_path(SCOPE, "sha256", digest)
    assert served.stat().st_ino != blob.stat().st_ino
    assert served.stat().st_nlink == 1
    assert (ws_a / ".venv").is_dir() and (ws_b / ".venv").is_dir()
    assert not (ws_a / ".venv").samefile(ws_b / ".venv")
    assert not str(b.dir).startswith(str(cache.root / "scopes"))


def install_python(ws: Path, env: dict[str, str], find_links: Path | None) -> None:
    run("uv", "venv", "--python", sys.executable, ".venv", cwd=ws, env=env)
    links = ["--find-links", str(find_links)] if find_links else []
    run(
        "uv", "pip", "install", "--offline", "--no-index", "--require-hashes",
        "--python", ".venv/bin/python", "-r", "requirements.txt", *links,
        cwd=ws,
        env={**env, "UV_CACHE_DIR": str(ws / ".uv-cache")},
    )  # fmt: skip
    assert (ws / ".venv").exists()


@needs_npm
def test_npm_cold_install_then_isolated_warm_install(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    tarball = make_tarball(origin)
    cache = DepCache(tmp_path / "store")

    ws_a = tmp_path / "task-a"
    write_npm_lock(ws_a, tarball)
    a = cache.prepare(SCOPE, ws_a, attempt_scratch(cache, "a"))
    assert (len(a.report.hits), len(a.report.misses)) == (0, 1)
    seed_npm(a.npm_cache, tarball)  # the cold download, into A's private npm cache
    run("npm", "ci", "--offline", "--no-audit", "--no-fund", cwd=ws_a, env=a.env())
    assert cache.harvest(a, ws_a).admitted == 1
    cache.discard_attempt(a.dir)

    ws_b = tmp_path / "task-b"
    write_npm_lock(ws_b, tarball)
    size = tarball.stat().st_size
    shutil.rmtree(origin)
    b = cache.prepare(SCOPE, ws_b, attempt_scratch(cache, "b"))
    assert (len(b.report.hits), len(b.report.misses)) == (1, 0)
    run("npm", "ci", "--offline", "--no-audit", "--no-fund", cwd=ws_b, env=b.env())
    assert b.report.bytes == size  # every byte came from the cache

    assert (ws_b / "node_modules/argus-fix/index.js").is_file()
    assert not (ws_a / "node_modules").samefile(ws_b / "node_modules")
    # The store holds only the verified blob; whatever npm writes stays in B's copy.
    blobs = [p for p in cache.scope_dir(SCOPE).rglob("*") if p.is_file()]
    assert sorted(p.relative_to(cache.scope_dir(SCOPE)).parts[0] for p in blobs) == [
        ".lock",
        "blobs",
    ]


@needs_npm
def test_an_offline_miss_fails_like_an_uncached_install(tmp_path: Path) -> None:
    tarball = make_tarball(tmp_path / "origin")
    cache = DepCache(tmp_path / "store")
    ws = tmp_path / "task"
    write_npm_lock(ws, tarball)
    prepared = cache.prepare(SCOPE, ws, attempt_scratch(cache, "t"))
    assert [m.filename for m in prepared.report.misses] == [tarball.name]
    out = subprocess.run(
        ["npm", "ci", "--offline", "--no-audit", "--no-fund"],
        cwd=ws,
        env={**os.environ, **prepared.env()},
        capture_output=True,
        text=True,
    )
    assert out.returncode != 0
    assert not (ws / "node_modules/argus-fix").exists()


# -- boundaries ----------------------------------------------------------------------


def stored(cache: DepCache, scope: DepScope, tmp_path: Path, wheel: Path) -> None:
    ws = tmp_path / f"seed-{scope.key}"
    write_uv_lock(ws, wheel)
    p = cache.prepare(scope, ws, attempt_scratch(cache, f"seed-{scope.key}"))
    shutil.copy(wheel, p.wheelhouse)
    assert cache.harvest(p, ws).admitted == 1
    cache.discard_attempt(p.dir)


@pytest.mark.parametrize(
    "other",
    [
        DepScope("other-project", "orchestrator", PLATFORM),
        DepScope("demo", "worker", PLATFORM),
        DepScope("demo", "orchestrator", "linux-aarch64"),
    ],
    ids=["project", "trust", "platform"],
)
def test_blobs_never_cross_a_scope(tmp_path: Path, other: DepScope) -> None:
    wheel = make_wheel(tmp_path / "origin")
    cache = DepCache(tmp_path / "store")
    stored(cache, SCOPE, tmp_path, wheel)
    ws = tmp_path / "task"
    write_uv_lock(ws, wheel)
    assert len(cache.prepare(SCOPE, ws, attempt_scratch(cache, "s1")).report.hits) == 1
    p = cache.prepare(other, ws, attempt_scratch(cache, "s2"))
    assert (len(p.report.hits), len(p.report.misses)) == (0, 1)


def test_a_changed_lockfile_misses_instead_of_serving_the_old_version(
    tmp_path: Path,
) -> None:
    cache = DepCache(tmp_path / "store")
    stored(cache, SCOPE, tmp_path, make_wheel(tmp_path / "o1", version="1.0.0"))
    ws = tmp_path / "task"
    write_uv_lock(ws, make_wheel(tmp_path / "o2", version="2.0.0"))
    p = cache.prepare(SCOPE, ws, attempt_scratch(cache, "s"))
    assert (len(p.report.hits), len(p.report.misses)) == (0, 1)
    assert list(p.wheelhouse.iterdir()) == []


@pytest.mark.parametrize(
    ("filename", "platform", "fits"),
    [
        ("a-1-py3-none-any.whl", "linux-x86_64", True),
        ("a-1-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl", "linux-x86_64", True),
        ("a-1-cp312-cp312-manylinux_2_17_aarch64.whl", "linux-x86_64", False),
        ("a-1-cp312-cp312-musllinux_1_1_aarch64.whl", "linux-aarch64", True),
        ("a-1-cp312-cp312-win_amd64.whl", "linux-x86_64", False),
        ("a-1-cp312-cp312-macosx_11_0_arm64.whl", "linux-aarch64", False),
        ("a-1-cp312-cp312-macosx_10_9_universal2.whl", "darwin-aarch64", True),
        ("a-1.tar.gz", "linux-x86_64", True),
    ],
)  # fmt: skip
def test_wheels_for_another_platform_are_not_served(
    filename: str, platform: str, fits: bool
) -> None:
    assert wheel_fits(filename, platform) is fits


def test_only_strong_pinned_digests_with_a_filename_count(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sha512 = base64.b64encode(b"\1" * 64).decode()
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "app"},
            "node_modules/sha1-only": {
                "resolved": "https://r/sha1-only/-/sha1-only-1.tgz",
                "integrity": "sha1-" + base64.b64encode(b"\1" * 20).decode(),
            },
            "node_modules/linked": {"link": True, "resolved": "../linked"},
            "node_modules/both": {
                "resolved": "https://r/both/-/both-1.tgz",
                "integrity": f"sha1-AAAA sha512-{sha512}",
            },
            "node_modules/traversal": {
                "resolved": "https://r/x/-/..",
                "integrity": f"sha512-{sha512}",
            },
        },
    }
    (ws / "package-lock.json").write_text(json.dumps(lock))
    (ws / "uv.lock").write_text(
        '[[package]]\nname = "a"\nwheels = [\n'
        '  { url = "https://f/a-1-py3-none-any.whl", hash = "md5:00" },\n'
        f'  {{ url = "https://f/b-1-py3-none-any.whl", hash = "sha256:{"a" * 64}" }},\n'
        "]\n"
    )
    got = {(a.manager, a.filename) for a in locked_artifacts(ws, PLATFORM)}
    assert got == {("npm", "both-1.tgz"), ("python", "b-1-py3-none-any.whl")}


def test_a_symlinked_lockfile_is_not_read(tmp_path: Path) -> None:
    secret = tmp_path / "host-file.json"
    write_npm_lock(tmp_path / "elsewhere", make_tarball(tmp_path / "o"))
    secret.write_text((tmp_path / "elsewhere/package-lock.json").read_text())
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "package-lock.json").symlink_to(secret)
    assert locked_artifacts(ws, PLATFORM) == []


def test_a_lockfile_nested_past_the_parser_limit_contributes_nothing(
    tmp_path: Path,
) -> None:
    (tmp_path / "package-lock.json").write_text("[" * 200_000)
    (tmp_path / "uv.lock").write_text("a = " + "[" * 200_000)
    assert locked_artifacts(tmp_path, PLATFORM) == []


def test_a_malformed_lockfile_contributes_none_of_its_entries(tmp_path: Path) -> None:
    good = f'{{ url = "https://f/b-1-py3-none-any.whl", hash = "sha256:{"a" * 64}" }}'
    (tmp_path / "uv.lock").write_text(
        f"[[package]]\nwheels = [{good}]\n[[package]]\nwheels = [1]\n"
    )
    pins = {
        "resolved": "https://r/a/-/a-1.tgz",
        "integrity": "sha512-" + base64.b64encode(b"\1" * 64).decode(),
    }
    (tmp_path / "package-lock.json").write_text(
        json.dumps({"packages": {"a": pins, "b": {**pins, "resolved": "https://[r/b"}}})
    )
    assert locked_artifacts(tmp_path, PLATFORM) == []


def test_a_directory_in_place_of_a_lockfile_hides_no_other_lockfile(
    tmp_path: Path,
) -> None:
    write_npm_lock(tmp_path, make_tarball(tmp_path / "origin"))
    (tmp_path / "uv.lock").mkdir()
    before = _open_fd_count()
    assert [a.manager for a in locked_artifacts(tmp_path, PLATFORM)] == ["npm"]
    assert _open_fd_count() == before


def test_a_digest_with_a_trailing_newline_is_no_pin(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nwheels = [{ url = "https://f/b-1-py3-none-any.whl", '
        f'hash = "sha256:{"a" * 64}\\n" }}]\n'
    )
    assert locked_artifacts(tmp_path, PLATFORM) == []


# -- integrity -----------------------------------------------------------------------


def test_a_corrupt_blob_is_removed_and_missed(tmp_path: Path) -> None:
    wheel = make_wheel(tmp_path / "origin")
    cache = DepCache(tmp_path / "store")
    stored(cache, SCOPE, tmp_path, wheel)
    blob = cache.blob_path(SCOPE, "sha256", sha256(wheel))
    blob.chmod(0o600)
    blob.write_bytes(b"tampered")
    ws = tmp_path / "task"
    write_uv_lock(ws, wheel)
    p = cache.prepare(SCOPE, ws, attempt_scratch(cache, "s"))
    assert (len(p.report.hits), len(p.report.integrity_failures)) == (0, 1)
    assert not blob.exists()
    assert list(p.wheelhouse.iterdir()) == []


def test_harvest_admits_only_pinned_bytes_and_never_follows_symlinks(
    tmp_path: Path,
) -> None:
    wheel = make_wheel(tmp_path / "origin")
    cache = DepCache(tmp_path / "store")
    ws = tmp_path / "task"
    write_uv_lock(ws, wheel)
    p = cache.prepare(SCOPE, ws, attempt_scratch(cache, "s"))
    # Wrong bytes under the pinned name, an unpinned file, a symlink to the real
    # wheel outside the scratch directory, and a FIFO.
    (p.wheelhouse / wheel.name).write_bytes(b"not the wheel")
    (p.pip_cache / "other.body").write_bytes(b"unpinned")
    (p.npm_cache / "link").symlink_to(wheel)
    os.mkfifo(p.dir / "fifo")
    result = cache.harvest(p, ws)
    assert result.admitted == 0
    assert not cache.blob_path(SCOPE, "sha256", sha256(wheel)).exists()


def test_a_task_rewriting_its_lockfile_cannot_poison_another_digest(
    tmp_path: Path,
) -> None:
    """A task may pin whatever it likes, but a blob is stored under its own digest,
    so it is only ever served to a lockfile that pins exactly those bytes."""
    good = make_wheel(tmp_path / "good")
    evil = make_wheel(tmp_path / "evil", version="1.0.0")
    evil.write_bytes(evil.read_bytes() + b"\0")  # same filename, other bytes
    cache = DepCache(tmp_path / "store")
    ws = tmp_path / "attacker"
    write_uv_lock(ws, evil)
    p = cache.prepare(SCOPE, ws, attempt_scratch(cache, "s"))
    shutil.copy(evil, p.wheelhouse)
    assert cache.harvest(p, ws).admitted == 1
    victim = tmp_path / "victim"
    write_uv_lock(victim, good)
    v = cache.prepare(SCOPE, victim, attempt_scratch(cache, "v"))
    assert (len(v.report.hits), len(v.report.misses)) == (0, 1)


# -- concurrency, quota and eviction -------------------------------------------------


def test_concurrent_writers_leave_one_verified_blob_per_digest(tmp_path: Path) -> None:
    wheels = [make_wheel(tmp_path / "origin", f"pkg{i}") for i in range(4)]
    cache = DepCache(tmp_path / "store")

    def one(n: int) -> int:
        ws = tmp_path / f"ws{n}"
        write_uv_lock(ws, *wheels)
        p = cache.prepare(SCOPE, ws, attempt_scratch(cache, str(n)))
        for w in wheels:
            shutil.copy(w, p.wheelhouse)
        admitted = cache.harvest(p, ws).admitted
        cache.discard_attempt(p.dir)
        return admitted

    with ThreadPoolExecutor(8) as pool:
        admitted = list(pool.map(one, range(8)))

    assert sum(admitted) >= len(wheels)  # each digest admitted at least once
    for w in wheels:
        assert sha256(cache.blob_path(SCOPE, "sha256", sha256(w))) == sha256(w)
    assert list((cache.scope_dir(SCOPE) / "tmp").iterdir()) == []


def test_quota_evicts_least_recently_used_and_caps_one_blob(tmp_path: Path) -> None:
    wheels = [make_wheel(tmp_path / "origin", f"pkg{i}") for i in range(3)]
    size = max(w.stat().st_size for w in wheels)
    cache = DepCache(tmp_path / "store", max_bytes=2 * size)
    for i, w in enumerate(wheels):
        stored(cache, SCOPE, tmp_path, w)
        blob = cache.blob_path(SCOPE, "sha256", sha256(w))
        os.utime(blob, (1000 + i, 1000 + i))  # deterministic recency
    left = [cache.blob_path(SCOPE, "sha256", sha256(w)).exists() for w in wheels]
    assert left == [False, True, True]

    small = DepCache(tmp_path / "store2", max_blob_bytes=size - 1)
    ws = tmp_path / "big"
    write_uv_lock(ws, wheels[0])
    p = small.prepare(SCOPE, ws, attempt_scratch(small, "sbig"))
    shutil.copy(wheels[0], p.wheelhouse)
    assert small.harvest(p, ws).admitted == 0

    # a blob larger than the whole quota must not flush the scope to make room
    big = tmp_path / "origin" / wheels[0].name.replace("pkg0", "huge")
    big.write_bytes(b"x" * (2 * size + 1))
    write_uv_lock(ws, big)
    p = cache.prepare(SCOPE, ws, attempt_scratch(cache, "shuge"))
    shutil.copy(big, p.wheelhouse)
    done = cache.harvest(p, ws)
    assert (done.admitted, done.evicted) == (0, 0)


def test_the_store_may_not_overlap_the_mounted_workspaces_root(tmp_path: Path) -> None:
    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    assert from_env({}, str(root)) is None
    for bad in (root, root / "cache", tmp_path):
        with pytest.raises(ValueError, match="must not overlap"):
            from_env({"ARGUS_DEP_CACHE_DIR": str(bad)}, str(root))
    ok = from_env({"ARGUS_DEP_CACHE_DIR": str(tmp_path / "dep-cache")}, str(root))
    assert ok is not None


# -- host store trust (dependency-cache spec 3.7) ------------------------------------


def _private_store(tmp_path: Path, name: str = "store") -> Path:
    store = tmp_path / name
    store.mkdir(mode=0o700)
    return store


def test_host_trust_is_revalidated_and_reuse_still_hits(tmp_path: Path) -> None:
    wheel = make_wheel(tmp_path / "origin")
    cache = DepCache(_private_store(tmp_path))
    stored(cache, SCOPE, tmp_path, wheel)
    ws = tmp_path / "task"
    write_uv_lock(ws, wheel)
    assert len(cache.prepare(SCOPE, ws, attempt_scratch(cache, "s1")).report.hits) == 1
    assert len(cache.prepare(SCOPE, ws, attempt_scratch(cache, "s2")).report.hits) == 1


@pytest.mark.parametrize("mode", [0o777, 0o1777])
def test_a_world_writable_ancestor_refuses_the_store(tmp_path: Path, mode: int) -> None:
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o700)
    hostile = safe / "hostile"
    hostile.mkdir()
    hostile.chmod(mode)
    store = hostile / "store"
    store.mkdir(mode=0o700)
    cache = DepCache(store)
    ws = tmp_path / "ws"
    write_uv_lock(ws, make_wheel(tmp_path / "origin"))
    with pytest.raises(StoreUntrusted, match="ancestor"):
        cache.prepare(SCOPE, ws, attempt_scratch(cache, "t"))


def test_a_symlinked_store_root_refuses_use(tmp_path: Path) -> None:
    real = _private_store(tmp_path, "real")
    link = tmp_path / "store-link"
    link.symlink_to(real)
    cache = DepCache(link)
    with pytest.raises(StoreUntrusted, match="symbolic link"):
        cache.prepare(SCOPE, None, attempt_scratch(cache, "t"))


def test_a_non_private_scopes_directory_refuses_use(tmp_path: Path) -> None:
    store = _private_store(tmp_path)
    (store / "scopes").mkdir(mode=0o755)
    cache = DepCache(store)
    ws = tmp_path / "ws"
    write_uv_lock(ws, make_wheel(tmp_path / "origin"))
    with pytest.raises(StoreUntrusted, match="scopes"):
        cache.prepare(SCOPE, ws, attempt_scratch(cache, "t"))


def test_a_symlinked_scope_directory_refuses_store_use(tmp_path: Path) -> None:
    wheel = make_wheel(tmp_path / "origin")
    store = _private_store(tmp_path)
    cache = DepCache(store)
    stored(cache, SCOPE, tmp_path, wheel)
    base = cache.scope_dir(SCOPE)
    real = base.rename(tmp_path / "scope-backing")
    base.symlink_to(real)
    ws = tmp_path / "task"
    write_uv_lock(ws, wheel)
    with pytest.raises(StoreUntrusted, match="scope"):
        cache.prepare(SCOPE, ws, attempt_scratch(cache, "t"))


def test_workspace_overlap_is_rechecked_on_store_use(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir(mode=0o700)
    store = ws_root / "dep"
    store.mkdir(mode=0o700)
    cache = DepCache(store, workspaces_root=ws_root)
    with pytest.raises(StoreUntrusted, match="overlap"):
        cache.prepare(SCOPE, ws_root / "task", attempt_scratch(cache, "t"))


def test_scratch_outside_the_store_root_is_refused(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    with pytest.raises(StoreUntrusted, match="escaped"):
        cache.prepare(SCOPE, None, tmp_path / "elsewhere")


def test_reclaim_refuses_an_untrusted_layout(tmp_path: Path) -> None:
    store = _private_store(tmp_path)
    (store / "scopes").mkdir(mode=0o755)
    cache = DepCache(store)
    with pytest.raises(StoreUntrusted, match="scopes"):
        cache.reclaim(need_bytes=0, max_items=1, max_bytes=1, dry_run=True)


@pytest.mark.parametrize("fault", ["readable by others", "linked lock"])
def test_reclaim_skips_an_untrusted_scope_and_goes_on(
    tmp_path: Path, fault: str
) -> None:
    wheel = make_wheel(tmp_path / "origin")
    cache = DepCache(_private_store(tmp_path))
    other = DepScope("other-project", "orchestrator", PLATFORM)
    bad, good = sorted((SCOPE, other), key=lambda s: s.key)
    for scope in (bad, good):
        stored(cache, scope, tmp_path, wheel)
        os.utime(cache.blob_path(scope, "sha256", sha256(wheel)), (1, 1))
    if fault == "linked lock":
        (cache.scope_dir(bad) / ".lock").unlink()
        (cache.scope_dir(bad) / ".lock").symlink_to(tmp_path / "elsewhere")
    else:
        cache.scope_dir(bad).chmod(0o755)
    out = cache.reclaim(need_bytes=2**40, max_items=9, max_bytes=2**40, dry_run=False)
    assert (out.items, out.unknown) == (1, 1)
    assert cache.blob_path(bad, "sha256", sha256(wheel)).exists()
    assert not cache.blob_path(good, "sha256", sha256(wheel)).exists()


@pytest.mark.parametrize("linked", ["blobs", "blobs/sha256"])
@pytest.mark.parametrize("action", ["harvest", "reclaim"])
def test_a_linked_blob_directory_never_redirects_removal_or_admission(
    tmp_path: Path, action: str, linked: str
) -> None:
    old, new = (make_wheel(tmp_path / "origin", f"pkg{i}") for i in range(2))
    cache = DepCache(_private_store(tmp_path), max_bytes=old.stat().st_size)
    other = DepScope("other-project", "orchestrator", PLATFORM)
    for scope in (SCOPE, other):
        stored(cache, scope, tmp_path, old)
    outside = tmp_path / "outside"
    link = cache.scope_dir(SCOPE) / linked
    link.rename(outside)
    link.symlink_to(outside)
    before = {f: f.read_bytes() for f in outside.rglob("*") if f.is_file()}
    assert before

    if action == "harvest":
        ws = tmp_path / "ws"
        write_uv_lock(ws, new)
        p = cache.prepare(SCOPE, ws, attempt_scratch(cache, "next"))
        shutil.copy(new, p.wheelhouse)
        with contextlib.suppress(OSError):  # the caller logs it; nothing is admitted
            cache.harvest(p, ws)
        assert not list((cache.scope_dir(SCOPE) / "tmp").iterdir())
    else:
        cache.reclaim(need_bytes=2**40, max_items=9, max_bytes=2**40, dry_run=False)
        # the neighbouring scope is still reclaimed
        assert not cache.blob_path(other, "sha256", sha256(old)).exists()
    assert {f: f.read_bytes() for f in outside.rglob("*") if f.is_file()} == before


def test_a_foreign_owned_0755_ancestor_refuses_the_store(tmp_path: Path) -> None:
    if os.getuid() == 0:
        pytest.skip(reason="root cannot test foreign-owned ancestors this way")
    foreign = tmp_path / "foreign"
    foreign.mkdir(mode=0o755)
    try:
        os.chown(foreign, 65534, os.getgid())
    except OSError:
        pytest.skip(reason="cannot chown a foreign-owned directory for this test")
    store = foreign / "store"
    store.mkdir(mode=0o700)
    cache = DepCache(store)
    ws = tmp_path / "ws"
    write_uv_lock(ws, make_wheel(tmp_path / "origin"))
    with pytest.raises(StoreUntrusted, match="another user"):
        cache.prepare(SCOPE, ws, attempt_scratch(cache, "t"))


def test_a_system_owned_parent_allows_creating_the_store(tmp_path: Path) -> None:
    if os.getuid() == 0:
        pytest.skip(reason="root-owned store checks differ when the worker is root")
    parent = tmp_path / "system-parent"
    parent.mkdir(mode=0o755)
    os.chmod(parent, 0o755)
    store = parent / "new-store"
    cache = DepCache(store)
    ws = tmp_path / "ws"
    write_uv_lock(ws, make_wheel(tmp_path / "origin"))
    cache.prepare(SCOPE, ws, attempt_scratch(cache, "t"))
    assert store.is_dir() and (store.stat().st_mode & 0o077) == 0


def test_workspace_symlink_alias_is_detected_as_overlap(tmp_path: Path) -> None:
    real_ws = tmp_path / "real-ws"
    real_ws.mkdir(mode=0o700)
    alias = tmp_path / "alias-ws"
    alias.symlink_to(real_ws)
    store = real_ws / "dep"
    with pytest.raises(ValueError, match="overlap"):
        from_env({"ARGUS_DEP_CACHE_DIR": str(store)}, str(alias))


def test_dotdot_in_config_paths_is_rejected_at_start(tmp_path: Path) -> None:
    root = tmp_path / "workspaces"
    root.mkdir()
    with pytest.raises(ValueError, match="must not contain"):
        from_env(
            {"ARGUS_DEP_CACHE_DIR": str(root) + "/../evil-cache"},
            str(root),
        )


def test_production_shaped_scratch_survives_a_child_symlink(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "secret").write_text("gone\n")
    cache = DepCache(_private_store(tmp_path))
    scratch = attempt_scratch(cache, "argus-inst-1-t1-1")
    cache.prepare(SCOPE, None, scratch)
    (scratch / "trap").symlink_to(victim)
    cache.discard_dir(scratch)
    assert scratch.exists() is False
    assert (victim / "secret").read_text() == "gone\n"


def test_discard_refuses_lexical_traversal(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    evil = tmp_path / "evil"
    evil.mkdir()
    (evil / "marker").write_text("x\n")
    traversal = cache.root / "scratch" / "inst-1" / ".." / ".." / "evil"
    with pytest.raises(StoreUntrusted):
        cache.discard_dir(traversal)


def test_from_env_allows_a_workspaces_root_that_does_not_exist_yet(
    tmp_path: Path,
) -> None:
    store = tmp_path / "dep-cache"
    ws = tmp_path / "future-workspaces"
    cache = from_env({"ARGUS_DEP_CACHE_DIR": str(store)}, str(ws))
    assert cache is not None


def _open_fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_a_missing_store_ancestor_raises_store_untrusted(tmp_path: Path) -> None:
    store = tmp_path / "nope" / "also-missing" / "store"
    cache = DepCache(store)
    with pytest.raises(StoreUntrusted, match="ancestor does not exist"):
        cache.use_store()


def test_prep_container_absolute_symlinks_map_to_the_host_store(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "8" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    archive = cache_dir / "archive-v0" / "abcd"
    archive.mkdir(parents=True, mode=0o755)
    (archive / "blob").write_bytes(b"from-container")
    link = cache_dir / "wheels-v6" / "pypi" / "pkg"
    link.parent.mkdir(parents=True, mode=0o755)
    link.symlink_to("/prep/out/cache/archive-v0/abcd/blob")
    rel = cache.prep_store_relpath(published, "cache")
    dest = attempt_scratch(cache, "container-abs") / "cache"
    cache.link_prep_store(rel, dest)
    assert dest.joinpath("wheels-v6/pypi/pkg").read_bytes() == b"from-container"


def test_a_symlink_to_the_store_root_resolves_without_error(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "7" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    cache_dir.mkdir(mode=0o700)
    (cache_dir / "marker").write_text("root\n")
    (cache_dir / "sub").mkdir(mode=0o700)
    (cache_dir / "sub" / "up").symlink_to("..")
    cache.prep_store_relpath(published, "cache")


def test_prep_store_symlink_cycles_are_rejected(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "0" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    cache_dir.mkdir(mode=0o700)
    (cache_dir / "a").symlink_to("b")
    (cache_dir / "b").symlink_to("a")
    with pytest.raises(StoreUntrusted, match="cycle"):
        cache.prep_store_relpath(published, "cache")


def test_nested_directory_symlinks_resolve_in_store(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "1" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    real = cache_dir / "archive-v0" / "deadbeef"
    real.mkdir(parents=True, mode=0o755)
    (real / "blob").write_bytes(b"via-alias")
    (cache_dir / "alias").symlink_to("archive-v0/deadbeef")
    link = cache_dir / "wheels-v3" / "pypi" / "pkg"
    link.parent.mkdir(parents=True, mode=0o755)
    link.symlink_to("../../archive-v0/deadbeef/blob")
    rel = cache.prep_store_relpath(published, "cache")
    dest = attempt_scratch(cache, "nested") / "cache"
    cache.link_prep_store(rel, dest)
    assert dest.joinpath("wheels-v3/pypi/pkg").read_bytes() == b"via-alias"


def test_directory_alias_symlink_chains_validate_copy_and_resolve(
    tmp_path: Path,
) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "2" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    real = cache_dir / "real"
    (real / "nested").mkdir(parents=True, mode=0o755)
    (real / "nested" / "f").write_bytes(b"via-alias-chain")
    (cache_dir / "alias").symlink_to("real")
    wheels = cache_dir / "wheels"
    wheels.mkdir(mode=0o755)
    (wheels / "via-alias").symlink_to("../alias/nested/f")
    rel = cache.prep_store_relpath(published, "cache")
    dest = attempt_scratch(cache, "alias-chain") / "cache"
    cache.link_prep_store(rel, dest)
    assert dest.joinpath("wheels/via-alias").read_bytes() == b"via-alias-chain"
    src_stat = (cache_dir / "real" / "nested" / "f").stat()
    copy_stat = (dest / "real" / "nested" / "f").stat()
    assert stat.S_IMODE(copy_stat.st_mode) == _session_mount_mode(
        src_stat, is_dir=False
    )


def test_discard_attempt_refuses_broad_paths_and_never_follows_links(
    tmp_path: Path,
) -> None:
    cache = DepCache(_private_store(tmp_path))
    cache.use_store()
    scratch_inst = cache.root / "scratch" / "inst-1"
    attempt = scratch_inst / "probe"
    cache._mkdir_private(scratch_inst)
    cache._mkdir_private(attempt)
    with pytest.raises(StoreUntrusted, match="too broad"):
        cache.discard_attempt(scratch_inst)
    with pytest.raises(StoreUntrusted):
        cache.discard_attempt(cache.root / "preps")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("keep")
    (attempt / "escape").symlink_to(outside)
    locked = attempt / "cache" / "locked"
    locked.mkdir(parents=True)
    (locked / "f").write_text("x")
    locked.chmod(0)  # worker-owned and unreadable: fixed through its own fd
    assert cache.discard_attempt(attempt) == frozenset()
    assert not attempt.exists()
    assert (outside / "f").read_text() == "keep"
    attempt.parent.mkdir(exist_ok=True)
    attempt.symlink_to(outside)  # the attempt dir itself swapped for a link
    assert (
        cache.discard_attempt(attempt) == frozenset()
    )  # the link goes, not its target
    assert not attempt.is_symlink()
    assert (outside / "f").read_text() == "keep"


def _attempt_dir(cache: DepCache, name: str = "probe") -> Path:
    cache.use_store()
    attempt = attempt_scratch(cache, name)
    cache._mkdir_private(attempt)
    return attempt


def dig(top: Path, depth: int) -> None:
    """Directories nested `depth` deep below `top`."""
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
    for _ in range(depth):
        os.mkdir("d", dir_fd=fd)
        child = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
        os.close(fd)
        fd = child
    os.close(os.open("f", os.O_WRONLY | os.O_CREAT, dir_fd=fd))
    os.close(fd)


@pytest.mark.parametrize("remove", ["discard_attempt", "discard_dir"])
def test_a_tree_of_any_depth_is_removed_with_few_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remove: str
) -> None:
    cache = DepCache(_private_store(tmp_path))
    attempt = _attempt_dir(cache)
    dig(attempt, 1500)
    (attempt / "sibling").write_bytes(b"x" * 64 * 1024)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (_open_fd_count() + 64, hard))
    monkeypatch.setattr(depcache, "_MEASURE_DEPTH", 16)
    try:
        assert cache.scratch_bytes(attempt) >= 64 * 1024  # and measured, up to there
        getattr(cache, remove)(attempt)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert not attempt.exists()


@pytest.mark.skipif(os.getuid() == 0, reason="root bypasses permission checks")
@pytest.mark.parametrize("mode", [0o500, 0o400, 0o000])
def test_removal_reports_another_owners_debris_and_takes_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    """A directory the worker may not repair stands in for another uid's."""
    cache = DepCache(_private_store(tmp_path))
    attempt = _attempt_dir(cache)
    foreign = attempt / "a" / "foreign"
    for path in (foreign / "deep", attempt / "a" / "z" / "deep", attempt / "0"):
        path.mkdir(parents=True)
        (path / "f").write_text("x")
    foreign.chmod(mode)
    ino, owns = foreign.stat().st_ino, depcache._worker_owns
    monkeypatch.setattr(
        depcache, "_worker_owns", lambda st: st.st_ino != ino and owns(st)
    )
    assert cache.discard_attempt(attempt) == {(os.getuid(), os.getgid())}
    assert [p.name for p in attempt.iterdir()] == ["a"]
    assert [p.name for p in (attempt / "a").iterdir()] == ["foreign"]
    with pytest.raises(PermissionError):  # a plain removal says so, it never claims it
        cache.discard_dir(attempt)
    foreign.chmod(0o700)


def test_removal_never_climbs_into_a_directory_it_did_not_come_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = DepCache(_private_store(tmp_path))
    attempt = _attempt_dir(cache)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (attempt / "a" / "b").mkdir(parents=True)
    (attempt / "a" / "b" / "last").write_text("x")
    real = os.unlink

    def moved(name: str, *, dir_fd: int) -> None:
        real(name, dir_fd=dir_fd)
        (attempt / "a" / "b").rename(outside / "b")  # while the removal is inside it

    monkeypatch.setattr(depcache.os, "unlink", moved)
    with pytest.raises(StoreUntrusted):
        cache.discard_attempt(attempt)
    assert (outside / "keep").read_text() == "keep"


def test_quarantine_moves_an_attempt_intact_and_refuses_bad_paths(
    tmp_path: Path,
) -> None:
    cache = DepCache(_private_store(tmp_path))
    cache.use_store()
    inst = cache.root / "scratch" / "inst-1"
    attempt = inst / "probe"
    cache._mkdir_private(inst)
    cache._mkdir_private(attempt)
    (attempt / "f").write_text("data")
    moved = cache.quarantine_attempt(attempt, "argus-c1")
    assert moved is not None and (moved / "f").read_text() == "data"
    assert not attempt.exists()
    assert cache.quarantine_keys("inst-1") == ["argus-c1"]
    assert cache.quarantine_entries("inst-1", "argus-c1") == [moved]
    assert cache.quarantine_attempt(attempt, "argus-c1") is None  # already gone
    with pytest.raises(StoreUntrusted):  # only scratch attempts move
        cache.quarantine_attempt(moved, "argus-c1")
    outside = tmp_path / "outside"
    outside.mkdir()
    link = inst / "linked"
    link.symlink_to(outside)
    with pytest.raises(OSError):  # a swapped-in link is never renamed or followed
        cache.quarantine_attempt(link, "argus-c1")
    with pytest.raises(StoreUntrusted):
        cache.quarantine_attempt(attempt, "../escape")
    assert cache.discard_attempt(moved) == frozenset()  # quarantine entries purge
    cache.drop_quarantine_key("inst-1", "argus-c1")
    assert cache.quarantine_keys("inst-1") == []
    assert outside.is_dir()


def test_fence_is_an_atomic_rename_that_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = DepCache(_private_store(tmp_path))
    cache.use_store()
    inst = cache.root / "scratch" / "inst-1"
    cache._mkdir_private(inst)
    t1, t2 = "a" * 32, "b" * 32

    def make(name: str) -> Path:
        path = inst / name
        cache._mkdir_private(path)
        (path / "f").write_text(name)
        return path

    attempt = make("probe")
    fenced = cache.fence_begin(attempt, "key1", t1)  # scratch -> quarantine, fenced
    assert not attempt.exists() and (fenced / "f").read_text() == "probe"
    assert cache.fence_token(fenced) == t1
    assert cache.quarantine_entries("inst-1", "key1") == [fenced]
    with pytest.raises(StoreUntrusted):  # one fence at a time
        cache.fence_begin(fenced, "key1", t2)
    with pytest.raises(StoreUntrusted):
        cache.fence_end(fenced, t2)  # wrong token
    plain = cache.fence_end(fenced, t1)
    assert cache.fence_token(plain) is None and (plain / "f").read_text() == "probe"
    again = cache.fence_begin(plain, "key1", t2)  # an entry is fenced in place
    assert again.parent == plain.parent and cache.fence_token(again) == t2
    assert cache.fence_token(Path("/x/entry.f-nothex")) == "unreadable"
    with pytest.raises(StoreUntrusted):
        cache.fence_begin(make("other"), "key1", "not-a-token")

    # a failure while persisting leaves nothing fenced and nothing moved
    real_rename, real_fsync = os.rename, os.fsync

    def bad_rename(src: object, dst: object, **kw: object) -> None:
        raise OSError(5, "EIO")

    victim = make("victim")
    monkeypatch.setattr(os, "rename", bad_rename)
    with pytest.raises(OSError, match="EIO"):
        cache.fence_begin(victim, "key1", t1)
    monkeypatch.setattr(os, "rename", real_rename)
    assert (victim / "f").read_text() == "victim"

    def bad_fsync(fd: int) -> None:
        raise OSError(5, "EIO")

    monkeypatch.setattr(os, "fsync", bad_fsync)
    with pytest.raises(OSError, match="EIO"):
        cache.fence_begin(victim, "key1", t1)  # renamed, then undone
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert (victim / "f").read_text() == "victim"
    assert cache.quarantine_entries("inst-1", "key1") == [again]
    with pytest.raises(OSError):  # the entry itself, fenced in place, also rolls back
        monkeypatch.setattr(os, "fsync", bad_fsync)
        try:
            cache.fence_begin(cache.fence_end(again, t2), "key1", t1)
        finally:
            monkeypatch.setattr(os, "fsync", real_fsync)
    (kept,) = cache.quarantine_entries("inst-1", "key1")
    assert cache.fence_token(kept) is None and (kept / "f").read_text() == "probe"


def test_read_json_under_store_closes_every_fd_on_malformed_json(
    tmp_path: Path,
) -> None:
    cache = DepCache(_private_store(tmp_path))
    cache.use_store()
    folder = cache.root / "preps"
    cache._mkdir_private(folder)
    good = folder / "good.json"
    good.write_text('{"a": 1}')
    assert cache.read_json_under_store(good, what="meta") == {"a": 1}
    bad_files = {
        "garbage": b"{not json",
        "list": b"[1, 2]",
        "binary": b"\xff\xfe\x00",
        "empty": b"",
    }
    for name, content in bad_files.items():
        (folder / f"{name}.json").write_bytes(content)
    before = sorted(os.listdir("/proc/self/fd"))
    for _ in range(50):
        for name in bad_files:
            with pytest.raises(StoreUntrusted):
                cache.read_json_under_store(folder / f"{name}.json", what="meta")
    assert sorted(os.listdir("/proc/self/fd")) == before


def test_session_mount_mode_widens_group_and_other_bits() -> None:
    plain = os.stat_result((0o100644, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    exec_file = os.stat_result((0o100755, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    private_dir = os.stat_result((0o040700, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    assert _session_mount_mode(plain, is_dir=False) == 0o666
    assert _session_mount_mode(exec_file, is_dir=False) == 0o777
    assert _session_mount_mode(private_dir, is_dir=True) == 0o777


def test_literal_dir_open_failures_do_not_leak_fds(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "4" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    cache_dir.mkdir(mode=0o700)
    (cache_dir / "a").symlink_to("b")
    (cache_dir / "b").symlink_to("a")
    baseline = _open_fd_count()
    for _ in range(40):
        with pytest.raises(StoreUntrusted):
            cache.prep_store_relpath(published, "cache")
    assert _open_fd_count() <= baseline + 3


def test_contained_uv_style_symlinks_validate_copy_and_resolve(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "c" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    archive = cache_dir / "archive-v0" / "deadbeef"
    archive.mkdir(parents=True, mode=0o755)
    (archive / "blob").write_bytes(b"wheel-bytes")
    wheel = cache_dir / "wheels-v3" / "pypi" / "x" / "X.whl"
    wheel.parent.mkdir(parents=True, mode=0o755)
    wheel.symlink_to("../../../archive-v0/deadbeef/blob")
    rel = cache.prep_store_relpath(published, "cache")
    dest = attempt_scratch(cache, "uv-symlink") / "cache"
    cache.link_prep_store(rel, dest)
    assert (dest / "wheels-v3" / "pypi" / "x" / "X.whl").read_bytes() == b"wheel-bytes"


@pytest.mark.parametrize(
    "target,match",
    [
        ("/etc/passwd", "escapes"),
        ("../../../outside", "escapes"),
        ("missing-file", "missing"),
    ],
)
def test_prep_store_symlinks_outside_policy_are_rejected(
    tmp_path: Path, target: str, match: str
) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "d" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    cache_dir.mkdir(mode=0o700)
    (cache_dir / "link").symlink_to(target)
    with pytest.raises(StoreUntrusted, match=match):
        cache.prep_store_relpath(published, "cache")


def test_prep_store_special_files_are_rejected(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "e" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    cache_dir.mkdir(mode=0o700)
    os.mkfifo(cache_dir / "evil", mode=0o600)
    with pytest.raises(StoreUntrusted, match="special file"):
        cache.prep_store_relpath(published, "cache")


def test_mkdir_private_rejected_deep_paths_do_not_leak_fds(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    root = cache.root / "scratch" / "inst-1"
    root.mkdir(parents=True, mode=0o700)
    trap = root / "trap"
    backing = tmp_path / "trap-backing"
    backing.mkdir()
    trap.mkdir()
    trap.rename(backing)
    (root / "trap").symlink_to(backing)
    target = root / "trap" / "child" / "leaf"
    baseline = _open_fd_count()
    for _ in range(50):
        with pytest.raises(StoreUntrusted):
            cache._mkdir_private(target)
    assert _open_fd_count() <= baseline + 3


def test_mkdir_private_concurrent_rejection_does_not_grow_fds(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    root = cache.root / "scratch" / "inst-1"
    root.mkdir(parents=True, mode=0o700)
    trap = root / "trap"
    backing = tmp_path / "trap-backing-2"
    backing.mkdir()
    trap.mkdir()
    trap.rename(backing)
    (root / "trap").symlink_to(backing)
    target = root / "trap" / "child"

    def once() -> None:
        with pytest.raises(StoreUntrusted):
            cache._mkdir_private(target)

    baseline = _open_fd_count()
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: once(), range(80)))
    assert _open_fd_count() <= baseline + 5


@needs_uv
def test_a_real_uv_cache_symlinks_stay_usable_after_prep_copy(tmp_path: Path) -> None:
    seed_ws = tmp_path / "seed-ws"
    seed_ws.mkdir()
    (seed_ws / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["packaging"]\n\n[tool.uv]\npackage = false\n'
    )
    lock = subprocess.run(["uv", "lock"], cwd=seed_ws, capture_output=True, text=True)
    assert lock.returncode == 0, lock.stderr
    (tmp_path / "dep").mkdir(mode=0o700)
    cache = DepCache(_private_store(tmp_path / "dep"))
    digest = "f" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    uv_cache = published / "cache"
    uv_cache.mkdir(mode=0o700)
    seed = subprocess.run(
        ["uv", "sync", "--cache-dir", str(uv_cache)],
        cwd=seed_ws,
        capture_output=True,
        text=True,
        env={**os.environ, "UV_CACHE_DIR": str(uv_cache)},
    )
    assert seed.returncode == 0, seed.stderr
    assert any(p.is_symlink() for p in uv_cache.rglob("*")), "uv cache symlinks"
    rel = cache.prep_store_relpath(published, "cache")
    dest = attempt_scratch(cache, "uv-real") / "cache"
    cache.link_prep_store(rel, dest)
    offline_ws = tmp_path / "offline-ws"
    shutil.copytree(seed_ws, offline_ws)
    shutil.rmtree(offline_ws / ".venv", ignore_errors=True)
    empty = tmp_path / "empty-cache"
    empty.mkdir()
    fail = subprocess.run(
        ["uv", "sync", "--frozen", "--offline", "--cache-dir", str(empty)],
        cwd=offline_ws,
        capture_output=True,
        text=True,
        env={**os.environ, "UV_CACHE_DIR": str(empty)},
    )
    assert fail.returncode != 0, fail.stdout
    ok = subprocess.run(
        ["uv", "sync", "--frozen", "--offline", "--cache-dir", str(dest)],
        cwd=offline_ws,
        capture_output=True,
        text=True,
        env={**os.environ, "UV_CACHE_DIR": str(dest)},
    )
    assert ok.returncode == 0, ok.stderr
    run = subprocess.run(
        ["uv", "run", "--frozen", "--offline", "python", "-c", "import packaging"],
        cwd=offline_ws,
        capture_output=True,
        text=True,
        env={**os.environ, "UV_CACHE_DIR": str(dest)},
    )
    assert run.returncode == 0, run.stderr


def test_link_prep_store_preserves_and_runs_an_executable(tmp_path: Path) -> None:
    cache = DepCache(_private_store(tmp_path))
    digest = "a" * 64
    published = cache.root / "preps" / SCOPE.key / "uv" / digest
    published.mkdir(parents=True, mode=0o700)
    path = published
    while path != cache.root:
        os.chmod(path, 0o700)
        path = path.parent
    cache_dir = published / "cache"
    cache_dir.mkdir(mode=0o700)
    tool = cache_dir / "bin" / "uv"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nprintf link-copy-exec\n")
    os.chmod(tool, 0o755)
    rel = cache.prep_store_relpath(published, "cache")
    dest = attempt_scratch(cache, "copy") / "cache"
    cache.link_prep_store(rel, dest)
    copied = dest / "bin" / "uv"
    assert copied.stat().st_mode & 0o111
    out = subprocess.run([str(copied)], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "link-copy-exec"


def test_repeated_missing_blob_materialize_does_not_leak_fds(
    tmp_path: Path,
) -> None:
    cache = DepCache(_private_store(tmp_path))
    ws = tmp_path / "ws"
    write_uv_lock(ws, make_wheel(tmp_path / "origin"))
    baseline = _open_fd_count()
    for i in range(60):
        prepared = cache.prepare(SCOPE, ws, attempt_scratch(cache, f"m{i}"))
        assert prepared.report.misses and not prepared.report.hits
        cache.discard_attempt(prepared.dir)
    assert _open_fd_count() <= baseline + 3


def test_prepare_refuses_blob_symlink_fifo_and_reads_a_legitimate_blob(
    tmp_path: Path,
) -> None:
    wheel = make_wheel(tmp_path / "origin")
    cache = DepCache(_private_store(tmp_path))
    ws = tmp_path / "ws"
    write_uv_lock(ws, wheel)
    seed = cache.prepare(SCOPE, ws, attempt_scratch(cache, "seed"))
    shutil.copy(wheel, seed.wheelhouse)
    cache.harvest(seed, ws)
    cache.discard_attempt(seed.dir)
    blob = cache.blob_path(SCOPE, "sha256", sha256(wheel))
    assert blob.is_file()
    payload = blob.read_bytes()

    blob.unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "wheel.whl").write_bytes(payload)
    blob.symlink_to(outside / "wheel.whl")
    miss = cache.prepare(SCOPE, ws, attempt_scratch(cache, "symlink"))
    assert miss.report.hits == [] and len(miss.report.misses) == 1

    blob.unlink()
    os.mkfifo(blob, mode=0o600)
    fifo = cache.prepare(SCOPE, ws, attempt_scratch(cache, "fifo"))
    assert fifo.report.hits == [] and len(fifo.report.misses) == 1

    blob.unlink()
    blob.write_bytes(payload)
    os.chmod(blob, 0o400)
    hit = cache.prepare(SCOPE, ws, attempt_scratch(cache, "hit"))
    assert len(hit.report.hits) == 1 and hit.report.misses == []


def test_prepare_misses_when_an_intermediate_blob_directory_is_a_symlink_outside(
    tmp_path: Path,
) -> None:
    wheel = make_wheel(tmp_path / "origin")
    cache = DepCache(_private_store(tmp_path))
    ws = tmp_path / "ws"
    write_uv_lock(ws, wheel)
    seed = cache.prepare(SCOPE, ws, attempt_scratch(cache, "seed"))
    shutil.copy(wheel, seed.wheelhouse)
    cache.harvest(seed, ws)
    cache.discard_attempt(seed.dir)
    blob = cache.blob_path(SCOPE, "sha256", sha256(wheel))
    algo_dir = blob.parent
    backing = tmp_path / "backing-sha256"
    algo_dir.rename(backing)
    outside = tmp_path / "outside-sha256"
    shutil.copytree(backing, outside)
    algo_dir.symlink_to(outside)
    got = cache.prepare(SCOPE, ws, attempt_scratch(cache, "escape"))
    assert got.report.hits == [] and len(got.report.misses) == 1


@pytest.mark.skipif(os.getuid() != 0, reason="requires a root worker process")
def test_a_root_worker_refuses_the_dependency_cache(tmp_path: Path) -> None:
    with pytest.raises(StoreUntrusted, match="unsupported when run as root"):
        DepCache(_private_store(tmp_path))


def test_a_root_owned_store_refuses_a_non_root_worker(tmp_path: Path) -> None:
    if os.getuid() == 0:
        pytest.skip(reason="root-owned store contract applies only to non-root workers")
    store = _private_store(tmp_path)
    try:
        os.chown(store, 0, 0)
    except OSError:
        pytest.skip(reason="cannot chown the store to root for this test")
    cache = DepCache(store)
    ws = tmp_path / "ws"
    write_uv_lock(ws, make_wheel(tmp_path / "origin"))
    with pytest.raises(StoreUntrusted, match="worker user"):
        cache.prepare(SCOPE, ws, attempt_scratch(cache, "t"))


def test_a_valid_neighbor_store_does_not_overlap(tmp_path: Path) -> None:
    ws = tmp_path / "workspaces"
    ws.mkdir(mode=0o700)
    store = tmp_path / "neighbor" / "dep-cache"
    store.parent.mkdir(parents=True, mode=0o700)
    store.mkdir(mode=0o700)
    cache = from_env({"ARGUS_DEP_CACHE_DIR": str(store)}, str(ws))
    assert cache is not None
    ws2 = tmp_path / "ws"
    write_uv_lock(ws2, make_wheel(tmp_path / "origin"))
    cache.prepare(SCOPE, ws2, attempt_scratch(cache, "argus-inst-1-t1-1"))


def _fsync_log(monkeypatch: pytest.MonkeyPatch, root: Path, fail_at: int | None = None):
    """Record which directory (store-relative) each fsync hits, in order; the
    `fail_at`-th directory fsync raises EIO."""
    real = os.fsync
    seen: list[str] = []

    def fsync(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path.is_dir():
            seen.append(str(path.relative_to(root)) if path != root else ".")
            if fail_at is not None and len(seen) == fail_at:
                raise OSError(5, "EIO")
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    return seen


def _tree(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def test_durable_mkdir_fsyncs_every_new_ancestor_through_its_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus_worker.workspace.depcache import _mkdir_private_openat

    cache = DepCache(_private_store(tmp_path))
    cache.use_store()
    seen = _fsync_log(monkeypatch, cache.root)
    _mkdir_private_openat(cache.root, Path("a", "b", "c"), durable=True)
    # each component: itself, then its parent (the store root for the first)
    assert seen == ["a", ".", "a/b", "a", "a/b/c", "a/b"]
    seen.clear()
    _mkdir_private_openat(cache.root, Path("a", "b", "c"), durable=True)  # all exist
    assert seen == ["a", ".", "a/b", "a", "a/b/c", "a/b"]  # re-flushed, not trusted
    seen.clear()
    _mkdir_private_openat(cache.root, Path("x", "y"))  # best effort: no fsync at all
    assert seen == []


@pytest.mark.parametrize("level", [1, 2, 3, 4, 5, 6])
def test_durable_mkdir_error_at_any_fsync_rolls_back_what_it_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: int
) -> None:
    from argus_worker.workspace.depcache import _mkdir_private_openat

    cache = DepCache(_private_store(tmp_path))
    cache.use_store()
    (cache.root / "a").mkdir(mode=0o700)  # a pre-existing ancestor is never removed
    before = _tree(cache.root)
    _fsync_log(monkeypatch, cache.root, fail_at=level)
    with pytest.raises(OSError, match="EIO"):
        _mkdir_private_openat(cache.root, Path("a", "b", "c"), durable=True)
    assert _tree(cache.root) == before


def test_launch_and_fence_creation_fail_closed_at_every_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = DepCache(_private_store(tmp_path))
    cache.use_store()
    inst = cache.root / "scratch" / "inst-1"
    cache._mkdir_private(inst)

    def attempt(name: str) -> Path:
        path = inst / name
        cache._mkdir_private(path)
        (path / "f").write_text(name)
        return path

    # launch record: launches/<inst>/<token>; the record's own entry is fsynced too
    seen = _fsync_log(monkeypatch, cache.root)
    cache.launch_begin("inst-1", "a" * 32)
    assert seen[:4] == ["launches", ".", "launches/inst-1", "launches"]
    assert seen[-1] == "launches/inst-1"  # the record entry itself, last
    levels = len(seen)
    cache.launch_end("inst-1", "a" * 32)
    for level in range(1, levels + 1):
        before = _tree(cache.root)
        _fsync_log(monkeypatch, cache.root, fail_at=level)
        with pytest.raises(OSError, match="EIO"):
            cache.launch_begin("inst-1", "b" * 32)
        assert _tree(cache.root) <= before | {"launches", "launches/inst-1"}
        assert cache.launch_tokens("inst-1") == []  # no record, so no launch

    # fence of a scratch attempt: quarantine/<inst>/<key> then the rename
    probe = attempt("probe")
    seen = _fsync_log(monkeypatch, cache.root)
    fenced = cache.fence_begin(probe, "key1", "c" * 32)
    ancestry = ["quarantine", ".", "quarantine/inst-1", "quarantine"]
    assert seen[:6] == [*ancestry, "quarantine/inst-1/key1", "quarantine/inst-1"]
    assert seen[-2:] == ["quarantine/inst-1/key1", "scratch/inst-1"]
    total = len(seen)
    cache.fence_end(fenced, "c" * 32)
    for key in ("key2",):  # fresh ancestors each time: the error lands on each level
        for level in range(1, total + 1):
            victim = attempt(f"victim{level}")
            _fsync_log(monkeypatch, cache.root, fail_at=level)
            with pytest.raises(OSError, match="EIO"):
                cache.fence_begin(victim, key, "d" * 32)
            assert (victim / "f").read_text() == victim.name  # never left fenced/moved
            assert not any(".f-" in n for n in _tree(cache.root))


def _bind_layout(tmp_path: Path, case: str) -> Path:
    """A bind source `.../parent/ws` whose name is exposed the way `case` says."""
    parent = tmp_path / "parent"
    ws = parent / "ws"
    ws.mkdir(parents=True)
    parent.chmod(0o755)
    if case == "missing-in-sticky":
        ws.rmdir()
    if case == "world-writable":
        parent.chmod(0o777)
    elif case in ("sticky", "missing-in-sticky"):
        parent.chmod(0o1777)
    elif case == "missing":
        ws.rmdir()
    elif case == "open-grandparent":
        tmp_path.chmod(0o777)
    elif case in ("link-in-open-dir", "link-in-closed-dir", "dotdot-link"):
        links = tmp_path / "links"
        links.mkdir()
        links.chmod(0o777 if case == "link-in-open-dir" else 0o755)
        (links / "alias").symlink_to("../parent" if case == "dotdot-link" else parent)
        return links / "alias" / "ws"
    return ws


@pytest.mark.parametrize(
    ("case", "safe"),
    [
        ("plain", True),
        ("sticky", True),  # nobody else may rename an entry the worker owns
        ("missing", True),
        ("link-in-closed-dir", True),
        ("dotdot-link", True),
        ("world-writable", False),
        ("missing-in-sticky", False),  # anyone may create it first
        ("open-grandparent", False),
        ("link-in-open-dir", False),
    ],
)
def test_a_bind_source_is_accepted_only_if_no_other_user_can_retarget_it(
    tmp_path: Path, case: str, safe: bool
) -> None:
    cache = DepCache(tmp_path / "store")
    source = _bind_layout(tmp_path, case)
    for check in (cache.assert_mount_source, cache.assert_bind_source):
        if safe:
            assert check(source) == str(tmp_path / "parent" / "ws")
        else:
            with pytest.raises(StoreUntrusted, match="another user"):
                check(source)


@pytest.mark.parametrize("case", ["private", "member", "primary", "other-gid", "acl"])
def test_a_group_writable_parent_needs_the_workers_own_private_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """umask 002 hosts make every directory group-writable for a user-private group;
    that is safe only while the group (and any ACL) lets nobody else in."""
    ws = _bind_layout(tmp_path, "plain")
    parent = ws.parent
    parent.chmod(0o775)
    uid, gid = os.getuid(), parent.stat().st_gid
    me = SimpleNamespace(
        pw_name="worker", pw_uid=uid, pw_gid=gid + (case == "other-gid")
    )
    users = [me]
    if case == "primary":
        users.append(SimpleNamespace(pw_name="eve", pw_uid=uid + 1, pw_gid=gid))
    members = ["eve"] if case == "member" else ["worker"]
    monkeypatch.setattr(depcache.pwd, "getpwuid", lambda _uid: me)
    monkeypatch.setattr(depcache.pwd, "getpwall", lambda: users)
    monkeypatch.setattr(
        depcache.grp, "getgrgid", lambda _gid: SimpleNamespace(gr_mem=members)
    )
    if case == "acl":
        none = 0xFFFFFFFF  # user::rwx user:<other>:rwx group::r-x mask::rwx other::r-x
        rows = [(1, 7, none), (2, 7, uid + 1), (4, 5, none), (16, 7, none)]
        acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", *row) for row in [*rows, (32, 5, none)]
        )
        try:
            os.setxattr(parent, "system.posix_acl_access", acl)
        except OSError as err:
            pytest.skip(reason=f"no POSIX ACL support here: {err}")
    cache = DepCache(tmp_path / "store")
    if case == "private":
        assert cache.assert_mount_source(ws) == str(ws)
        return
    with pytest.raises(StoreUntrusted, match="another user"):
        cache.assert_mount_source(ws)


def test_a_bind_source_inside_the_store_must_be_an_attempt_directory(
    tmp_path: Path,
) -> None:
    cache = DepCache(tmp_path / "store")
    attempt = attempt_scratch(cache, "a")
    cache.use_store()
    cache._mkdir_private(attempt)
    assert cache.assert_bind_source(attempt) == str(attempt)
    for private in (cache.root, cache.root / "scopes", tmp_path):
        with pytest.raises(StoreUntrusted):
            cache.assert_bind_source(private)
