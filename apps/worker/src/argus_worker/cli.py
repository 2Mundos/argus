"""`argus-worker` entrypoint: wire the settings, signals and the supervisor loop."""

import argparse
import asyncio
import os
import signal
import sys
from collections.abc import Sequence
from dataclasses import replace

from argus_core.logging import (
    configure_logging,
    register_redacted_secret,
    unregister_redacted_secret,
)

from argus_worker import __version__
from argus_worker.api_client import ArgusClient
from argus_worker.config import ConfigError, WorkerSettings
from argus_worker.harness_probe import probed_harnesses
from argus_worker.hooks import NativeAttemptHooks, docker_run_adapter
from argus_worker.integrations.install import IntegrationTransports
from argus_worker.integrations.mcp import mcp_broker_from_env
from argus_worker.integrations.route import kubernetes_route_from_env
from argus_worker.loop import Worker
from argus_worker.proxy_ca import ProxyCa, ProxyUnavailable
from argus_worker.runner import ContainerRunner, SubprocessDocker
from argus_worker.runtime import ProjectRuntimeResolver
from argus_worker.sessions.base import SessionFactory
from argus_worker.sessions.paired import NativeSessionFactory
from argus_worker.sessions.wiring import CA_CONTAINER_PATH
from argus_worker.supervisor import SupervisorSettings, serve_supervisor
from argus_worker.workspace.depcache import DepCache, store_from_env
from argus_worker.workspace.depprep import DepPrep
from argus_worker.workspace.pressure import PressureSettings
from argus_worker.workspace.pressure import settings_from_env as pressure_from_env


def install_signals(worker: Worker, loop: asyncio.AbstractEventLoop) -> None:
    """SIGTERM and SIGINT stop and leave; SIGUSR1 drains: finish the task, then leave."""
    loop.add_signal_handler(signal.SIGTERM, worker.request_stop)
    loop.add_signal_handler(signal.SIGINT, worker.request_stop)
    loop.add_signal_handler(signal.SIGUSR1, worker.request_drain)


async def serve(
    settings: WorkerSettings,
    factory: SessionFactory,
    store: DepCache | None = None,
    disk_pressure: PressureSettings | None = None,
) -> None:
    dep_cache = store if store is not None and store.blobs else None
    client = ArgusClient(settings.api_url)
    docker = SubprocessDocker()
    runner = ContainerRunner(
        docker,
        settings.instance_id,
        forbidden_values=[settings.bootstrap_token],
    )
    proven = await probed_harnesses(settings, runner, factory.runtime_providers)
    settings = replace(settings, capabilities=(*settings.capabilities, *proven))
    opts = settings.options
    ca = ProxyCa(settings.proxy_ca_dir)
    route = kubernetes_route_from_env(os.environ)
    broker = mcp_broker_from_env(os.environ)
    hooks = NativeAttemptHooks(
        client,
        group_dir=f"{opts.workspaces_root}/{settings.instance_id}",
        checkpoint_dir=opts.checkpoint_dir,
        recovery_dir=opts.workspace_recovery_dir,
        docker_run=docker_run_adapter(docker),
        transports=IntegrationTransports(transport=route, mcp=broker),
        git_ca_path=CA_CONTAINER_PATH,
        host_git_ca_path=str(ca.path),
        probe_repository=True,
        cache_reclaim=settings.cache_reclaim,
        disk_pressure=disk_pressure,
        dep_cache=dep_cache,
    )
    project_runtime = ProjectRuntimeResolver(docker, client, opts.agent_image)
    # Declared ecosystems need only the private store, not the download cache: the
    # project's runtime declaration is their opt-in (dependency-cache spec 3.6).
    limits = (
        "--cpus", settings.cpus,
        "--memory", settings.memory,
        "--pids-limit", str(settings.pids_limit),
    )  # fmt: skip
    dep_prep = (
        DepPrep(store, docker, settings.instance_id, limits)
        if store is not None
        else None
    )
    worker = Worker(
        settings,
        client,
        factory,
        runner,
        hooks=hooks,
        ca=ca,
        runtime=project_runtime,
        dep_cache=store,
        dep_prep=dep_prep,
    )
    install_signals(worker, asyncio.get_running_loop())
    try:
        await worker.run()
    finally:
        await broker.close()
        await route.close()
        await client.aclose()


def _run_supervisor(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="argus-worker supervisor",
        description="Host-side supervisor managing argus-worker child processes.",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    try:
        settings = SupervisorSettings.from_env()
    except (ConfigError, ValueError) as err:
        print(f"argus-worker supervisor: {err}", file=sys.stderr)
        return 2
    level = "DEBUG" if args.verbose else settings.log_level
    configure_logging(level, settings.log_format)
    register_redacted_secret(settings.supervisor_token)
    try:
        asyncio.run(serve_supervisor(settings))
    finally:
        unregister_redacted_secret(settings.supervisor_token)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "supervisor":
        return _run_supervisor(args_list[1:])
    parser = argparse.ArgumentParser(prog="argus-worker", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--version", action="version", version=f"argus-worker {__version__}"
    )
    args = parser.parse_args(args_list)
    try:
        settings = WorkerSettings.from_env()
        store = store_from_env(os.environ, settings.options.workspaces_root)
        disk_pressure = pressure_from_env(os.environ)
    except (ConfigError, ValueError) as err:
        print(f"argus-worker: {err}", file=sys.stderr)
        return 2
    level = "DEBUG" if args.verbose else settings.log_level
    configure_logging(level, settings.log_format)
    register_redacted_secret(settings.bootstrap_token)
    try:
        asyncio.run(serve(settings, NativeSessionFactory(), store, disk_pressure))
    except ProxyUnavailable as err:
        print(f"argus-worker: {err}", file=sys.stderr)
        return 2
    finally:
        unregister_redacted_secret(settings.bootstrap_token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
