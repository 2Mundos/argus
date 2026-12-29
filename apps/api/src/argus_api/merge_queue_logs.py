"""The full log of each check of a merge queue entry, as files
(docs/specs/merge-queue.spec.md 3.5). They hold a pull request's output: untrusted text."""

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter
from fastapi import Path as PathParam
from fastapi.responses import FileResponse

from argus_api.deps import AdminDep, DbDep, SettingsDep
from argus_api.errors import NotFoundError

log = logging.getLogger(__name__)

LOG_CAP = 4 * 1024 * 1024  # bytes kept per check, its last ones
KEEP_ENTRIES = 200  # the newest entries of the node keep their logs

router = APIRouter(tags=["merge-queue"])


class CheckLogs:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, entry_id: int, check: str) -> Path:
        candidate = self.root / str(entry_id) / f"{check}.log"
        root_resolved = self.root.resolve(strict=False)
        candidate_resolved = candidate.resolve(strict=False)
        try:
            candidate_resolved.relative_to(root_resolved)
        except ValueError as exc:
            raise ValueError("invalid log path") from exc
        return candidate_resolved

    async def start(self, entry_id: int) -> None:
        """Drop the logs of an earlier attempt, and those of old entries."""
        try:
            await asyncio.to_thread(self._start, entry_id)
        except OSError:
            log.warning("merge-queue: could not remove old check logs")

    def _start(self, entry_id: int) -> None:
        for path in self.root.glob("*"):
            if not path.name.isdecimal():
                continue
            if (old := int(path.name)) == entry_id or old <= entry_id - KEEP_ENTRIES:
                shutil.rmtree(path, ignore_errors=True)

    async def write(self, entry_id: int, check: str, text: str) -> None:
        """A log that cannot be written does not change the verdict."""
        try:
            await asyncio.to_thread(self._write, self.path(entry_id, check), text)
        except OSError:
            log.warning("merge-queue: entry %s: log of %s not kept", entry_id, check)

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode(errors="replace")[-LOG_CAP:])


@router.get(
    "/projects/{slug}/merge-queue/entries/{entry_id}/logs/{check}",
    response_class=FileResponse,
)
async def get_check_log(
    slug: str,
    entry_id: int,
    check: Annotated[str, PathParam(pattern=r"^[a-z0-9-]{1,40}$")],
    db: DbDep,
    settings: SettingsDep,
    _: AdminDep,
) -> FileResponse:
    """The full output of one check of an entry, as plain text: its last 4 MiB, for
    the newest 200 entries. It is a pull request's output: do not trust it."""
    async with db.read() as conn:
        found = await (
            await conn.execute(
                "SELECT 1 FROM merge_queue_entries WHERE id = ? AND project = ?",
                (entry_id, slug),
            )
        ).fetchone()
    try:
        path = CheckLogs(settings.merge_queue_logs_dir).path(entry_id, check)
    except ValueError:
        raise NotFoundError("no log is kept for this check of this entry")
    if found is None or not path.is_file():
        raise NotFoundError("no log is kept for this check of this entry")
    return FileResponse(
        path,
        media_type="text/plain",
        headers={"X-Content-Type-Options": "nosniff"},
    )
