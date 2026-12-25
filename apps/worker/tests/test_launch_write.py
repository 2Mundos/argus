"""Cancellation-safe joining of durable writes."""

import asyncio
import threading

import pytest
from argus_worker import launch_write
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


async def _turns(n: int) -> None:
    """Let the loop run everything already scheduled, `n` times."""
    for _ in range(n):
        turn = asyncio.Event()
        asyncio.get_running_loop().call_soon(turn.set)
        await turn.wait()


async def test_join_is_bounded_after_cancellation() -> None:
    """A stuck write must not hold a cancelled caller for ever."""
    release, finished = threading.Event(), threading.Event()

    def write() -> None:
        release.wait()
        finished.set()

    writing = asyncio.create_task(asyncio.to_thread(write))
    join = asyncio.create_task(
        join_durable_write(writing, finished, [], join_timeout_s=0)
    )
    try:
        await _turns(1)
        assert not join.done()  # only a cancellation starts the deadline
        join.cancel()
        await _turns(3)
        assert join.done()
        outcome = join.result()
        assert outcome.cancelled and not outcome.settled
        assert not writing.done()  # the write itself is never abandoned
    finally:
        release.set()
    await writing


@pytest.mark.parametrize("fails", [False, True])
async def test_a_write_that_lands_after_the_deadline_is_settled(fails: bool) -> None:
    gate = asyncio.Event()
    finished = threading.Event()
    faults: list[BaseException] = []
    settled: list[bool] = []

    async def write() -> None:
        await gate.wait()
        if fails:
            faults.append(OSError("disk gone"))
        finished.set()

    async def late() -> None:
        settled.append(True)

    writing = asyncio.create_task(write())
    join = asyncio.create_task(
        join_durable_write(writing, finished, faults, join_timeout_s=0, late=late)
    )
    await _turns(1)
    join.cancel()
    assert not (await join).settled and not settled
    (task,) = launch_write._late
    gate.set()
    await task
    assert settled == ([] if fails else [True])  # a failed write left no record
    assert not launch_write._late
