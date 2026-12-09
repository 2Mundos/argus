"""Pick the engine for a claimed task: the harness, and the paired executor if any.

The harness is the CLI the session drives (`ExecutionSelection.harness`, or the
engine lease's provider when the task carries no selection). A paired executor is a
second account the harness reaches through `argus-delegate <executor>` inside the
container: its env goes to a mode-600 JSON file (`ARGUS_EXECUTOR_ENV_FILE`) so it
never collides with the harness env, and its token is an opaque lease token like any
other. Copilot is not ported: a copilot lease or chain entry fails the attempt with a
classified refusal.
"""

import json
from datetime import datetime

from argus_core.accounts import AccountLease
from argus_core.execution_chains import ResolvedSelector
from argus_core.tasks import ClaimedTask

from argus_worker.sessions import wiring
from argus_worker.sessions.agy import AgyEngine
from argus_worker.sessions.base import Session, SessionContext
from argus_worker.sessions.bridge import BridgeClaudeEngine
from argus_worker.sessions.claude import ClaudeEngine
from argus_worker.sessions.codex import CodexEngine
from argus_worker.sessions.cursor import CursorEngine
from argus_worker.sessions.engine import (
    UNSUPPORTED,
    Command,
    Engine,
    EngineSession,
    Outcome,
    Run,
)
from argus_worker.sessions.exec import ExecResult
from argus_worker.sessions.muse import MuseEngine
from argus_worker.sessions.wiring import HOME, File, Wiring, WiringError

# Providers the native worker applies. Copilot is deliberately absent.
RUNTIME_PROVIDERS = [
    "anthropic",
    "openai",
    "local",
    "custom",
    "cursor",
    "google",
    "muse",
]

EXECUTOR_ENV_FILE = f"{HOME}/executor-env.json"
MUSE_DEFAULT_MODEL = "muse-spark-1.3"

# Harness adapter by engine lease provider, for a task without an execution selection.
_BY_PROVIDER = {
    "anthropic": "claude",
    "custom": "claude",
    "local": "claude",
    "openai": "codex",
    "cursor": "agent",
    "google": "agy",
    "muse": "muse",
}

_EXECUTOR_BY_PROVIDER = {
    "anthropic": "claude",
    "openai": "codex",
    "cursor": "agent",
    "copilot": "copilot",
    "google": "agy",
    "muse": "muse",
    "local": "opencode",
    "custom": "opencode",
}

_EXECUTORS = {
    "agent": wiring.cursor,
    "agy": wiring.agy,
    "muse": wiring.muse,
    "opencode": wiring.opencode,
    "dsh": wiring.dsh,
    "codex": wiring.codex,
    "claude": wiring.claude,
}


class Refused:
    """An engine slot the worker cannot serve: every attempt on it fails, classified."""

    name = "refused"
    resumable = False

    def __init__(self, text: str) -> None:
        self.text = text

    def wiring(self, lease: AccountLease, ctx: SessionContext) -> Wiring:
        raise WiringError(self.text, UNSUPPORTED)

    async def prepare(self, ctx: SessionContext, env: dict[str, str]) -> None:
        return None

    def command(self, run: Run) -> Command:
        raise NotImplementedError

    def parse(self, result: ExecResult, now: datetime) -> Outcome:
        raise NotImplementedError

    async def close(self) -> None:
        return None


def copilot_refusal(role: str) -> str:
    return (
        f"copilot_not_supported: the native worker does not run Copilot as the {role}; "
        "use the NanoClaw channel or another route"
    )


def harness_engine(adapter: str, provider: str) -> Engine:
    if provider == "copilot" or adapter == "copilot":
        return Refused(copilot_refusal("harness"))
    if adapter == "claude":
        return (
            BridgeClaudeEngine(provider)
            if provider in ("custom", "local")
            else ClaudeEngine()
        )
    engines: dict[str, type[Engine]] = {
        "codex": CodexEngine,
        "agent": CursorEngine,
        "agy": AgyEngine,
        "muse": MuseEngine,
    }
    if adapter in engines:
        return engines[adapter]()
    return Refused(
        f"harness_not_supported: {adapter} is not a harness the native worker runs"
    )


def _build_executor_wiring(
    adapter: str,
    provider: str,
    ctx: SessionContext,
    *,
    harness_adapter: str | None = None,
) -> Wiring:
    if adapter == "copilot" or provider == "copilot":
        raise WiringError(copilot_refusal("executor"), UNSUPPORTED)
    lease = ctx.leases.get("executor")
    wire = _EXECUTORS.get(adapter)
    if lease is None or wire is None:
        raise WiringError(
            f"executor_not_supported: no executor route for {adapter}",
            UNSUPPORTED,
        )
    w = wire(lease, ctx.proxy)
    out = Wiring(files=list(w.files), opaque=set(w.opaque))
    out.files.append(File(EXECUTOR_ENV_FILE, json.dumps(w.env, sort_keys=True)))
    out.env["ARGUS_EXECUTOR_ENV_FILE"] = EXECUTOR_ENV_FILE
    # Expose non-colliding executor variables directly so `argus-delegate` sees them.
    if adapter != harness_adapter:
        base_keys = set(wiring.base_env(ctx.proxy))
        for k, v in w.env.items():
            if k not in base_keys:
                out.env[k] = v
    return out


def executor_wiring(sel: ResolvedSelector, *, harness_adapter: str | None = None):
    """The wiring an executor lease adds: its env in a file, its files and token."""
    adapter, provider = sel.selector.adapter, sel.selector.provider

    def build(ctx: SessionContext) -> Wiring:
        return _build_executor_wiring(
            adapter, provider, ctx, harness_adapter=harness_adapter
        )

    return build


def _leased_executor_wiring(task: ClaimedTask):
    """Executor wiring for a task without an execution selection when an executor lease is held."""

    def build(ctx: SessionContext) -> Wiring:
        lease = ctx.leases.get("executor")
        if lease is None:
            return Wiring()
        engine_lease = ctx.leases.get("engine")
        harness_adapter = (
            _BY_PROVIDER.get(engine_lease.provider) if engine_lease else None
        )
        if task.executor_model is not None:
            adapter = task.executor_model.executor
            provider = task.executor_model.provider
        else:
            provider = lease.provider
            adapter = _EXECUTOR_BY_PROVIDER.get(provider, provider)
        return _build_executor_wiring(
            adapter, provider, ctx, harness_adapter=harness_adapter
        )

    return build


class NativeSessionFactory:
    runtime_providers = RUNTIME_PROVIDERS

    def __init__(self) -> None:
        self.runtime_providers = list(RUNTIME_PROVIDERS)

    def create(self, task: ClaimedTask) -> Session:
        sel = task.execution
        if sel is not None:
            adapter = sel.harness.selector.adapter
            provider = sel.harness.selector.provider
            model: str | None = sel.harness.model
            effort = sel.harness.selector.effort
            more = (
                executor_wiring(sel.executor, harness_adapter=adapter)
                if sel.executor
                else None
            )
            return EngineSession(
                harness_engine(adapter, provider),
                task,
                model=model,
                effort=effort,
                more=more,
            )

        def resolve(lease: AccountLease) -> tuple[Engine, str | None]:
            provider = lease.provider
            adapter = _BY_PROVIDER.get(
                provider, "copilot" if provider == "copilot" else "claude"
            )
            model: str | None = None
            if task.harness_model and task.harness_model.provider == provider:
                model = task.harness_model.model
            elif provider == "muse":
                model = MUSE_DEFAULT_MODEL
            return harness_engine(adapter, provider), model

        initial_engine, initial_model = (
            resolve(task.engine_lease)
            if task.engine_lease is not None
            else (None, None)
        )
        return EngineSession(
            initial_engine,
            task,
            model=initial_model,
            more=_leased_executor_wiring(task),
            resolve_engine=resolve,
        )
