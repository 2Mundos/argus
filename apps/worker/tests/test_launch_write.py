"""Cancellation-safe joining of durable writes."""

import asyncio
import threading

from argus_worker.launch_write import join_durable_write


async def test_join_waits_through_repeated_cancellation() -> None:
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def write() -> None:
        started.set()
        release.wait()
        finished.set()

    writing = asyncio.create_task(asyncio.to_thread(write))
    await asyncio.to_thread(started.wait)
    join = asyncio.create_task(join_durable_write(writing, finished, []))
    # Scheduling a callback after the join task establishes that its shield is armed.
    armed = asyncio.Event()
    asyncio.get_running_loop().call_soon(armed.set)
    await armed.wait()
    join.cancel()
    armed.clear()
    asyncio.get_running_loop().call_soon(armed.set)
    await armed.wait()
    join.cancel()
    assert not join.done()
    assert not writing.cancelled()
    release.set()
    outcome = await join
    assert outcome.cancelled and outcome.settled and outcome.fault is None


async def test_join_fails_closed_if_writer_already_cancelled() -> None:
    finished = threading.Event()
    writing = asyncio.create_task(asyncio.Event().wait())
    writing.cancel()
    outcome = await join_durable_write(writing, finished, [])
    assert outcome.cancelled and not outcome.settled


async def test_join_cancellation_before_writer_starts_still_joins() -> None:
    gate = asyncio.Event()
    entered = asyncio.Event()
    finished = threading.Event()

    async def write() -> None:
        entered.set()
        await gate.wait()
        finished.set()

    writing = asyncio.create_task(write())
    join = asyncio.create_task(join_durable_write(writing, finished, []))
    await entered.wait()
    join.cancel()
    gate.set()
    outcome = await join
    assert outcome.cancelled and outcome.settled
