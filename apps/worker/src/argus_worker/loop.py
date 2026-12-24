"""The supervisor loop: register, heartbeat, claim, run one attempt at a time, leave.

One task at a time. Every report is fenced by the attempt the claim carried; a
`stale_attempt`, `not_assignee` or `not_claimed` answer means the claim is gone, so
the attempt ends without another report. An ask or quota pause keeps the attempt
and the lease: the worker waits for the resume steer and continues in place.
"""

import asyncio
import contextlib
import logging
import re
import sys
import threading
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

from argus_core.accounts import (
    AccountLease,
    ExhaustedReport,
    proxy_lease_has_raw_credential,
)
from argus_core.agents import AgentRuntime, AgentState
from argus_core.execution_chains import ExecutionReport
from argus_core.logging import (
    log_context,
    log_span,
    register_redacted_secret,
    unregister_redacted_secret,
)
from argus_core.runtime import Selection
from argus_core.tasks import ClaimedTask, TaskResult

from argus_worker.api_client import (
    CLAIM_LOST,
    ArgusClient,
    ArgusError,
    LeaseRef,
    Role,
    Steer,
)
from argus_worker.config import WorkerSettings
from argus_worker.launch_write import join_durable_write
from argus_worker.proxy_ca import PROXY_HINT, ProxyCa, ProxyUnavailable
from argus_worker.runner import (
    INSTANCE_LABEL,
    ContainerRunner,
    ContainerSpec,
    DockerError,
    LaunchRefused,
    Mount,
    session_tmpfs,
)
from argus_worker.runtime import ProjectRuntimeResolver
from argus_worker.sessions.base import (
    Directive,
    Session,
    SessionContext,
    SessionFactory,
)
from argus_worker.sessions.bridge import needs_host_gateway
from argus_worker.sessions.exec import DockerExec
from argus_worker.sessions.wiring import (
    CA_CONTAINER_PATH,
    SCRATCH,
    SCRATCH_ENV,
    ProxySettings,
)
from argus_worker.workspace.depcache import (
    DepCache,
    DepScope,
    Prepared,
    StoreUntrusted,
)
from argus_worker.workspace.depprep import DepPrep, PreparedEco, PrepFailure

log = logging.getLogger("argus_worker")

_REOWN_ROUNDS = 3
_LEFTOVER_KEY = "leftover"
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_FENCE_HEX = re.compile(r"[0-9a-f]{32}")
_REOWN_TIMEOUT_S = 30
_REOWN_CREATE_TIMEOUT_S = 20
_REOWN_SETTLE_TIMEOUT_S = 20
_REOWN_REMOVE_TIMEOUT_S = 10
_LAUNCH_REAP_TIMEOUT_S = 60
_LAUNCH_STOP_TIMEOUT_S = 30
_START_TIMEOUT_S = 120
_DISCARD_TIMEOUT_S = 10
_SCRUB_LABEL = "argus.scrub"
_REOWN_MOUNT = "/attempt"

MAX_TRANSIENT_RETRIES = 3
# A COMPLETE refused for a missing deliverable is sent back this often before the
# task fails (the NanoClaw channel resends up to MAX_RESENDS = 3).
MAX_DELIVERABLE_NUDGES = 3

TMP = "/tmp"  # noqa: S108 - a container path
_MIB = 1024 * 1024
_STORAGE_TIMEOUT_S = 10
# Failures a full session volume explains; a provider's or the engine route's own
# failure keeps its class.
_STORAGE_REASONS = frozenset({"worker_fail", "session_lost"})
_ENOSPC = re.compile(
    r"no space left on device|\bENOSPC\b|\berrno 28\b|\bos error 28\b", re.IGNORECASE
)

# Providers the credential proxy deliberately does not carry: a `local` lease holds no
# secret and is used as delivered.
UNPROXIED_PROVIDERS = frozenset({"local"})


ExecutionReason = Literal[
    "quota",
    "provider_unavailable",
    "auth_missing",
    "auth_expired",
    "not_installed",
    "model_not_served",
    "provider_protocol",
    "provider_transport",
]

_EXECUTION_REASONS: dict[str | None, ExecutionReason] = {
    "quota": "quota",
    "provider_unavailable": "provider_unavailable",
    "auth_missing": "auth_missing",
    "auth_expired": "auth_expired",
    "not_installed": "not_installed",
    "model_not_served": "model_not_served",
    "provider_protocol": "provider_protocol",
    "provider_transport": "provider_transport",
}


def _map_execution_reason(fail_reason: str, exec_reason: str | None) -> ExecutionReason:
    mapped = _EXECUTION_REASONS.get(exec_reason)
    if mapped is not None:
        return mapped
    return (
        "provider_unavailable"
        if fail_reason == "account_unavailable"
        else "provider_protocol"
    )


def _connect_secrets(connect_url: str | None) -> list[str]:
    """The CONNECT URL and its password: values no engine output may carry."""
    if not connect_url:
        return []
    return [connect_url, urlsplit(connect_url).password or ""]


def deliverable_missing_nudge(message: str) -> str:
    """What the session is told when Argus refuses a COMPLETE with `deliverable_missing`
    or `noop_refused`."""
    return (
        f"[Argus] Your COMPLETE was rejected: {message}. Report the missing evidence, "
        "then complete again in this attempt. For an existing or merged PR, name its "
        "URL in a progress message or COMPLETE; do not create a replacement PR."
    )


@dataclass(frozen=True)
class Storage:
    """The session's writable volumes when it was asked about: `full` names the one
    that is out of space and what bounds it, None when none is."""

    use: str = ""
    full: str | None = None


def read_storage(df: str, tmpfs_size: str) -> Storage:
    """Read `df -Pk`. A volume is full below a tenth free, or below 256 MiB for a
    larger one: the write that failed may have been removed again since."""
    use: list[str] = []
    full: str | None = None
    for line in df.splitlines():
        f = line.split()
        if len(f) < 6 or f[-1] not in (TMP, SCRATCH) or not (f[1] + f[3]).isdigit():
            continue
        size, free = int(f[1]) // 1024, int(f[3]) // 1024
        use.append(f"{f[-1]} {free} MiB free of {size} MiB")
        if full is None and int(f[3]) * 1024 < min(int(f[1]) * 1024 // 10, 256 * _MIB):
            full = f"session storage is full: {use[-1]}; " + (
                f"it is memory-backed and bounded by ARGUS_WORKER_TMPFS_SIZE={tmpfs_size}"
                if f[-1] == TMP
                else "free disk space on the worker host"
            )
    return Storage("; ".join(use), full)


def undelivered_reply_error(err: ArgusError, *, max_len: int = 2000) -> str:
    """NanoClaw channel wording for a permanent delivery refusal (`argus.ts` ~6656)."""
    return (
        f"The worker's reply could not be delivered ({err.status} {err.code}): "
        f"{err.message}"
    )[:max_len]


class Nudged(Exception):
    """The session was told why its report was rejected; it reports again."""


class GaveUp(Exception):
    """A report kept failing transiently; the lease expiry will release the claim."""


@dataclass(frozen=True)
class Refusal:
    """The environment cannot run this task: the task is blocked with a typed reason."""

    reason: str
    error: str
    workspace_refused: bool = False


class AttemptHooks(Protocol):
    """Extension points around one attempt (native-worker spec 3.1, Phase 3d).

    `before_start` runs after the leases and before the container starts; a `Refusal`
    blocks the task. `after_attempt` runs once per attempt that was not refused, after
    the session and container are gone and whether or not the claim is still held;
    `completed` is true when the attempt delivered its result. Neither may raise.
    """

    async def before_start(self, task: ClaimedTask) -> Refusal | None: ...

    async def after_attempt(self, task: ClaimedTask, *, completed: bool) -> None: ...


@dataclass
class Claim:
    """A held claim that has no session yet; its `lost` event carries over to the
    attempt."""

    task: ClaimedTask
    lost: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class Attempt:
    task: ClaimedTask
    session: Session
    container: str
    container_id: str | None = (
        None  # exact id from `docker run -d`; None = not launched
    )
    steers: asyncio.Queue[Steer] = field(default_factory=asyncio.Queue)
    lost: asyncio.Event = field(default_factory=asyncio.Event)
    resumed: asyncio.Event = field(default_factory=asyncio.Event)
    exited: asyncio.Future[Any] | None = None
    engine_lease: AccountLease | None = None
    nudged: set[str] = field(default_factory=set)
    deliverable_nudges: int = 0
    completed: bool = False
    scratch_full: asyncio.Future[str] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )  # set once, when the scratch outgrew its limit

    @property
    def number(self) -> int:
        return self.task.attempt


class ScrubUnsettled(TimeoutError):
    """A helper creation whose outcome is unknown: the docker client was abandoned
    before it answered, and nothing proves the daemon will not still create it."""


def _create_settled(result: tuple[int, str, str]) -> bool:
    """Whether a `docker create` answer proves the creation is over: the daemon made
    the container (an id on stdout, exit 0: it is then found and removed by its
    label) or rejected the request with its own error response. Any other exit (a
    lost connection, a client error, an unrecognised failure) says nothing about
    whether the daemon will still create it."""
    code, out, err = result
    if code == 0:
        return bool(out.strip())
    return "error response from daemon" in err.lower()


@dataclass
class ScrubState:
    """Two independent facts about one helper. `settled`: its creation is known (its
    docker client answered, or a container carrying its token was observed); unsettled
    means the daemon may still create it later. `removed`: a removal pass completed and
    a re-query showed no container of the token. The fence around the attempt may be
    lifted only when both hold; a helper that may still mount the tree keeps it."""

    settled: bool = False
    removed: bool = False


class Worker:
    def __init__(
        self,
        settings: WorkerSettings,
        client: ArgusClient,
        factory: SessionFactory,
        runner: ContainerRunner,
        hooks: AttemptHooks | None = None,
        ca: ProxyCa | None = None,
        runtime: ProjectRuntimeResolver | None = None,
        dep_cache: DepCache | None = None,
        dep_prep: DepPrep | None = None,
    ) -> None:
        self.hooks = hooks
        self._attempt_cids: dict[str, str] = {}
        # launch tokens whose container this process still owns (start in flight or
        # session running); any other record on disk is resolved by `_reap_launch`
        self._active_launches: set[str] = set()
        self._attempt_launch: dict[str, str] = {}
        self._unsettled: set[str] = set()  # attempts whose container may still start
        self.dep_cache = dep_cache
        self.dep_prep = dep_prep
        self.ca = ca
        self.project_runtime = runtime
        self._completed: set[str] = set()
        self.settings = settings
        self.client = client
        self.factory = factory
        self.runner = runner
        self.stop = asyncio.Event()
        self.drain = asyncio.Event()
        self.current: Attempt | None = None
        # The claim being prepared: no session yet, but its lease must not lapse and
        # its loss must be noticed.
        self.preparing: Claim | None = None
        self.left = False
        self.tasks_run = 0
        self._acks: list[str] = []
        self._heartbeat_task: asyncio.Task[None] | None = None
        self.heartbeat_interval_s = 30
        self.scratch_check_s = 30.0

    # -- lifecycle -----------------------------------------------------------------

    async def run(self) -> None:
        s = self.settings
        reg = await self.client.register(
            s.bootstrap_token, s.name, list(s.capabilities)
        )
        self.heartbeat_interval_s = reg.heartbeat_interval_s
        agent_id = reg.agent.get("id")
        with log_context(
            agent_id=agent_id if isinstance(agent_id, str) else None,
            instance_id=s.instance_id,
        ):
            await self._run_registered()

    async def _run_registered(self) -> None:
        # Anything a crashed predecessor of this instance left behind goes first.
        await self.runner.reap_orphans()
        if on_startup := getattr(self.hooks, "on_startup", None):
            await on_startup()
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        try:
            if self.ca is not None:
                await self._startup_ca(self.ca)
            await self._claim_loop()
        finally:
            await self.shutdown()

    async def _refresh_ca(self, ca: ProxyCa) -> None:
        """Tasks may share this worker's uid, with the dependency cache on or off: the
        CA is never written through any instance's workspace."""
        root = Path(self.settings.options.workspaces_root)
        await ca.refresh(self.client, (root, root / self.settings.instance_id))

    async def _startup_ca(self, ca: ProxyCa) -> None:
        try:
            await self._refresh_ca(ca)
        except ArgusError as err:
            if err.proxy_unavailable:
                raise ProxyUnavailable(
                    f"the credential proxy is unavailable ({err.code}): {PROXY_HINT}"
                ) from err
            raise

    async def shutdown(self) -> None:
        """Stop the attempt, flush, stop heartbeats, then leave. No heartbeat can
        follow the leave: the heartbeat task is gone before the call."""
        cur = self.current
        if cur is not None:
            await self._teardown(cur)
        task, self._heartbeat_task = self._heartbeat_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._acks:  # the last steer acks go out before the leave, never after
            with contextlib.suppress(ArgusError):
                await self.beat()
        if not self.left:
            self.left = True
            try:
                await self.client.leave()
            except ArgusError as err:
                log.warning("leave failed: %s", err)

    def request_stop(self) -> None:
        self.stop.set()

    def request_drain(self) -> None:
        self.drain.set()

    # -- heartbeat -----------------------------------------------------------------

    def runtime(self) -> AgentRuntime:
        s = self.settings
        return AgentRuntime(
            worker_version=s.version,
            node_id=s.node_id,
            features=list(s.features),
        )

    async def beat(self) -> None:
        if self.left:
            return
        cur = self.current
        claim = cur or self.preparing
        held = claim.task if claim else None
        leases = [LeaseRef(task_id=held.id, attempt=held.attempt)] if held else []
        acks, self._acks = self._acks, []
        try:
            res = await self.client.heartbeat(leases, self.runtime(), acks)
        except ArgusError:
            self._acks = acks + self._acks
            raise
        self.heartbeat_interval_s = res.heartbeat_interval_s
        if res.state == AgentState.DRAINING:
            self.drain.set()
        elif res.state in (AgentState.LOST, AgentState.GONE):
            self.stop.set()
        if claim is None:
            return
        for rej in res.rejected:
            task = claim.task
            mine = rej.task_id == task.id and rej.attempt == task.attempt
            if mine and rej.code in CLAIM_LOST:
                claim.lost.set()
        if cur is None:
            return  # a steer stays pending until a session can take it
        for steer in res.steers:
            if steer.task_id == cur.task.id and steer.attempt == cur.number:
                cur.steers.put_nowait(steer)
        if (
            not cur.lost.is_set()
            and not self.stop.is_set()
            and (on_hb := getattr(self.hooks, "on_heartbeat", None)) is not None
        ):
            await on_hb(cur.task)

    async def _heartbeat_loop(self) -> None:
        while not self.stop.is_set():
            cur = self.current
            with log_context(
                task_id=cur.task.id if cur else None,
                attempt=cur.number if cur else None,
            ):
                try:
                    await self.beat()
                except ArgusError as err:
                    log.warning("heartbeat failed: %s", err)
                except Exception:  # transport error: try again next beat
                    log.exception("heartbeat error")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), self.heartbeat_interval_s)

    # -- claiming ------------------------------------------------------------------

    async def _claim_loop(self) -> None:
        s = self.settings
        while not self.stop.is_set() and not self.drain.is_set():
            # No attempt of this worker runs here, so housekeeping cannot race one.
            if on_idle := getattr(self.hooks, "on_idle", None):
                try:
                    await on_idle()
                except Exception:
                    log.exception("idle housekeeping failed")
            claim = asyncio.ensure_future(
                self.client.claim(
                    list(s.capabilities),
                    self.factory.runtime_providers,
                    s.claim_wait_s,
                )
            )
            stopper = asyncio.ensure_future(self.stop.wait())
            done, _ = await asyncio.wait(
                {claim, stopper}, return_when=asyncio.FIRST_COMPLETED
            )
            stopper.cancel()
            if claim not in done:
                claim.cancel()  # leave releases a claim the server made meanwhile
                return
            try:
                task = claim.result()
            except ArgusError as err:
                if err.proxy_unavailable:
                    log.error(
                        "claim refused: the credential proxy is unavailable (%s); %s",
                        err.code,
                        PROXY_HINT,
                    )
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.stop.wait(), s.config_backoff_s)
                    continue
                log.warning("claim failed: %s", err)
                return await self._after_claim_error(err)
            if task is None:
                continue
            # Everything the attempt spawns (session pump, relays) inherits this.
            with log_context(task_id=task.id, attempt=task.attempt):
                log.info("task claimed")
                await self._run_attempt(task)
            self.tasks_run += 1
            if not s.options.keep_alive:
                return

    async def _after_claim_error(self, err: ArgusError) -> None:
        if not err.permanent:
            return
        self.stop.set()

    # -- one attempt ---------------------------------------------------------------

    async def _lease(
        self, task: ClaimedTask, role: Role, providers: list[str]
    ) -> AccountLease:
        return await self.client.lease(
            providers,
            task_id=task.id,
            attempt=task.attempt,
            role=role,
        )

    def _container_env(
        self, task: ClaimedTask, leases: Mapping[Role, AccountLease]
    ) -> dict[str, str]:
        env = {"ARGUS_TASK_ID": task.id, "ARGUS_ATTEMPT": str(task.attempt)}
        for role, lease in leases.items():
            if lease.proxy is None:
                continue
            tag = role.upper()
            env[f"ARGUS_PROXY_TOKEN_{tag}"] = lease.proxy.token
            if lease.proxy.base_url:
                env[f"ARGUS_PROXY_URL_{tag}"] = lease.proxy.base_url
        if enrich := getattr(self.hooks, "container_env", None):
            enrich(task, env, leases)
        return env

    async def _claim_leases(self, task: ClaimedTask) -> dict[Role, AccountLease]:
        """The leases the claim delivered through the credential proxy. A lease for a
        provider the proxy carries that is inline, or has no proxy delivery, is
        refused. When the agent already held an engine lease the claim returns none
        (`reserve` off): that lease is read again, still proxy-delivered."""
        leases: dict[Role, AccountLease] = {}
        for role, lease in (
            ("engine", task.engine_lease),
            ("executor", task.executor_lease),
        ):
            if lease is None and role == "engine":
                lease = await self._lease(task, role, self.factory.runtime_providers)
            if lease is None:
                continue
            if lease.provider not in UNPROXIED_PROVIDERS and (
                proxy_lease_has_raw_credential(lease.credential) or lease.proxy is None
            ):
                raise ArgusError(
                    409,
                    "lease_not_proxied",
                    f"the {role} lease for {lease.provider} was not delivered "
                    "through the credential proxy",
                )
            leases[role] = lease
        return leases

    async def _run_attempt(self, task: ClaimedTask) -> None:
        claim = self.preparing = Claim(task)
        try:
            await self._run_claimed(claim)
        finally:
            self.preparing = None

    async def _run_claimed(self, claim: Claim) -> None:
        task = claim.task
        image = self.settings.options.agent_image
        runtime_selection: Selection | None = None
        if self.project_runtime is not None:
            async with log_span(log, "project_runtime"):
                outcome = await self.project_runtime.prepare(task)
            if outcome.held or self._abandoned(claim):
                return
            image = outcome.image
            runtime_selection = outcome.selection
        leases: dict[Role, AccountLease] = {}
        try:
            async with log_span(log, "leases"):
                leases = await self._claim_leases(task)
                if self.ca is not None:
                    await self._refresh_ca(self.ca)
        except ArgusError as err:
            if not self._abandoned(claim):
                await self._preflight_failed(task, err)
            await self._release(("engine", "executor"))
            return
        task = task.model_copy(update={"engine_lease": None, "executor_lease": None})
        hooks = self.hooks
        if hooks is None:
            await self._run_container(
                claim, task, leases, image=image, runtime_selection=runtime_selection
            )
            return
        async with log_span(log, "preflight") as span:
            refusal = await self._preflight(claim, hooks, task)
            if refusal is not None:
                span.set_outcome("refused")
            elif self._abandoned(claim):
                span.set_outcome("lost" if claim.lost.is_set() else "cancelled")
        if refusal is not None:
            if not self._abandoned(claim):
                await self._block_refused(task, refusal)
            await self._release(leases)
            return
        self._completed.discard(task.id)
        try:
            await self._confirm_claim(claim)
            await self._run_container(
                claim, task, leases, image=image, runtime_selection=runtime_selection
            )
        finally:
            self.preparing = None  # the attempt is over: stop renewing its lease
            async with log_span(log, "checkpoint"):
                await hooks.after_attempt(task, completed=task.id in self._completed)
            self._completed.discard(task.id)

    def _abandoned(self, claim: Claim) -> bool:
        """Nothing more may start or be reported for this claim."""
        return claim.lost.is_set() or self.stop.is_set()

    async def _preflight(
        self, claim: Claim, hooks: AttemptHooks, task: ClaimedTask
    ) -> Refusal | None:
        """`before_start`, cancelled and awaited if the claim is lost or the worker
        stops first. A drain lets it finish."""
        if self._abandoned(claim):
            return None
        work = asyncio.ensure_future(hooks.before_start(task))
        waiters = [
            asyncio.ensure_future(claim.lost.wait()),
            asyncio.ensure_future(self.stop.wait()),
        ]
        try:
            await asyncio.wait({work, *waiters}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()
            if not work.done():
                work.cancel()
                await asyncio.wait({work})
        return None if work.cancelled() else work.result()

    async def _confirm_claim(self, claim: Claim) -> None:
        """Renew once after the preflight, so a claim that ended since the last
        heartbeat is seen before anything starts. One that cannot be confirmed counts
        as lost: its lease expiry releases it."""
        for _ in range(MAX_TRANSIENT_RETRIES):
            if self._abandoned(claim):
                return
            try:
                await self.beat()
                return
            except Exception as err:
                log.warning("could not confirm the claim: %s", err)
        claim.lost.set()

    async def _release(self, roles: Iterable[Role]) -> None:
        for role in roles:
            with contextlib.suppress(ArgusError):
                await self.client.release(role)

    async def _block_refused(self, task: ClaimedTask, refusal: Refusal) -> None:
        log.warning("Environment preflight failed: %s", refusal.reason)
        with contextlib.suppress(ArgusError):
            await self.client.block(
                task.id,
                task.attempt,
                refusal.reason,
                refusal.error,
                workspace_refused=refusal.workspace_refused,
            )
        if not refusal.workspace_refused:
            return
        # The block recorded `nothing_to_save` with the claim end; an older server
        # ignores the flag, so say it with the report it accepts, now that the claim
        # has ended (a report while it is open is refused `claim_open`).
        detail = f"{refusal.reason}: refused before a workspace was created"
        for state in ("running", "nothing_to_save"):
            try:
                await self.client.report_checkpoint(
                    task.id,
                    task.attempt,
                    state,
                    detail if state == "nothing_to_save" else None,
                )
            except Exception as err:
                log.warning("Could not report the checkpoint step: %s %s", state, err)
                return

    async def _run_container(
        self,
        claim: Claim,
        task: ClaimedTask,
        leases: dict[Role, AccountLease],
        *,
        image: str | None = None,
        runtime_selection: Selection | None = None,
    ) -> None:
        if self._abandoned(claim):
            await self._release(leases)
            return
        s = self.settings
        name = f"argus-{s.instance_id}-{task.id[:12]}-{task.attempt}"
        workspace = None
        if session_workdir := getattr(self.hooks, "session_workdir", None):
            workspace = session_workdir()
        deps = await self._prepare_deps(task, name, workspace)
        scratch = await self._prepare_scratch(name, cleared=deps is not None)
        preps: list[PreparedEco] = []
        try:
            preps, failure = await self._prepare_ecosystems(
                task, name, workspace, runtime_selection
            )
            if failure is not None:
                # A required ecosystem could not be prepared: hold the task
                # before the container (and any model work) starts, so the
                # deliver gate is not left to fail after a full attempt.
                if not self._abandoned(claim):
                    await self._hold_for_prep(task, failure)
                await self._release(leases)
                return
            await self._run_in_container(
                claim,
                task,
                leases,
                name,
                deps,
                image,
                runtime_selection,
                preps,
                scratch,
            )
        finally:
            await self._finish_attempt_dirs(name, deps, preps, workspace, scratch)

    async def _clear_scratch(self, cache: DepCache) -> None:
        """Remove what an earlier attempt or a crash left under this instance's
        scratch. Only call it once docker reports nothing of this instance alive."""
        scratch = cache.root / "scratch" / self.settings.instance_id
        try:
            await asyncio.to_thread(cache.discard_dir, scratch)  # crash leftover
        except OSError as err:
            # Debris the worker cannot delete must not block every later task:
            # park it in quarantine (the startup orphan reaper already ran).
            log.warning("dependency scratch cleanup failed: %s", err)
            for child in await asyncio.to_thread(
                cache.scratch_children, self.settings.instance_id
            ):
                await self._quarantine(cache, child, _LEFTOVER_KEY)
            await asyncio.to_thread(cache.discard_dir, scratch)

    async def _prepare_scratch(self, name: str, *, cleared: bool) -> Path | None:
        """The attempt's disk-backed `TMPDIR` and package caches (dependency-cache spec
        3.9). None keeps them in the container's `/tmp`: never a failed attempt."""
        cache = self.dep_cache
        if cache is None or not self.settings.scratch:
            return None
        try:
            if not cleared:
                if not await self._scratch_is_idle():
                    raise OSError("an earlier container may still use it")
                await self._clear_scratch(cache)
            path = cache.root / "scratch" / self.settings.instance_id / f"{name}-tmp"
            return await asyncio.to_thread(cache.make_session_scratch, path)
        except OSError as err:
            log.warning(
                "session scratch unavailable, temporary files and caches stay in the "
                "container's %s /tmp: %s",
                self.settings.tmpfs_size,
                err,
            )
            return None

    async def _prepare_deps(
        self, task: ClaimedTask, name: str, workspace: str | None
    ) -> Prepared | None:
        """The attempt's private dependency cache directory; None leaves installs
        cold. A cache failure never fails the attempt."""
        cache = self.dep_cache
        if cache is None or not cache.blobs or not task.project or workspace is None:
            return None
        scratch = cache.root / "scratch" / self.settings.instance_id
        scope = DepScope(task.project, str(task.prompt_trust))
        if not await self._scratch_is_idle():
            return None  # cold install; nothing under scratch is touched
        try:
            await self._clear_scratch(cache)
            deps = await asyncio.to_thread(
                cache.prepare, scope, Path(workspace), scratch / name
            )
        except OSError as err:
            log.warning("dependency cache unavailable: %s", err)
            return None
        r = deps.report
        log.info(
            "dependency cache: %d hit(s), %d miss(es), %d integrity failure(s), %d bytes",
            len(r.hits),
            len(r.misses),
            len(r.integrity_failures),
            r.bytes,
        )
        return deps

    async def _finish_deps(self, deps: Prepared | None, workspace: str | None) -> None:
        cache = self.dep_cache
        if cache is None or deps is None:
            return
        try:
            done = await asyncio.to_thread(
                cache.harvest, deps, Path(workspace) if workspace else None
            )
            log.info(
                "dependency cache: admitted %d blob(s) (%d bytes), evicted %d",
                done.admitted,
                done.admitted_bytes,
                done.evicted,
            )
        except OSError as err:
            log.warning("dependency cache harvest failed: %s", err)
        finally:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(cache.discard, deps)

    async def _prepare_ecosystems(
        self,
        task: ClaimedTask,
        name: str,
        workspace: str | None,
        selection: Selection | None,
    ) -> tuple[list[PreparedEco], PrepFailure | None]:
        """Host-prepared ecosystems (dependency-cache spec 3.6) for the declared
        selection. Returns the prepared copies and the first required failure,
        if any; optional failures are logged and leave the install cold."""
        prep, cache = self.dep_prep, self.dep_cache
        if (
            prep is None
            or cache is None
            or workspace is None
            or selection is None
            or not selection.ecosystems
        ):
            return [], None
        if not await self._scratch_is_idle():
            required = next((e for e in selection.ecosystems if e.required), None)
            if required is None:
                return [], None
            return [], PrepFailure(
                required,
                "an earlier container of this worker may still be running; "
                "its dependency directories are left untouched",
            )
        if selection.state != "ready" or selection.image is None:
            required = next((e for e in selection.ecosystems if e.required), None)
            if required is None:
                return [], None
            return [], PrepFailure(
                required, "the project runtime image is not ready to prepare it"
            )
        scope = DepScope(task.project, str(task.prompt_trust))
        scratch = cache.root / "scratch" / self.settings.instance_id / f"{name}-preps"
        async with log_span(log, "dep_prep"):
            outcome = await prep.prepare(
                scope=scope,
                workspace=Path(workspace),
                image=selection.image.ref,
                image_id=selection.image.id,
                ecosystems=selection.ecosystems,
                scratch=scratch,
            )
        required = next((f for f in outcome.failures if f.required), None)
        return outcome.prepared, required

    async def _hold_for_prep(self, task: ClaimedTask, failure: PrepFailure) -> None:
        error = (
            f"dependency preparation failed for {failure.ref.id} "
            f"({failure.ref.lockfile}): {failure.error}"
        )
        if self.project_runtime is None:
            log.error("%s; no project runtime resolver to hold the task", error)
            return
        await self.project_runtime.hold(task, error)

    async def _finish_attempt_dirs(
        self,
        name: str,
        deps: Prepared | None,
        preps: Sequence[PreparedEco],
        workspace: str | None,
        scratch: Path | None = None,
    ) -> None:
        """Dispose of the attempt's cache directories after its container is gone.

        Destructive steps run only once docker confirms the container stopped; when
        that cannot be confirmed the directories are moved to quarantine untouched.
        Never raises (cancellation aside): teardown and lease release already happened.
        """
        if self.dep_cache is None:
            return
        stopped = False
        cid = self._attempt_cids.pop(name, None)
        token = self._attempt_launch.pop(name, None)
        unsettled = name in self._unsettled
        self._unsettled.discard(name)
        if token is not None:
            # Teardown relinquishes the token even when create returned no ID.
            # Its durable record must remain visible to the recovery sweep.
            self._active_launches.discard(token)
        # A stopped container with a start request in flight is not safe to sweep
        # by ID. The leftover group also requires all launch records to be resolved.
        key = _LEFTOVER_KEY if unsettled else cid or _LEFTOVER_KEY
        try:
            # a launch that gave no id may still produce a container: the absence of
            # its name proves nothing, so only a known id can confirm a stop
            stopped = (
                (cid is not None or token is None) and not unsettled
            ) and await self.runner.confirm_stopped(name, container_id=cid)
            if not stopped:
                log.warning("container %s is not confirmed stopped; quarantining", name)
            dirs = [got.attempt_dir for got in preps]
            await self._finish_dirs([*dirs, scratch] if scratch else dirs, key, stopped)
        finally:
            if stopped:
                await self._finish_deps(deps, workspace)
            elif deps is not None:
                await self._quarantine(self.dep_cache, deps.dir, key)
        await self._sweep_quarantine(skip=key)

    async def _quarantine(self, cache: DepCache, path: Path, key: str) -> None:
        try:
            await asyncio.to_thread(cache.quarantine_attempt, path, key)
        except Exception as err:
            log.warning("quarantine of %s failed: %s", path, err)

    async def _finish_dirs(self, dirs: Sequence[Path], key: str, stopped: bool) -> None:
        cache = self.dep_cache
        if cache is None:
            return
        for path in dirs:
            if not stopped:
                await self._quarantine(cache, path, key)
                continue
            try:
                await self._discard_attempt(cache, path, key)
            except Exception as err:
                log.warning("attempt directory cleanup failed for %s: %s", path, err)
                await self._quarantine(cache, path, key)

    async def _discard_attempt(
        self, cache: DepCache, attempt_dir: Path, key: str, *, quarantine: bool = True
    ) -> None:
        """Host-side removal. Entries another uid left unreadable are first
        re-permissioned by a bounded one-shot container of the operator's own agent
        image (never the project image) running as that uid. Before each helper is
        created the attempt is fenced by one atomic rename into quarantine (the fence
        is part of the entry's name), so a creation that ends unsettled leaves the
        attempt protected without any further write; if the fence cannot be made no
        helper is created at all. The fence is lifted only once the creation is
        settled."""
        path = attempt_dir
        moved = path.relative_to(cache.root).parts[0] == "quarantine"
        for _ in range(_REOWN_ROUNDS):
            owners = await asyncio.to_thread(cache.discard_attempt, path)
            if not owners:
                if moved:
                    await asyncio.to_thread(
                        cache.drop_quarantine_key, self.settings.instance_id, key
                    )
                return
            for uid, gid in sorted(owners):
                token = uuid.uuid4().hex
                path = await asyncio.to_thread(cache.fence_begin, path, key, token)
                moved = True
                state = ScrubState()
                stuck = False
                try:
                    source = await asyncio.to_thread(cache.attempt_mount_source, path)
                    await self._reown_attempt(source, uid, gid, token, state)
                except ScrubUnsettled:
                    return  # fenced by name: nothing may touch it until observed
                finally:
                    if state.settled and state.removed:
                        try:
                            path = await asyncio.to_thread(cache.fence_end, path, token)
                        except OSError as err:
                            log.warning("scrub fence stays on %s: %s", path, err)
                            stuck = True
                if stuck:
                    return
        left = await asyncio.to_thread(cache.discard_attempt, path)
        if left and not moved and quarantine:
            await self._quarantine(cache, path, key)

    async def _sweep_quarantine(self, skip: str = "") -> None:
        """Retry one quarantined container group, only if its container is gone and
        no entry of it is fenced by an unsettled helper creation."""
        cache = self.dep_cache
        if cache is None:
            return
        instance = self.settings.instance_id
        try:
            for key in (await asyncio.to_thread(cache.quarantine_keys, instance))[:20]:
                if key == skip or not await self._quarantine_owner_gone(key):
                    continue
                entries = await asyncio.to_thread(
                    cache.quarantine_entries, instance, key
                )
                handled = 0
                for entry in entries:
                    released = await self._fence_resolved(cache, entry)
                    if released is None:
                        continue  # still fenced: no mutation of any kind
                    await self._discard_attempt(cache, released, key, quarantine=False)
                    handled += 1
                if entries and not handled:
                    continue  # nothing could progress; look at the next group
                await asyncio.to_thread(cache.drop_quarantine_key, instance, key)
                return
        except Exception as err:
            log.warning("quarantine sweep failed: %s", err)

    async def _fence_resolved(self, cache: DepCache, entry: Path) -> Path | None:
        """The entry's unfenced path, or None while it stays fenced. A fence is lifted
        only by *observing* the late helper container and removing it by id (it is
        never started); the mere absence of the container proves nothing."""
        token = cache.fence_token(entry)
        if token is None:
            return entry
        if not _FENCE_HEX.fullmatch(token):
            return None
        try:
            if not await self._remove_scrub(token):
                return None
            return await asyncio.to_thread(cache.fence_end, entry, token)
        except Exception as err:
            log.warning("scrub fence %s unresolved: %s", token, err)
            return None

    async def _validate_mounts(
        self, spec: ContainerSpec, root: str
    ) -> list[Mount] | None:
        """Before anything is launched: no bind source may reach the private store, and
        none may go through a name that is seen to be replaceable before Docker
        resolves it at start, by another user or by a task. Tasks may share this
        worker's uid, so every instance's workspace and every writable mount counts as
        theirs. Returns every mount with its canonical source (compared again once the
        container is created), or None (fail closed) when one is untrusted."""
        cache = self.dep_cache
        if cache is None:
            return []

        writable = [
            self.settings.options.workspaces_root,
            *(m.source for m in spec.mounts if not m.read_only),
        ]

        def check(cache: DepCache) -> list[Mount]:
            return [
                replace(
                    m,
                    source=cache.assert_mount_source(root)
                    if m.source == root
                    else cache.assert_bind_source(m.source, writable),
                )
                for m in spec.mounts
            ]

        try:
            return await asyncio.to_thread(check, cache)
        except OSError as err:
            log.warning("mount source untrusted, nothing started: %s", err)
            return None

    async def _launch_begin(
        self, spec: ContainerSpec, protect: bool
    ) -> ContainerSpec | None:
        """Durably record the launch before `docker run` (fail closed: no record, no
        launch). Returns the spec carrying the launch label (unchanged when there is no
        cache or nothing mounted to protect), or None when the record could not be
        written and attempt directories are mounted."""
        cache = self.dep_cache
        if cache is None:
            return spec
        token = uuid.uuid4().hex
        self._active_launches.add(token)
        finished = threading.Event()
        fault: list[BaseException] = []

        def write() -> None:
            try:
                cache.launch_begin(self.settings.instance_id, token)
            except BaseException as exc:
                fault.append(exc)
            finally:
                finished.set()

        writing = asyncio.ensure_future(asyncio.to_thread(write))
        try:
            outcome = await join_durable_write(writing, finished, fault)
            if outcome.cancelled:
                if outcome.settled and outcome.fault is None:
                    await self._drop_launch_before_create(token)
                raise asyncio.CancelledError
            if outcome.fault:
                err = outcome.fault
                if isinstance(err, OSError):
                    log.warning("container launch not recorded: %s", err)
                    return None if protect else spec
                raise err
            self._attempt_launch[spec.name] = token
            return replace(spec, launch_token=token)
        finally:
            if spec.name not in self._attempt_launch:
                self._active_launches.discard(token)

    async def _drop_launch_before_create(self, token: str) -> None:
        """No `docker create`/`run` was issued for this token: drop the record only
        when nothing carrying it is visible."""
        cache = self.dep_cache
        if cache is None:
            return
        try:
            looked = await asyncio.wait_for(
                self.runner.resolve_launch_token(
                    token, call_timeout_s=_REOWN_REMOVE_TIMEOUT_S
                ),
                _REOWN_REMOVE_TIMEOUT_S,
            )
        except Exception as err:
            log.warning(
                "launch %s not settled before create was issued: %s", token, err
            )
            return
        if looked.kind != "absent":
            return
        try:
            await asyncio.to_thread(cache.launch_end, self.settings.instance_id, token)
        except OSError as err:
            log.warning("launch record %s stays: %s", token, err)

    async def _discard_created(self, name: str, cid: str) -> None:
        """Remove a container that was created (and perhaps asked to start) but is not
        going to be used, by its exact id, and confirm it gone: a removed container
        cannot start later. The launch record goes only on that confirmation;
        otherwise it stays, the attempt's directories are not cleaned and scratch
        stays blocked until the recovery pass proves the container stopped."""
        try:
            gone = await self.runner.remove_created(
                cid, call_timeout_s=_DISCARD_TIMEOUT_S
            )
        except Exception as err:
            log.warning("created container %s not removed: %s", cid, err)
            gone = False
        if gone:
            await self._launch_known(name)
            self._unsettled.discard(name)
            return
        self._unsettled.add(name)
        token = self._attempt_launch.get(name)
        if token is not None:
            self._active_launches.discard(token)  # the recovery pass owns it now

    async def _launch_known(self, name: str) -> None:
        """The start returned an id: the record is no longer needed. A record that
        cannot be removed stays (it only ever blocks, never frees, scratch)."""
        cache, token = self.dep_cache, self._attempt_launch.get(name)
        if cache is None or token is None:
            return
        try:
            await asyncio.to_thread(cache.launch_end, self.settings.instance_id, token)
        except OSError as err:
            log.warning("launch record %s stays: %s", token, err)

    async def _launch_unknown(self, name: str, err: BaseException) -> None:
        """`docker run` gave no id. A daemon error response, or a spec refused before
        docker was called, settles it. Otherwise look the container up by its launch
        token: if it exists it is stopped by id (ownership proven) and its id recorded;
        if not, the record stays, scratch stays blocked, and the attempt's directories
        are quarantined untouched. Absence never proves the daemon will not create it."""
        cache, token = self.dep_cache, self._attempt_launch.get(name)
        if cache is None or token is None:
            return
        if isinstance(err, LaunchRefused) or (
            isinstance(err, ValueError) and not isinstance(err, DockerError)
        ):
            self._active_launches.discard(token)
            self._attempt_launch.pop(name, None)
            with contextlib.suppress(OSError):
                await asyncio.to_thread(
                    cache.launch_end, self.settings.instance_id, token
                )
            return
        self._active_launches.discard(token)  # from here the resolver owns it
        if (cid := await self._reap_launch(token)) is not None:
            self._attempt_cids[name] = cid

    async def _reap_launch(self, token: str) -> str | None:
        """`_reap_launch_unbounded` under one deadline: the whole recovery (lookup,
        stop, confirmation) is cancelled, with its docker clients killed and reaped,
        when it overruns. The launch record then stays and scratch stays blocked."""
        try:
            return await asyncio.wait_for(
                self._reap_launch_unbounded(token), _LAUNCH_REAP_TIMEOUT_S
            )
        except TimeoutError:
            log.warning("launch %s recovery timed out; its record stays", token)
            return None

    async def _reap_launch_unbounded(self, token: str) -> str | None:
        """Find the container of one launch record by its label, stop it by id after
        proving it ours, and drop the record. Returns its id, or None when nothing
        was observed or anything could not be proven (the record then stays)."""
        cache = self.dep_cache
        if cache is None:
            return None
        try:
            looked = await asyncio.wait_for(
                self.runner.resolve_launch_token(
                    token, call_timeout_s=_REOWN_REMOVE_TIMEOUT_S
                ),
                _REOWN_REMOVE_TIMEOUT_S,
            )
        except Exception as err:
            log.warning("launch %s unresolved: %s", token, err)
            return None
        if looked.kind == "unsettled":
            return None
        if looked.kind == "absent":
            # A create request may still arrive at the daemon after this lookup.
            return None
        cid = looked.container_id
        assert cid is not None
        try:
            try:
                await asyncio.wait_for(
                    self.runner.stop(cid, self.settings.stop_grace_s),
                    _LAUNCH_STOP_TIMEOUT_S,
                )  # overrunning cancels (kills, reaps) its docker clients
            except TimeoutError:
                log.warning("stop of launch %s overran; confirming by id", token)
            if not await self.runner.remove_created(
                cid, call_timeout_s=_DISCARD_TIMEOUT_S
            ):
                return None
        except Exception as err:
            log.warning("launch %s unresolved: %s", token, err)
            return None
        try:
            await asyncio.to_thread(cache.launch_end, self.settings.instance_id, token)
        except OSError as err:
            log.warning("launch record %s stays: %s", token, err)
        return cid

    async def _launches_resolved(self) -> bool:
        cache = self.dep_cache
        if cache is None:
            return True
        try:
            tokens = await asyncio.to_thread(
                cache.launch_tokens, self.settings.instance_id
            )
        except StoreUntrusted:
            return True  # an unusable store: nothing in it can be touched, and the
            # steps that need it report the real error
        except OSError:
            return False
        clear = True
        for token in tokens:
            if token in self._active_launches or (
                self.dep_prep is not None and token in self.dep_prep.active_launches
            ):
                continue  # this process's own live session or prep container
            if await self._reap_launch(token) is None:
                clear = False
        return clear

    async def _scratch_is_idle(self) -> bool:
        """True only when docker positively reports no container of this instance that
        could still hold a scratch directory open. This is a fact about docker, not
        about this process, so it survives a failed quarantine, later attempts and a
        worker restart; an unanswered query counts as "not idle"."""
        if not await self._launches_resolved():
            log.warning(
                "dependency scratch left untouched: a container launch is unresolved"
            )
            return False
        live = await self.runner.live_containers()
        if live is None or live:
            log.warning(
                "dependency scratch left untouched: %s",
                "docker did not answer"
                if live is None
                else f"{len(live)} live container(s)",
            )
            return False
        return True

    async def _quarantine_owner_gone(self, key: str) -> bool:
        """A group keyed by an exact container id needs that id proved stopped (by id
        and label, never by name). Any other key (`leftover`, which stands for "no
        known id") is only swept when docker positively reports nothing of this
        instance alive."""
        if _CONTAINER_ID.fullmatch(key):
            return await self.runner.confirm_stopped(
                None, container_id=key, attempts=1, call_timeout_s=5
            )
        return await self._scratch_is_idle()

    async def _reown_attempt(
        self,
        source: str,
        uid: int,
        gid: int,
        token: str | None = None,
        state: ScrubState | None = None,
    ) -> None:
        """`chmod -fR a+rwX` on one mounted attempt directory, as the uid that owns
        the debris, using the operator-configured agent image (not the project
        image). Fixed operand, no network, no capabilities, read-only root.

        The helper is created first and started only once its creation has settled,
        so a cancelled or timed-out step can never leave a `docker run` CLI that
        creates the container later. Whatever happens, every container carrying this
        call's unique `argus.scrub` label is removed by id and confirmed absent
        before returning; nothing else is looked at.
        """
        docker = self.runner.docker
        token = token or uuid.uuid4().hex
        state = state if state is not None else ScrubState()
        create = asyncio.ensure_future(
            docker.run(
                "create",
                "--name",
                f"argus-scrub-{token[:12]}",
                "--label",
                f"{INSTANCE_LABEL}={self.settings.instance_id}",
                "--label",
                f"{_SCRUB_LABEL}={token}",
                "--pull",
                "never",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                "64",
                "--memory",
                "128m",
                "--user",
                f"{uid}:{gid}",
                "--entrypoint",
                "chmod",
                "-v",
                f"{source}:{_REOWN_MOUNT}",
                self.settings.options.agent_image,
                "-f",
                "-R",
                "a+rwX",
                _REOWN_MOUNT,
            )
        )
        try:
            try:
                made = await asyncio.wait_for(
                    asyncio.shield(create), _REOWN_CREATE_TIMEOUT_S
                )
            except (TimeoutError, asyncio.CancelledError):
                state.settled = await self._settle(
                    create
                )  # never abandon one in flight
                raise
            state.settled = _create_settled(made)
            if made[0] != 0 or not made[1].strip():
                raise DockerError(f"scrub helper not created: {made[2].strip()[:200]}")
            code, _, err = await asyncio.wait_for(
                docker.run("start", "-a", made[1].strip()), _REOWN_TIMEOUT_S
            )
            if code != 0:  # chmod -f still exits 1 on entries it does not own
                log.debug(
                    "attempt re-own as %s:%s exited %s: %s", uid, gid, code, err[:200]
                )
        finally:
            seen = await asyncio.shield(self._remove_scrub(token))
            state.removed = True  # only reached when removal was confirmed
            state.settled = state.settled or seen
            if not state.settled and not isinstance(
                sys.exc_info()[1], asyncio.CancelledError
            ):
                # The abandoned create may still land: absence proves nothing, and
                # the attempt is already fenced by name. Never start anything.
                raise ScrubUnsettled(f"helper creation {token} is unsettled")

    async def _settle(self, create: asyncio.Future[tuple[int, str, str]]) -> bool:
        """Let a pending creation finish (bounded), then drop its client process.
        True only when the daemon positively answered (`_create_settled`); a client
        that failed, was killed or never answered settles nothing."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(create, _REOWN_SETTLE_TIMEOUT_S)
        if create.done() and not create.cancelled() and create.exception() is None:
            return _create_settled(create.result())
        if not create.done():
            create.cancel()
            with contextlib.suppress(BaseException):
                await create
        return False

    async def _remove_scrub(self, token: str) -> bool:
        """Remove every helper labelled with `token` and re-check. Returns whether one
        was ever observed (observing it settles the creation; its absence does not)."""
        docker = self.runner.docker
        flt = f"label={_SCRUB_LABEL}={token}"
        seen = False
        for _ in range(3):
            code, out, _ = await asyncio.wait_for(
                docker.run("ps", "-a", "-q", "--no-trunc", "--filter", flt),
                _REOWN_REMOVE_TIMEOUT_S,
            )
            if code != 0:
                continue
            ids = out.split()
            if not ids:
                return seen
            seen = True
            await asyncio.wait_for(
                docker.run("rm", "-f", *ids), _REOWN_REMOVE_TIMEOUT_S
            )
        raise DockerError("scrub helper could not be confirmed absent")

    async def _run_in_container(
        self,
        claim: Claim,
        task: ClaimedTask,
        leases: dict[Role, AccountLease],
        name: str,
        deps: Prepared | None,
        image: str | None,
        runtime_selection: Selection | None,
        preps: Sequence[PreparedEco] = (),
        scratch: Path | None = None,
    ) -> None:
        s = self.settings
        root = f"{s.options.workspaces_root}/{s.instance_id}"
        is_codex = leases["engine"].provider == "openai" or (
            task.execution is not None
            and task.execution.harness.selector.adapter == "codex"
        )
        # A prepared cache wins over the scratch default of the same variable.
        dep_env = dict(SCRATCH_ENV) if scratch else {}
        dep_env |= deps.env() if deps else {}
        for got in preps:
            dep_env |= got.env
        container_env = self._container_env(task, leases) | dep_env
        dep_mounts = (Mount(str(deps.dir), str(deps.dir)),) if deps else ()
        prep_mounts = tuple(
            Mount(str(got.attempt_dir), str(got.attempt_dir)) for got in preps
        )
        spec = ContainerSpec(
            name=name,
            image=image or s.options.agent_image,
            instance_id=s.instance_id,
            task_id=task.id,
            env=container_env,
            mounts=(
                Mount(root, root),
                *((self.ca.mount,) if self.ca else ()),
                *dep_mounts,
                *prep_mounts,
                *((Mount(str(scratch), SCRATCH),) if scratch else ()),
            ),
            cpus=s.cpus,
            memory=s.memory,
            pids_limit=s.pids_limit,
            tmpfs=session_tmpfs(s.tmpfs_size),
            seccomp_profile=s.seccomp_profile,
            apparmor_profile=s.apparmor_profile,
            codex_bwrap=s.codex_bwrap and is_codex,
            host_gateway=needs_host_gateway(leases["engine"], leases.get("executor")),
        )
        expected = await self._validate_mounts(spec, root)
        if expected is None:
            if self._abandoned(claim):
                await self._release(leases)
            else:
                await self._deliver_fail(
                    task,
                    "container start failed: a mount source is untrusted",
                )
            return
        launch_spec = await self._launch_begin(spec, bool(deps or preps or scratch))
        if launch_spec is None:
            if self._abandoned(claim):
                await self._release(leases)
            else:
                await self._deliver_fail(
                    task, "container start failed: launch could not be recorded"
                )
            return
        try:
            async with log_span(log, "container_start"):
                self._attempt_cids[name] = await self.runner.create(launch_spec)
        except BaseException as err:
            # No id came back. Only a daemon error response (or a spec rejected
            # before docker was called) proves nothing was created; anything else
            # may still produce a container that mounts the attempt.
            await asyncio.shield(self._launch_unknown(name, err))
            if not isinstance(err, DockerError | ValueError):
                raise
            if self._abandoned(claim):
                await self._release(leases)
            else:
                await self._deliver_fail(task, f"container start failed: {err}")
            return
        # The container exists, stopped: none of the image's code has run. The labels and
        # mounts the daemon recorded are checked, by its exact id, before it starts.
        cid = self._attempt_cids[name]
        # Until start has returned, or removal is confirmed, a delayed daemon
        # request may still start this container and use its mounts.
        self._unsettled.add(name)
        failure = ""
        try:
            if self.dep_cache is None or await self.runner.created_as_validated(
                cid, launch_spec.launch_token, expected
            ):
                await asyncio.wait_for(self.runner.begin(cid), _START_TIMEOUT_S)
            else:
                failure = "its mounts are not the validated ones"
        except BaseException as err:
            # a start whose outcome is unknown may still happen: remove by id
            await asyncio.shield(self._discard_created(name, cid))
            if not isinstance(err, DockerError | OSError | TimeoutError):
                raise
            failure = str(err) or type(err).__name__
        else:
            if failure:
                await asyncio.shield(self._discard_created(name, cid))
        if failure:
            if self._abandoned(claim):
                await self._release(leases)
            else:
                await self._deliver_fail(task, f"container start failed: {failure}")
            return
        self._unsettled.discard(name)
        await self._launch_known(name)
        if self._abandoned(claim):  # while the container was starting
            await self.runner.stop(
                self._attempt_cids.get(name), s.stop_grace_s, name=name
            )
            await self._release(leases)
            return
        if self.project_runtime is not None and runtime_selection is not None:
            verified = await self.project_runtime.verify_used(
                task, name, runtime_selection
            )
            if not verified:
                await self.runner.stop(
                    self._attempt_cids.get(name), s.stop_grace_s, name=name
                )
                await self._release(leases)
                return

        connect_url = next(
            (
                x.proxy.connect_url
                for x in leases.values()
                if x.proxy and x.proxy.connect_url
            ),
            None,
        ) or container_env.get("HTTPS_PROXY")
        connect_secrets = _connect_secrets(connect_url)
        forbidden = tuple(
            v
            for v in (
                *self.runner.forbidden_values,
                self.client.token,
                *connect_secrets,
            )
            if v
        )
        workdir = root  # a task without a repository works in the instance directory
        if session_workdir := getattr(self.hooks, "session_workdir", None):
            workdir = session_workdir() or root
        repo_writable = "repository:write" in (task.required_capabilities or ())
        git_bridge_dir = (
            get_bridge()
            if repo_writable
            and (get_bridge := getattr(self.hooks, "git_bridge_dir", None)) is not None
            else None
        )
        session = self.factory.create(task)
        if bind_session := getattr(self.hooks, "bind_session", None):
            bind_session(session)
        session.attach(
            SessionContext(
                exec=DockerExec(
                    self.runner.docker,
                    name,
                    forbidden_values=forbidden,
                    proxy_urls=(connect_url,) if connect_url else (),
                ),
                leases=dict(leases),
                workdir=workdir,
                proxy=ProxySettings(
                    connect_url,
                    CA_CONTAINER_PATH if self.ca else None,
                    s.dsh_enabled,
                    dep_env,
                ),
                reporter=self.client,
                engines_dir=s.engines_dir,
                repo_writable=repo_writable,
                git_bridge_dir=git_bridge_dir,
            )
        )
        cur = Attempt(
            task=task,
            session=session,
            container=name,
            container_id=self._attempt_cids.get(name),
            lost=claim.lost,
            engine_lease=leases["engine"],
        )
        cur.exited = asyncio.ensure_future(self.runner.wait(name))
        self.current, self.preparing = cur, None
        pump = asyncio.create_task(self._pump(cur))
        watch = asyncio.create_task(self._watch_scratch(cur, scratch))
        for secret in connect_secrets:
            register_redacted_secret(secret)
        pending: asyncio.Future[Directive | None] | None = None
        starting: asyncio.Future[None] | None = None
        try:
            env = self._container_env(task, leases) | dep_env
            if before := getattr(self.hooks, "before_session_start", None):
                await before(task, leases)
            starting = asyncio.ensure_future(cur.session.start(task, env))
            kind, _ = await self._race(cur, starting)
            if kind in ("lost", "stop"):
                return
            await starting
            if on_started := getattr(self.hooks, "on_started", None):
                await on_started(task, name, leases)
            while True:
                if pending is None:
                    pending = asyncio.ensure_future(cur.session.next_directive())
                async with log_span(
                    log, "session_turn", provider=leases["engine"].provider
                ) as turn:
                    kind, value = await self._race(cur, pending, storage=True)
                    if kind in ("lost", "stop"):
                        turn.set_outcome("lost" if kind == "lost" else "cancelled")
                if kind in ("lost", "stop"):
                    return
                if kind == "storage":
                    msg = await self._before_terminal(
                        task, cur.container, "fail", value
                    )
                    await self._deliver_block(task, f"worker_env: {msg or value}")
                    return
                if kind == "exited":
                    info = value
                    msg = await self._before_terminal(
                        task,
                        cur.container,
                        "exited",
                        f"container exited with code {info.code}",
                    )
                    await self._deliver_fail(
                        task,
                        msg or f"container exited with code {info.code}",
                        oom_kill=info.oom_killed,
                    )
                    return
                pending = None
                directive: Directive | None = value
                if directive is None:
                    msg = await self._before_terminal(
                        task,
                        cur.container,
                        "session_lost",
                        "the engine session ended without a result",
                    )
                    msg = msg or "the engine session ended without a result"
                    full, msg = await self._storage_verdict(cur, msg)
                    if full:
                        await self._deliver_block(task, msg)
                    else:
                        await self._deliver_fail(task, msg, "session_lost")
                    return
                try:
                    if await self._handle(cur, directive):
                        return
                except ArgusError as err:
                    if err.claim_lost:
                        return
                    raise
                except Nudged:
                    continue
                except GaveUp:
                    return
        finally:
            if starting is not None and not starting.done():
                starting.cancel()
                await asyncio.wait({starting})
            if pending is not None:
                pending.cancel()
            for side in (pump, watch):
                side.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await side
            await self._teardown(cur)
            self.current = None
            await self._release(leases)
            for secret in connect_secrets:
                unregister_redacted_secret(secret)

    async def _teardown(self, cur: Attempt) -> None:
        with log_span(log, "teardown"):
            with contextlib.suppress(Exception):
                await cur.session.flush()
            with contextlib.suppress(Exception):
                await cur.session.stop()
            with contextlib.suppress(Exception):
                await self.runner.stop(
                    cur.container_id, self.settings.stop_grace_s, name=cur.container
                )
        if cur.exited is not None:
            cur.exited.cancel()
        self.current = None if self.current is cur else self.current

    async def _preflight_failed(self, task: ClaimedTask, err: ArgusError) -> None:
        log.error("lease preflight failed: %s", err)
        await self._deliver_fail(task, f"{err.code}: {err.message}")

    async def _watch_scratch(self, cur: Attempt, scratch: Path | None) -> None:
        """Bound the scratch: a bind mount has no size of its own, so its use is
        measured and an attempt over the limit ends (dependency-cache spec 3.9)."""
        cache, limit = self.dep_cache, self.settings.scratch_max_bytes
        if cache is None or scratch is None:
            return
        while True:
            try:
                used = await asyncio.to_thread(cache.scratch_bytes, scratch)
            except Exception as err:  # awaited in the teardown path: never raise there
                log.warning("session scratch not measured: %s", err)
                used = 0
            if used > limit:
                cur.scratch_full.set_result(
                    f"session storage is full: {SCRATCH} (TMPDIR and package caches) "
                    f"holds {used // _MIB} MiB, over the {limit // _MIB} MiB of "
                    "ARGUS_WORKER_SCRATCH_SIZE"
                )
                return
            await asyncio.sleep(self.scratch_check_s)

    async def _storage(self, cur: Attempt) -> Storage:
        """Measured in the live container, never read from what the session said."""
        try:
            _, out, _ = await asyncio.wait_for(
                self.runner.docker.run(
                    "exec", cur.container_id or cur.container, "df", "-Pk", TMP, SCRATCH
                ),
                _STORAGE_TIMEOUT_S,
            )
        except (TimeoutError, DockerError, OSError):
            return Storage()
        return read_storage(out, self.settings.tmpfs_size)

    async def _storage_verdict(self, cur: Attempt, text: str) -> tuple[bool, str]:
        """Whether a full volume is why the attempt ends, and its text. Words alone
        ("No space left on device") only add the measured use to the same failure."""
        storage = await self._storage(cur)
        if storage.full:
            return True, f"worker_env: {storage.full}. {text}"
        if storage.use and _ENOSPC.search(text):
            return False, f"{text[:1700]} (session storage now: {storage.use})"
        return False, text

    async def _race(
        self, cur: Attempt, fut: asyncio.Future[Any], *, storage: bool = False
    ) -> tuple[str, Any]:
        """Wait for `fut`, the claim being lost, a stop, or the container exiting; with
        `storage`, also for the scratch outgrowing its limit.
        `fut` is never cancelled here, so a later race can pick it up again."""
        assert cur.exited is not None
        waiters = {
            asyncio.ensure_future(cur.lost.wait()): "lost",
            asyncio.ensure_future(self.stop.wait()): "stop",
        }
        try:
            watched = {fut, cur.exited, *waiters}
            if storage:
                watched.add(cur.scratch_full)
            await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()
        if cur.lost.is_set():
            return "lost", None
        if self.stop.is_set():
            return "stop", None
        if fut.done():
            return "value", fut.result()
        if storage and cur.scratch_full.done():
            return "storage", cur.scratch_full.result()
        return "exited", cur.exited.result()

    async def _pump(self, cur: Attempt) -> None:
        """Inject each steer into the session and ack it on the next heartbeat. A
        steer after a pause is the resume signal."""
        while True:
            steer = await cur.steers.get()
            await cur.session.inject(steer.message)
            self._acks.append(steer.id)
            cur.resumed.set()

    async def _wait_resumed(self, cur: Attempt) -> bool:
        """Hold the attempt, lease renewed by heartbeat, until the resume steer.
        False when the claim was lost or the worker is stopping."""
        fut = asyncio.ensure_future(cur.resumed.wait())
        try:
            kind, _ = await self._race(cur, fut)
        finally:
            fut.cancel()
        if kind != "value":
            return False
        cur.resumed.clear()
        return True

    async def _before_terminal(
        self, task: ClaimedTask, container: str, kind: str, text: str | None
    ) -> str | None:
        if fn := getattr(self.hooks, "before_terminal", None):
            return await fn(task, container, kind, text)
        return text

    # -- directives ----------------------------------------------------------------

    async def _deliver_failure_directive(
        self,
        cur: Attempt,
        d: Directive,
        attempt: int,
        err_msg: str,
        fail_reason: str,
        *,
        failed_role: str = "harness",
        exec_reason: str | None = None,
    ) -> None:
        task = cur.task
        if task.execution is not None and fail_reason in (
            "account_unavailable",
            "provider_failure",
            "runtime_switch_failed",
        ):
            await self._teardown(cur)
            reason = _map_execution_reason(fail_reason, exec_reason)
            report = ExecutionReport(
                attempt=attempt,
                generation=task.execution.generation,
                action="advance",
                stopped=True,
                failed_role="executor" if failed_role == "executor" else "harness",
                reason=reason,
                detail=err_msg[:300] or None,
            )
            await self._send(
                cur, d, lambda: self.client.report_execution(task.id, report)
            )
            return
        await self._send(
            cur, d, lambda: self.client.fail(task.id, attempt, err_msg, fail_reason)
        )

    async def _handle(self, cur: Attempt, d: Directive) -> bool:
        """Deliver one directive. True ends the attempt."""
        task = cur.task
        attempt = d.attempt if d.attempt is not None else cur.number
        if d.kind == "complete":
            result = d.result or TaskResult(summary=d.text or "done")
            # The whole reply: a PR may be named outside the object the summary is in.
            await self._before_terminal(
                task, cur.container, "complete", d.text or result.summary
            )
            if (fn := getattr(self.hooks, "consume_executor_failure", None)) and (
                failure := fn()
            ) is not None:
                err_msg, fail_reason, exec_reason = failure
                await self._deliver_failure_directive(
                    cur,
                    d,
                    attempt,
                    err_msg,
                    fail_reason,
                    failed_role="executor",
                    exec_reason=exec_reason,
                )
                return True
            if (fn := getattr(self.hooks, "consume_executor_recovery", None)) and fn():
                await cur.session.inject(
                    "[Argus] The delegated Google executor credential was refreshed after a 401; "
                    "repeat your delegation step and continue."
                )
                raise Nudged
            await self._send(
                cur, d, lambda: self.client.complete(task.id, attempt, result)
            )
            self._completed.add(task.id)
            return True
        if d.kind == "fail":
            err_msg = (
                await self._before_terminal(task, cur.container, "fail", d.text)
                or d.text
            )
            if (fn := getattr(self.hooks, "consume_executor_failure", None)) and (
                failure := fn()
            ) is not None:
                err_msg, fail_reason, exec_reason = failure
                await self._deliver_failure_directive(
                    cur,
                    d,
                    attempt,
                    err_msg,
                    fail_reason,
                    failed_role="executor",
                    exec_reason=exec_reason,
                )
                return True
            if (fn := getattr(self.hooks, "consume_executor_recovery", None)) and fn():
                await cur.session.inject(
                    "[Argus] The delegated Google executor credential was refreshed after a 401; "
                    "repeat your delegation step and continue."
                )
                raise Nudged
            reason = d.reason or "worker_fail"
            if reason in _STORAGE_REASONS:
                full, err_msg = await self._storage_verdict(cur, err_msg)
                if full:
                    await self._deliver_block(task, err_msg)
                    return True
            await self._deliver_failure_directive(
                cur,
                d,
                attempt,
                err_msg,
                reason,
                failed_role=d.failed_role,
                exec_reason=d.execution_reason,
            )
            return True
        if d.kind == "block":
            await self._send(
                cur,
                d,
                lambda: self.client.block(
                    task.id, attempt, d.reason or "env_workspace_invalid", d.text
                ),
            )
            return True
        if d.kind == "ask":
            if drain := getattr(self.hooks, "drain_live_log", None):
                await drain()
            cur.resumed.clear()
            try:
                res = await self._send(
                    cur,
                    d,
                    lambda: self.client.ask(
                        task.id,
                        attempt,
                        d.text,
                        options=list(d.options) or None,
                        category=d.category,
                        resource=d.resource,
                    ),
                )
                paused = res is not None and res.paused
            except ArgusError as err:
                # The claim is already paused on an earlier ask: stay in the attempt.
                if err.status == 409 and err.code == "already_paused":
                    paused = True
                else:
                    raise
            return paused and not await self._wait_resumed(cur)
        return await self._quota(cur, d, attempt)

    @staticmethod
    def _provenance(d: Directive) -> dict[str, Any]:
        """The classification an adapter made (`argus_core.quota`), reported as is."""
        if d.quota is None:
            return {}
        return {
            "source": "notice",
            "reason_code": d.quota.code,
            "reset_status": d.quota.reset_status,
            "reset_text": d.quota.reset_text,
        }

    async def _quota(self, cur: Attempt, d: Directive, attempt: int) -> bool:
        task = cur.task
        if task.execution is not None:
            reason = (
                "auth_expired"
                if d.quota is not None and d.quota.code == "auth_expired"
                else "quota"
            )
            report_exec = ExecutionReport(
                attempt=attempt,
                generation=task.execution.generation,
                action="advance",
                stopped=False,
                failed_role=d.failed_role,
                reason=reason,
                until=d.until,
                detail=d.text[:300] or None,
            )
            if reason == "quota" and await self._pauses_in_place(cur, d, report_exec):
                if not await self._wait_resumed(cur):
                    return True
                # The pause kept the claim's leases: the session continues on its own.
                assert cur.engine_lease is not None
                await cur.session.apply_lease(cur.engine_lease)
                return False
            await self._teardown(cur)
            stopped = report_exec.model_copy(update={"stopped": True})
            res = await self._send(
                cur, d, lambda: self.client.report_execution(task.id, stopped)
            )
            if res.paused:  # the last other account went away since the probe
                await self._deliver_fail(
                    task, "quota pause after the session was stopped", "session_lost"
                )
            return True
        account_id = cur.engine_lease.account_id if cur.engine_lease else ""
        providers = self.factory.runtime_providers
        report = ExhaustedReport(
            until=d.until,
            reason=d.text,
            runtime_providers=providers,
            role="engine",
            task_id=task.id,
            attempt=attempt,
            **self._provenance(d),
        )
        result = await self._send(
            cur, d, lambda: self.client.exhausted(account_id, report)
        )
        if result.task_blocked:
            return True
        if result.paused and not await self._wait_resumed(cur):
            return True
        if not result.paused and result.next_account_id is None:
            await self._deliver_fail(task, "no account left", "quota")
            return True
        lease = await self._lease(task, "engine", providers)
        cur.engine_lease = lease
        if on_lease := getattr(self.hooks, "on_lease_changed", None):
            await on_lease(task, {"engine": lease})
        await cur.session.apply_lease(lease)
        return False

    async def _pauses_in_place(
        self, cur: Attempt, d: Directive, report: ExecutionReport
    ) -> bool:
        """Ask, with the session still up, whether the route has nowhere to go and the
        claim pauses (session continuity 3.2). `stop_required` means it advances: the
        server wrote nothing and wants the report again once the session is stopped."""

        async def probe() -> bool:
            try:
                res = await self.client.report_execution(cur.task.id, report)
            except ArgusError as err:
                if err.code == "stop_required":
                    return False
                raise
            return res.paused

        return await self._send(cur, d, probe)

    async def _send(self, cur: Attempt, d: Directive, make: Any) -> Any:
        """One report with the NanoClaw delivery rules. A transient failure is
        retried; a rejected report nudges the session once and asks it again; a
        permanent rejection fails the task with `channel_error`."""
        async with log_span(log, "report", kind=d.kind) as span:
            try:
                return await self._send_retrying(cur, d, make)
            except ArgusError as err:
                paused = err.status == 409 and err.code == "already_paused"
                span.set_outcome(
                    "ok" if paused else "lost" if err.claim_lost else "error"
                )
                raise
            except (Nudged, GaveUp):
                span.set_outcome("refused")
                raise

    async def _send_retrying(self, cur: Attempt, d: Directive, make: Any) -> Any:
        for _ in range(MAX_TRANSIENT_RETRIES):
            try:
                return await make()
            except ArgusError as err:
                if err.claim_lost or (
                    err.status == 409 and err.code == "already_paused"
                ):
                    raise
                if err.code == "already_answered":
                    # Nothing was opened and the claim stands: the agent gets the
                    # earlier answer, which the message carries, and goes on.
                    await cur.session.inject(
                        f"[Argus] Your question was not sent: {err.message}\n"
                        "Continue from where you stopped."
                    )
                    raise Nudged from err
                if err.status == 409:  # any other conflict: the claim is gone
                    raise ArgusError(409, "not_claimed", err.message) from err
                if (
                    err.code in ("deliverable_missing", "noop_refused")
                    and cur.deliverable_nudges < MAX_DELIVERABLE_NUDGES
                ):
                    # The work is not delivered yet (no PR, no merge, or a no-op
                    # refused over a branch, a PR or an unreadable forge): tell the
                    # session what is missing so it delivers and completes again in
                    # this attempt, as the NanoClaw channel does. PR URLs relayed so
                    # far are forgotten so the next mention is verified again.
                    cur.deliverable_nudges += 1
                    if fn := getattr(self.hooks, "on_deliverable_missing", None):
                        fn()
                    nudge = deliverable_missing_nudge(err.message)
                    if full := (await self._storage(cur)).full:
                        nudge += (
                            f" The {full}: delete what you no longer need there first."
                        )
                    await cur.session.inject(nudge)
                    raise Nudged from err
                nudgeable = err.code in (
                    "validation_failed",
                    "checklist_mismatch",
                    "acceptance_unmet",
                )
                if nudgeable and d.kind not in cur.nudged:
                    cur.nudged.add(d.kind)
                    await cur.session.inject(
                        "Your report was rejected: "
                        + "; ".join([err.message, *err.details])
                    )
                    raise Nudged from err
                if err.permanent:
                    text = undelivered_reply_error(err)
                    if err.code == "deliverable_missing":
                        full, text = await self._storage_verdict(cur, text)
                        if full:
                            await self._deliver_block(cur.task, text)
                            raise GaveUp from err
                    await self._deliver_fail(
                        cur.task,
                        text,
                        "channel_error",
                        details=err.details or None,
                    )
                    raise GaveUp from err
        raise GaveUp

    async def _deliver_fail(
        self,
        task: ClaimedTask,
        error: str,
        reason: str = "worker_fail",
        *,
        details: list[str] | None = None,
        oom_kill: bool = False,
    ) -> None:
        async with log_span(log, "report", kind="fail"):
            await self._deliver_fail_retrying(
                task, error, reason, oom_kill, details=details
            )

    async def _deliver_fail_retrying(
        self,
        task: ClaimedTask,
        error: str,
        reason: str,
        oom_kill: bool,
        *,
        details: list[str] | None = None,
    ) -> None:
        await self._deliver_terminal(
            lambda: self.client.fail(
                task.id,
                task.attempt,
                error,
                reason,
                details=details,
                oom_kill=oom_kill,
            )
        )

    async def _deliver_block(self, task: ClaimedTask, error: str) -> None:
        """End the attempt as the worker's environment: it spends no attempt, the
        workspace is checkpointed as after any block, and an operator unblocks."""
        log.error("attempt blocked: %s", error[:300])
        async with log_span(log, "report", kind="block"):
            await self._deliver_terminal(
                lambda: self.client.block(task.id, task.attempt, "worker_env", error)
            )

    async def _deliver_terminal(self, make: Callable[[], Awaitable[Any]]) -> None:
        for _ in range(MAX_TRANSIENT_RETRIES):
            try:
                await make()
                return
            except ArgusError as err:
                if err.status == 409 or err.permanent:
                    return
