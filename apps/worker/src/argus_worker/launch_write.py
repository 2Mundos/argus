"""Join durable writes before allowing cancellation to proceed."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

log = logging.getLogger("argus_worker")

# How long a cancelled caller waits for a write that is already in flight.
JOIN_TIMEOUT_S = 10.0

_late: set[asyncio.Task[None]] = set()  # the loop itself keeps only weak references


@dataclass(frozen=True, slots=True)
class DurableWriteOutcome:
    cancelled: bool
    settled: bool
    fault: BaseException | None


async def join_durable_write(
    writing: asyncio.Future[None],
    finished: threading.Event,
    faults: list[BaseException],
    *,
    late: Callable[[], Awaitable[None]] | None = None,
    join_timeout_s: float | None = None,
) -> DurableWriteOutcome:
    """Wait for a write running in a thread, which cannot be cancelled safely.

    The first cancellation starts a deadline (`JOIN_TIMEOUT_S`) that later ones neither
    cut short nor extend. When it passes, the caller gets its cancellation back with an
    unsettled outcome: a timeout says nothing about the write, so whatever the write
    protects must stay fenced. A write that still succeeds after that is handed to
    `late`, in the background.
    """
    loop = asyncio.get_running_loop()
    limit = JOIN_TIMEOUT_S if join_timeout_s is None else join_timeout_s
    deadline: float | None = None
    while not writing.done():
        left = None if deadline is None else deadline - loop.time()
        if left is not None and left <= 0:
            log.warning(
                "a cancelled launch record write is still running after %ss", limit
            )
            if late is not None:
                task = loop.create_task(_settle_late(writing, finished, faults, late))
                _late.add(task)
                task.add_done_callback(_late.discard)
            return DurableWriteOutcome(cancelled=True, settled=False, fault=None)
        try:
            await asyncio.wait({writing}, timeout=left)  # never cancels the write
        except asyncio.CancelledError:
            if deadline is None:
                deadline = loop.time() + limit
    if writing.cancelled():
        return DurableWriteOutcome(cancelled=True, settled=False, fault=None)
    writing.result()
    return DurableWriteOutcome(
        cancelled=deadline is not None,
        settled=finished.is_set(),
        fault=faults[0] if faults else None,
    )


async def _settle_late(
    writing: asyncio.Future[None],
    finished: threading.Event,
    faults: list[BaseException],
    late: Callable[[], Awaitable[None]],
) -> None:
    await asyncio.wait({writing})
    if writing.cancelled() or writing.exception() or faults or not finished.is_set():
        return
    try:
        await late()
    except Exception as err:
        log.warning("late launch record not settled: %s", err)
