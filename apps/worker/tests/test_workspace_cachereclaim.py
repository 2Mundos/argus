"""Reclaiming proven dependency and tool caches of terminal tasks on a native worker
(task-workspace spec 3.8.1), against isolated fixture checkouts only."""

import os
from pathlib import Path
from typing import Any

import pytest
from argus_core.fleet import WorkspaceCacheResult
from argus_worker.config import ConfigError, _cache_reclaim
from argus_worker.workspace.cachereclaim import CACHEDIR_SIGNATURE, TRASH_DIR
from argus_worker.workspace.checkout import check_workspace_clean
from test_workspace_checkout import (  # noqa: F401  (isolated_home is autouse)
    REPO,
    git,
    isolated_home,
    new_id,
    prepare_ok,
    snapshot,
    write,
)
from test_workspace_retention import FakeArgus, retention

CACHES = [".venv", "web/node_modules", ".pytest_cache"]


def put(root: str | Path, rel: str, content: str = "x\n") -> None:
    path = Path(root, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def venv(ws: str, rel: str) -> None:
    put(ws, f"{rel}/pyvenv.cfg", "home = /usr/bin\nversion = 3.12.0\n")
    put(ws, f"{rel}/lib/python3.12/site-packages/pkg/__init__.py", "x = 1\n" * 500)


def node_modules(ws: str, rel: str) -> None:
    put(ws, f"{rel}/.package-lock.json", "{}\n")
    put(ws, f"{rel}/left-pad/index.js", "module.exports = 1;\n" * 500)


def tool_cache(ws: str, rel: str) -> None:
    put(ws, f"{rel}/CACHEDIR.TAG", CACHEDIR_SIGNATURE.decode() + "\n")
    put(ws, f"{rel}/v/cache/lastfailed", "{}\n")


async def project(
    group: Path, *, ignore: str = "node_modules/\n.venv/\n.pytest_cache/\n"
) -> tuple[str, str]:
    """A published Python + Node checkout with an installed `.venv`,
    `web/node_modules` and a tagged `.pytest_cache`."""
    tid = new_id()
    prep = await prepare_ok(group, tid)
    ws = prep.path
    put(ws, ".gitignore", ignore)
    put(ws, "pyproject.toml", "[project]\nname = 'demo'\n")
    put(ws, "uv.lock", "version = 1\n")
    put(ws, "web/package.json", "{}\n")
    put(ws, "web/package-lock.json", "{}\n")
    git(ws, "add", "-A")
    git(ws, "commit", "-q", "-m", "project")
    sha = git(ws, "rev-parse", "HEAD").strip()
    git(ws, "update-ref", f"refs/remotes/origin/{prep.branch}", sha)
    venv(ws, ".venv")
    node_modules(ws, "web/node_modules")
    tool_cache(ws, ".pytest_cache")
    return tid, ws


def without(snap: dict[str, str], *prefixes: str) -> dict[str, str]:
    return {
        k: v
        for k, v in snap.items()
        if not any(k == p or k.startswith(p + "/") for p in prefixes)
    }


def reclaimable(*ids: str, **kw: Any) -> FakeArgus:
    fake = FakeArgus(**kw)
    for tid in ids:
        fake.verdicts[tid] = ("keep", "not_expired")
        fake.reclaimable.add(tid)
    return fake


def results(fake: FakeArgus) -> list[WorkspaceCacheResult]:
    return [i for r in fake.cache_reports for i in r.items]


class TestReclaim:
    async def test_removes_proven_caches_and_keeps_work_and_evidence(
        self, tmp_path: Path
    ) -> None:
        tid, ws = await project(tmp_path)
        write(ws, "pyproject.toml", content="[project]\nname = 'edited'\n")
        put(ws, "notes.txt", "local, untracked\n")
        node_modules(ws, ".argus/node_modules")  # evidence: never searched
        before = snapshot(ws)
        fake = reclaimable(tid)
        out = await retention(fake, tmp_path).sweep()
        assert out == {"cache_reclaimed": 1}
        assert snapshot(ws) == without(before, *CACHES)
        for rel in CACHES:
            assert not os.path.lexists(os.path.join(ws, rel))
        [result] = results(fake)
        assert result.outcome == "reclaimed"
        assert sorted(result.paths) == sorted(CACHES)
        assert result.bytes > 0
        assert result.skipped == {}
        assert os.listdir(tmp_path / TRASH_DIR) == []

    async def test_dry_run_reports_and_removes_nothing(self, tmp_path: Path) -> None:
        tid, ws = await project(tmp_path)
        before = snapshot(ws)
        fake = reclaimable(tid)
        out = await retention(fake, tmp_path, cache_reclaim="dry_run").sweep()
        assert out == {"cache_dry_run": 1}
        assert snapshot(ws) == before
        [result] = results(fake)
        assert sorted(result.paths) == sorted(CACHES)
        assert result.bytes > 0
        # The same bytes the real pass then frees.
        fake2 = reclaimable(tid)
        await retention(fake2, tmp_path).sweep()
        assert results(fake2)[0].bytes == result.bytes

    async def test_off_touches_nothing(self, tmp_path: Path) -> None:
        tid, ws = await project(tmp_path)
        before = snapshot(ws)
        fake = reclaimable(tid)
        assert await retention(fake, tmp_path, cache_reclaim="off").sweep() == {}
        assert snapshot(ws) == before
        assert fake.cache_reports == []

    async def test_a_second_pass_is_a_no_op(self, tmp_path: Path) -> None:
        tid, _ = await project(tmp_path)
        fake = reclaimable(tid)
        sweeper = retention(fake, tmp_path)
        assert await sweeper.sweep() == {"cache_reclaimed": 1}
        assert await sweeper.sweep() == {}
        # A fresh process rescans and finds nothing to reclaim.
        assert await retention(fake, tmp_path).sweep() == {}
        assert len(fake.cache_reports) == 1

    async def test_a_retry_reuses_the_preserved_checkout(self, tmp_path: Path) -> None:
        tid, ws = await project(tmp_path)
        write(ws, "pyproject.toml", content="[project]\nname = 'edited'\n")
        put(ws, "notes.txt", "local, untracked\n")
        proof = await check_workspace_clean(
            group_dir=str(tmp_path), task_id=tid, repository_url=REPO
        )
        await retention(reclaimable(tid), tmp_path).sweep()
        after = await check_workspace_clean(
            group_dir=str(tmp_path), task_id=tid, repository_url=REPO
        )
        assert (after.ok, after.clean, after.reason) == (
            proof.ok,
            proof.clean,
            proof.reason,
        )
        again = await prepare_ok(tmp_path, tid)
        assert again.path == ws
        assert Path(ws, "notes.txt").read_text() == "local, untracked\n"
        assert "edited" in Path(ws, "pyproject.toml").read_text()
        # The retry installs again; the next terminal pass reclaims it again.
        node_modules(ws, "web/node_modules")
        fake = reclaimable(tid)
        sweeper = retention(fake, tmp_path)
        assert await sweeper.sweep() == {"cache_reclaimed": 1}
        assert results(fake)[0].paths == ["web/node_modules"]

    async def test_ttl_off_still_reclaims(self, tmp_path: Path) -> None:
        tid, _ = await project(tmp_path)
        fake = reclaimable(tid, retain_days=0)
        assert await retention(fake, tmp_path).sweep() == {"cache_reclaimed": 1}

    async def test_an_expired_unpublished_workspace_keeps_its_work_loses_caches(
        self, tmp_path: Path
    ) -> None:
        tid, ws = await project(tmp_path)
        put(ws, "notes.txt", "wip\n")
        fake = reclaimable(tid)
        fake.expire(tid)
        out = await retention(fake, tmp_path).sweep()
        assert out == {"unpublished": 1, "cache_reclaimed": 1}
        assert Path(ws, "notes.txt").read_text() == "wip\n"

    async def test_an_expired_clean_workspace_is_removed_by_the_ttl_only(
        self, tmp_path: Path
    ) -> None:
        tid, _ = await project(tmp_path)
        fake = reclaimable(tid)
        fake.expire(tid)
        assert await retention(fake, tmp_path).sweep() == {"clean": 1}
        assert fake.cache_reports == []

    async def test_a_crash_after_the_rename_is_finished_next_pass(
        self, tmp_path: Path
    ) -> None:
        await project(tmp_path)
        trash = tmp_path / TRASH_DIR
        left = trash / f"{new_id()}-0badf00d"
        put(left, "pkg/index.js")
        put(trash, "operator-note.txt")  # not ours: stays
        await retention(FakeArgus(), tmp_path).sweep()
        assert sorted(os.listdir(trash)) == ["operator-note.txt"]


class TestNotEligible:
    @pytest.mark.parametrize(
        "verdict",
        [
            ("keep", "not_terminal"),
            ("keep", "leased"),
            ("keep", "checkpoint_running"),
            ("unknown", "unknown_task"),
        ],
    )
    async def test_without_the_flag_nothing_is_touched(
        self, tmp_path: Path, verdict: tuple[str, str]
    ) -> None:
        tid, ws = await project(tmp_path)
        before = snapshot(ws)
        fake = FakeArgus()
        fake.verdicts[tid] = verdict
        assert await retention(fake, tmp_path).sweep() == {}
        assert snapshot(ws) == before

    async def test_held_tasks_are_not_touched(self, tmp_path: Path) -> None:
        tid, ws = await project(tmp_path)
        before = snapshot(ws)
        fake = reclaimable(tid)
        assert await retention(fake, tmp_path).sweep(held={tid}) == {}
        assert snapshot(ws) == before
        assert fake.queries == []

    async def test_a_flag_that_flips_before_removal_keeps_everything(
        self, tmp_path: Path
    ) -> None:
        """A retry claimed the task while the worker was proving its caches."""
        tid, ws = await project(tmp_path)
        before = snapshot(ws)
        fake = reclaimable(tid)
        fake.reclaimable_after_first = set()
        assert await retention(fake, tmp_path).sweep() == {}
        assert snapshot(ws) == before
        assert fake.queries == [[tid], [tid]]

    async def test_an_unverifiable_workspace_is_unreadable(
        self, tmp_path: Path
    ) -> None:
        tid, ws = await project(tmp_path)
        git(ws, "remote", "set-url", "origin", "https://git.example.test/other.git")
        before = snapshot(ws)
        fake = reclaimable(tid)
        assert await retention(fake, tmp_path).sweep() == {"cache_unreadable": 1}
        assert snapshot(ws) == before


def _tracked(ws: str) -> None:
    put(ws, "web/node_modules/vendored/index.js")
    git(ws, "add", "-f", "web/node_modules/vendored/index.js")
    git(ws, "commit", "-q", "-m", "vendor")


def _not_ignored(ws: str) -> None:
    put(ws, ".gitignore", ".venv/\n.pytest_cache/\n")


def _symlink(ws: str) -> None:
    import shutil

    outside = os.path.join(os.path.dirname(os.path.dirname(ws)), "shared-modules")
    shutil.move(os.path.join(ws, "web/node_modules"), outside)
    os.symlink(outside, os.path.join(ws, "web/node_modules"))


def _credentials(ws: str) -> None:
    put(ws, "web/node_modules/.npmrc", "//registry.example.test/:_authToken=x\n")


def _name_only(ws: str) -> None:
    os.remove(os.path.join(ws, "web/node_modules/.package-lock.json"))


def _no_lockfile(ws: str) -> None:
    git(ws, "rm", "-q", "web/package-lock.json")
    git(ws, "commit", "-q", "-m", "no lock")


def _nested_repo(ws: str) -> None:
    git(os.path.join(ws, "web/node_modules/left-pad"), "init", "-q")


def _two_markers(ws: str) -> None:
    put(ws, "web/node_modules/pyvenv.cfg", "home = /usr/bin\n")


class TestExclusions:
    @pytest.mark.parametrize(
        ("damage", "reason"),
        [
            (_tracked, "tracked"),
            (_not_ignored, "not_ignored"),
            (_symlink, "symlink"),
            (_credentials, "credentials"),
            (_name_only, "ambiguous"),
            (_no_lockfile, "ambiguous"),
            (_nested_repo, "ambiguous"),
            (_two_markers, "ambiguous"),
        ],
    )
    async def test_an_unproven_node_modules_stays_and_is_counted(
        self, tmp_path: Path, damage: Any, reason: str
    ) -> None:
        tid, ws = await project(tmp_path)
        damage(ws)
        kept = without(snapshot(ws), ".venv", ".pytest_cache")
        fake = reclaimable(tid)
        assert await retention(fake, tmp_path).sweep() == {"cache_reclaimed": 1}
        assert snapshot(ws) == kept
        [result] = results(fake)
        assert sorted(result.paths) == [".pytest_cache", ".venv"]
        assert result.skipped == {reason: 1}

    async def test_a_mount_inside_a_cache_keeps_it(self, tmp_path: Path) -> None:
        tid, ws = await project(tmp_path)
        mount = os.path.join(ws, "web/node_modules/left-pad")
        fake = reclaimable(tid)
        await retention(fake, tmp_path, mounts=["/", mount]).sweep()
        assert os.path.isdir(mount)
        assert results(fake)[0].skipped == {"mount": 1}

    async def test_a_mounted_cache_is_never_entered(self, tmp_path: Path) -> None:
        tid, ws = await project(tmp_path)
        mount = os.path.join(ws, "web/node_modules")
        fake = reclaimable(tid)
        await retention(fake, tmp_path, mounts=["/", mount]).sweep()
        assert os.path.isdir(mount)
        assert results(fake)[0].skipped == {"mount": 1}

    async def test_uv_venv_with_cachedir_tag_and_empty_sentinels_is_reclaimed(
        self, tmp_path: Path
    ) -> None:
        """uv writes CACHEDIR.TAG inside .venv (and empty .git sentinels in uv-cache);
        installed wheels such as nodejs_wheel ship a 0-byte .npmrc."""
        tid, ws = await project(tmp_path)
        put(ws, ".venv/CACHEDIR.TAG", CACHEDIR_SIGNATURE.decode() + "\n")
        put(ws, ".venv/lib/site-packages/nodejs_wheel/npm/.npmrc", "")
        put(ws, ".venv/.uv-cache/sdists-v9/.git", "")
        before = snapshot(ws)
        fake = reclaimable(tid)
        assert await retention(fake, tmp_path).sweep() == {"cache_reclaimed": 1}
        assert snapshot(ws) == without(before, *CACHES)
        [result] = results(fake)
        assert sorted(result.paths) == sorted(CACHES)
        assert result.skipped == {}

    async def test_uv_venv_with_cachedir_tag_still_requires_python_manifest(
        self, tmp_path: Path
    ) -> None:
        """CACHEDIR.TAG corroborates python_env; it does not downgrade it to a
        manifest-free tool_cache."""
        tid, ws = await project(tmp_path)
        put(ws, ".venv/CACHEDIR.TAG", CACHEDIR_SIGNATURE.decode() + "\n")
        git(ws, "rm", "-q", "pyproject.toml", "uv.lock")
        git(ws, "commit", "-q", "-m", "no python")
        fake = reclaimable(tid)
        await retention(fake, tmp_path).sweep()
        assert os.path.isfile(os.path.join(ws, ".venv/pyvenv.cfg"))
        assert results(fake)[0].skipped == {"ambiguous": 1}

    async def test_non_empty_gitfile_inside_cache_still_blocks(
        self, tmp_path: Path
    ) -> None:
        tid, ws = await project(tmp_path)
        put(ws, ".venv/nested/.git", "gitdir: ../.git/modules/nested\n")
        fake = reclaimable(tid)
        await retention(fake, tmp_path).sweep()
        assert os.path.isdir(os.path.join(ws, ".venv"))
        assert results(fake)[0].skipped == {"ambiguous": 1}

    async def test_a_venv_without_a_tracked_manifest_stays(
        self, tmp_path: Path
    ) -> None:
        tid, ws = await project(tmp_path)
        git(ws, "rm", "-q", "pyproject.toml", "uv.lock")
        git(ws, "commit", "-q", "-m", "no python")
        fake = reclaimable(tid)
        await retention(fake, tmp_path).sweep()
        assert os.path.isfile(os.path.join(ws, ".venv/pyvenv.cfg"))
        assert results(fake)[0].skipped == {"ambiguous": 1}

    async def test_a_forged_cachedir_tag_is_not_proof(self, tmp_path: Path) -> None:
        tid, ws = await project(tmp_path)
        put(ws, ".pytest_cache/CACHEDIR.TAG", "Signature: not-the-standard-one\n")
        fake = reclaimable(tid)
        await retention(fake, tmp_path).sweep()
        assert os.path.isdir(os.path.join(ws, ".pytest_cache"))
        assert results(fake)[0].skipped == {"ambiguous": 1}


@pytest.mark.parametrize(
    ("raw", "mode"), [("", "on"), (" dry_run ", "dry_run"), ("off", "off")]
)
def test_mode_from_env(raw: str, mode: str) -> None:
    assert _cache_reclaim(raw) == mode


def test_an_unknown_mode_is_a_config_error() -> None:
    with pytest.raises(ConfigError):
        _cache_reclaim("yes")
