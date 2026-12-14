"""The native worker's task workspace TTL sweep (task-workspace spec 3.8)."""

import fcntl
import os
from pathlib import Path
from typing import Any

import pytest
from argus_core.fleet import (
    WorkspaceCacheReport,
    WorkspaceRetentionReport,
    WorkspaceRetentionVerdict,
    WorkspaceRetentionVerdicts,
)
from argus_worker.workspace.checkout import TASK_WORKSPACES_DIR
from argus_worker.workspace.retention import (
    LOCK_NAME,
    TOMBSTONE_PREFIX,
    WorkspaceRetention,
)
from test_workspace_checkout import (  # noqa: F401  (isolated_home is autouse)
    REPO,
    commit,
    git,
    isolated_home,
    new_id,
    prepare_ok,
    snapshot,
    write,
)


class FakeArgus:
    """Answers verdicts from `verdicts` (task id -> (verdict, reason)); unknown ids
    get "unknown". `reclaimable` ids carry `caches_reclaimable`. `after_first` and
    `reclaimable_after_first` swap the tables after the first query."""

    def __init__(self, retain_days: int = 7) -> None:
        self.retain_days = retain_days
        self.verdicts: dict[str, tuple[str, str]] = {}
        self.queries: list[list[str]] = []
        self.reports: list[WorkspaceRetentionReport] = []
        self.after_first: dict[str, tuple[str, str]] | None = None
        self.reclaimable: set[str] = set()
        self.reclaimable_after_first: set[str] | None = None
        self.cache_reports: list[WorkspaceCacheReport] = []

    def expire(self, *ids: str) -> None:
        for tid in ids:
            self.verdicts[tid] = ("expired", "expired")

    async def workspace_retention(
        self, task_ids: list[str]
    ) -> WorkspaceRetentionVerdicts:
        self.queries.append(list(task_ids))
        table, caches = self.verdicts, self.reclaimable
        if len(self.queries) > 1:
            if self.after_first is not None:
                table = self.after_first
            if self.reclaimable_after_first is not None:
                caches = self.reclaimable_after_first
        items = []
        for tid in task_ids:
            verdict, reason = table.get(tid, ("unknown", "unknown_task"))
            reclaim = verdict != "unknown" and tid in caches
            items.append(
                WorkspaceRetentionVerdict.model_validate(
                    {
                        "task_id": tid,
                        "verdict": verdict,
                        "reason": reason,
                        "repository_url": REPO
                        if verdict == "expired" or reclaim
                        else None,
                        "caches_reclaimable": reclaim,
                    }
                )
            )
        return WorkspaceRetentionVerdicts(retain_days=self.retain_days, items=items)

    async def workspace_retention_report(
        self, report: WorkspaceRetentionReport
    ) -> None:
        self.reports.append(report)

    async def workspace_cache_report(self, report: WorkspaceCacheReport) -> None:
        self.cache_reports.append(report)

    def outcomes(self) -> dict[str, str]:
        return {i.task_id: i.outcome for r in self.reports for i in r.items}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def retention(
    fake: FakeArgus, group: Path, *, mounts: list[str] | None = None, **kw: Any
) -> WorkspaceRetention:
    return WorkspaceRetention(
        fake,
        group_dir=str(group),
        mounts=lambda: list(mounts or []),
        **kw,
    )


async def published(group: Path) -> tuple[str, str]:
    """A workspace whose task branch is fully pushed: clean."""
    tid = new_id()
    prep = await prepare_ok(group, tid)
    sha = commit(prep.path, "a.txt")
    git(prep.path, "update-ref", f"refs/remotes/origin/{prep.branch}", sha)
    return tid, prep.path


def entries(group: Path) -> list[str]:
    return sorted(os.listdir(group / TASK_WORKSPACES_DIR))


class TestExpiration:
    async def test_removes_only_an_expired_clean_workspace_and_reports_it(
        self, tmp_path: Path
    ) -> None:
        fake = FakeArgus()
        gone, _ = await published(tmp_path)
        young, _ = await published(tmp_path)
        unknown, _ = await published(tmp_path)
        fake.expire(gone)
        fake.verdicts[young] = ("keep", "not_expired")
        out = await retention(fake, tmp_path).sweep()
        assert out == {"clean": 1}
        assert entries(tmp_path) == sorted([young, unknown])
        assert fake.outcomes() == {gone: "clean"}

    @pytest.mark.parametrize(
        "reason", ["not_terminal", "leased", "checkpoint_running", "not_expired"]
    )
    async def test_keep_verdicts_leave_the_workspace_byte_for_byte(
        self, tmp_path: Path, reason: str
    ) -> None:
        fake = FakeArgus()
        tid, ws = await published(tmp_path)
        fake.verdicts[tid] = ("keep", reason)
        before = snapshot(ws)
        assert await retention(fake, tmp_path).sweep() == {}
        assert snapshot(ws) == before
        assert fake.reports == []

    async def test_retention_off_removes_nothing(self, tmp_path: Path) -> None:
        fake = FakeArgus(retain_days=0)
        tid, _ = await published(tmp_path)
        fake.expire(tid)  # even a wrong "expired" under 0 days is ignored
        assert await retention(fake, tmp_path).sweep() == {}
        assert entries(tmp_path) == [tid]

    async def test_a_second_sweep_is_a_no_op(self, tmp_path: Path) -> None:
        fake = FakeArgus()
        tid, _ = await published(tmp_path)
        fake.expire(tid)
        sweeper = retention(fake, tmp_path)
        assert await sweeper.sweep() == {"clean": 1}
        assert await sweeper.sweep() == {}
        assert entries(tmp_path) == []
        assert len(fake.reports) == 1

    async def test_maybe_sweep_runs_once_per_interval(self, tmp_path: Path) -> None:
        fake = FakeArgus()
        await published(tmp_path)
        clock = Clock()
        sweeper = retention(fake, tmp_path, clock=clock, interval_s=3600)
        assert await sweeper.maybe_sweep() == {}
        assert await sweeper.maybe_sweep() is None
        clock.t += 3599
        assert await sweeper.maybe_sweep() is None
        clock.t += 1
        assert await sweeper.maybe_sweep() == {}
        assert len(fake.queries) == 2

    async def test_a_crash_after_the_rename_is_finished_on_restart(
        self, tmp_path: Path
    ) -> None:
        fake = FakeArgus()
        _, ws = await published(tmp_path)
        stone = (
            tmp_path / TASK_WORKSPACES_DIR / f"{TOMBSTONE_PREFIX}{new_id()}-0badf00d"
        )
        os.rename(ws, stone)
        await retention(fake, tmp_path).sweep()
        assert entries(tmp_path) == []
        assert fake.queries == []  # a tombstone is never a task id

    async def test_held_tasks_are_never_asked_about_or_touched(
        self, tmp_path: Path
    ) -> None:
        fake = FakeArgus()
        tid, _ = await published(tmp_path)
        fake.expire(tid)
        assert await retention(fake, tmp_path).sweep(held={tid}) == {}
        assert entries(tmp_path) == [tid]
        assert fake.queries == []

    async def test_an_api_failure_removes_nothing(self, tmp_path: Path) -> None:
        tid, _ = await published(tmp_path)

        class Down(FakeArgus):
            async def workspace_retention(self, task_ids: list[str]) -> Any:
                raise ConnectionError("argus unreachable")

        assert await retention(Down(), tmp_path).maybe_sweep() is None
        assert entries(tmp_path) == [tid]


class TestFailsClosed:
    async def expire_and_sweep(
        self, tmp_path: Path, tid: str, **kw: Any
    ) -> tuple[FakeArgus, dict[str, int]]:
        fake = FakeArgus()
        fake.expire(tid)
        out = await retention(fake, tmp_path, **kw).sweep()
        return fake, out

    async def test_local_only_commits_stay(self, tmp_path: Path) -> None:
        tid, ws = await published(tmp_path)
        commit(ws, "b.txt")
        fake, out = await self.expire_and_sweep(tmp_path, tid)
        assert out == {"unpublished": 1}
        assert fake.outcomes() == {tid: "unpublished"}
        assert entries(tmp_path) == [tid]

    @pytest.mark.parametrize("change", ["untracked", "unstaged", "staged"])
    async def test_dirty_workspaces_stay(self, tmp_path: Path, change: str) -> None:
        tid, ws = await published(tmp_path)
        if change == "untracked":
            write(ws, "new.txt", content="wip\n")
        else:
            write(ws, "a.txt", content="edited\n")
            if change == "staged":
                git(ws, "add", "a.txt")
        before = snapshot(ws)
        _, out = await self.expire_and_sweep(tmp_path, tid)
        assert out == {"unpublished": 1}
        assert snapshot(ws) == before

    async def test_an_unreadable_workspace_stays(self, tmp_path: Path) -> None:
        tid = new_id()
        ws = tmp_path / TASK_WORKSPACES_DIR / tid
        ws.mkdir(parents=True)
        (ws / "notes.txt").write_text("not a repository\n")
        _, out = await self.expire_and_sweep(tmp_path, tid)
        assert out == {"unreadable": 1}
        assert (ws / "notes.txt").exists()

    async def test_a_symlinked_workspace_and_its_target_stay(
        self, tmp_path: Path
    ) -> None:
        group = tmp_path / "group"
        _, real = await published(tmp_path / "elsewhere")
        tid = new_id()
        (group / TASK_WORKSPACES_DIR).mkdir(parents=True)
        os.symlink(real, group / TASK_WORKSPACES_DIR / tid)
        fake, out = await self.expire_and_sweep(group, tid)
        assert out == {}
        assert fake.queries == []  # a symlink is not a workspace
        assert os.path.isdir(real)

    async def test_a_root_that_escapes_the_group_is_left_alone(
        self, tmp_path: Path
    ) -> None:
        tid, _ = await published(tmp_path / "elsewhere")
        group = tmp_path / "group"
        group.mkdir()
        os.symlink(
            tmp_path / "elsewhere" / TASK_WORKSPACES_DIR, group / TASK_WORKSPACES_DIR
        )
        fake, out = await self.expire_and_sweep(group, tid)
        assert out == {}
        assert fake.queries == []
        assert entries(tmp_path / "elsewhere") == [tid]

    async def test_a_workspace_holding_a_mount_stays(self, tmp_path: Path) -> None:
        tid, ws = await published(tmp_path)
        _, out = await self.expire_and_sweep(
            tmp_path, tid, mounts=["/", os.path.join(ws, "cache")]
        )
        assert out == {"protected": 1}
        assert entries(tmp_path) == [tid]

    async def test_unreadable_mounts_remove_nothing(self, tmp_path: Path) -> None:
        tid, _ = await published(tmp_path)
        fake = FakeArgus()
        fake.expire(tid)

        def broken() -> list[str]:
            raise OSError("no /proc")

        sweeper = WorkspaceRetention(
            fake,
            group_dir=str(tmp_path),
            mounts=broken,
        )
        assert await sweeper.sweep() == {"unreadable": 1}
        assert entries(tmp_path) == [tid]

    @pytest.mark.parametrize("store", ["checkpoints", "recovery"])
    async def test_a_workspace_enclosing_a_checkpoint_or_recovery_store_stays(
        self, tmp_path: Path, store: str
    ) -> None:
        tid, ws = await published(tmp_path)
        inner = os.path.join(ws, store)
        os.mkdir(inner)
        _, out = await self.expire_and_sweep(tmp_path, tid, protected=[inner])
        assert out == {"protected": 1}
        assert os.path.isdir(inner)

    async def test_stores_beside_the_root_are_never_touched(
        self, tmp_path: Path
    ) -> None:
        tid, _ = await published(tmp_path)
        stores = {
            name: tmp_path / name
            for name in ("checkpoints", "preserved", "archives", ".argus")
        }
        for path in stores.values():
            path.mkdir()
            (path / "keep.bin").write_bytes(b"x")
        _, out = await self.expire_and_sweep(
            tmp_path, tid, protected=[str(stores["checkpoints"])]
        )
        assert out == {"clean": 1}
        for path in stores.values():
            assert (path / "keep.bin").read_bytes() == b"x"

    async def test_a_verdict_that_flips_before_removal_keeps_the_workspace(
        self, tmp_path: Path
    ) -> None:
        """A retry claimed the task while the worker proved the workspace clean."""
        tid, _ = await published(tmp_path)
        fake = FakeArgus()
        fake.expire(tid)
        fake.after_first = {tid: ("keep", "leased")}
        assert await retention(fake, tmp_path).sweep() == {}
        assert entries(tmp_path) == [tid]
        assert fake.queries == [[tid], [tid]]

    async def test_a_held_lock_skips_the_sweep(self, tmp_path: Path) -> None:
        tid, _ = await published(tmp_path)
        fake = FakeArgus()
        fake.expire(tid)
        fd = os.open(tmp_path / LOCK_NAME, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # another process sweeping this instance
            assert await retention(fake, tmp_path).sweep() == {"busy": 1}
        finally:
            os.close(fd)
        assert entries(tmp_path) == [tid]
        assert await retention(fake, tmp_path).sweep() == {"clean": 1}

    async def test_a_lost_report_does_not_undo_or_repeat_the_removal(
        self, tmp_path: Path
    ) -> None:
        tid, _ = await published(tmp_path)

        class NoReport(FakeArgus):
            async def workspace_retention_report(
                self, report: WorkspaceRetentionReport
            ) -> None:
                raise ConnectionError("argus unreachable")

        fake = NoReport()
        fake.expire(tid)
        assert await retention(fake, tmp_path).sweep() == {"clean": 1}
        assert entries(tmp_path) == []
