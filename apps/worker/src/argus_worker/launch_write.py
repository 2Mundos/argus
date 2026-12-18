"""Join durable writes before allowing cancellation to proceed."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass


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
    join_timeout_s: float | None = None,
) -> DurableWriteOutcome:
    """Shield the writer from cancellation and wait for its actual completion.

    A started thread cannot be cancelled safely. Keep its caller fenced, even
    through repeated cancellation, until it completes. A stuck filesystem write
    can therefore delay shutdown; a timeout must not be mistaken for safety.
    """
    del join_timeout_s  # A timeout cannot establish that the thread has stopped.
    cancelled = False
    while not writing.done():
        try:
            await asyncio.shield(writing)
        except asyncio.CancelledError:
            cancelled = True
    if writing.cancelled():
        return DurableWriteOutcome(cancelled=True, settled=False, fault=None)
    writing.result()
    return DurableWriteOutcome(
        cancelled=cancelled,
        settled=finished.is_set(),
        fault=faults[0] if faults else None,
    )
