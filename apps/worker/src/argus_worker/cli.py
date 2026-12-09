"""`argus-worker` entrypoint: wire the settings, signals and the supervisor loop."""

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Sequence

from argus_worker.api_client import ArgusClient
from argus_worker.config import ConfigError, WorkerSettings
from argus_worker.loop import Worker
from argus_worker.runner import ContainerRunner, SubprocessDocker
from argus_worker.sessions.base import SessionFactory


def install_signals(worker: Worker, loop: asyncio.AbstractEventLoop) -> None:
    """SIGTERM and SIGINT stop and leave; SIGUSR1 drains: finish the task, then leave."""
    loop.add_signal_handler(signal.SIGTERM, worker.request_stop)
    loop.add_signal_handler(signal.SIGINT, worker.request_stop)
    loop.add_signal_handler(signal.SIGUSR1, worker.request_drain)


async def serve(settings: WorkerSettings, factory: SessionFactory) -> None:
    client = ArgusClient(settings.api_url)
    runner = ContainerRunner(
        SubprocessDocker(),
        settings.instance_id,
        forbidden_values=[settings.bootstrap_token],
    )
    worker = Worker(settings, client, factory, runner)
    install_signals(worker, asyncio.get_running_loop())
    try:
        await worker.run()
    finally:
        await client.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="argus-worker", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)
    try:
        WorkerSettings.from_env()
    except ConfigError as err:
        print(f"argus-worker: {err}", file=sys.stderr)
        return 2
    # Engine adapters arrive in phase 3c; until then no factory is registered.
    print("argus-worker: no engine adapter is installed (phase 3c)", file=sys.stderr)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
