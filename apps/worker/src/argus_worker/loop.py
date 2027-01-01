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
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx2 as httpx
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
from argus_core.tasks import (
    ANSWER_PENDING,
    ClaimedTask,
    LeaseObservation,
    TaskResult,
)

from argus_worker.api_client import (
    CLAIM_LOST,
    ArgusClient,
    ArgusError,
    LeaseRef,
    Role,
    Steer,
)
from argus_worker.attempt_dirs import AttemptDirs
from argus_worker.config import WorkerSettings
from argus_worker.proxy_ca import PROXY_HINT, ProxyCa, ProxyUnavailable
from argus_worker.runner import (
    ContainerRunner,
    ContainerSpec,
    DockerError,
    ExitInfo,
    Mount,
    session_tmpfs,
)
from argus_worker.runtime import ProjectRuntimeResolver
from argus_worker.sessions.base import (
    Directive,
    PromptContext,
    Receipt,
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
    Prepared,
)
from argus_worker.workspace.depprep import (
    DepPrep,
    PreparedEco,
    PrepFailure,
    dependency_lines,
    failure_note,
)

log = logging.getLogger("argus_worker")

_START_TIMEOUT_S = 120

MAX_TRANSIENT_RETRIES = 3
REPORT_RETRY_S = 5.0  # between tries of a report while Argus cannot be reached
# A COMPLETE refused for a missing deliverable is sent back this often before the
# task fails (the NanoClaw channel resends up to MAX_RESENDS = 3).
MAX_DELIVERABLE_NUDGES = 3

TMP = "/tmp"  # noqa: S108 - a container path
_MIB = 1024 * 1024
_STORAGE_TIMEOUT_S = 10
# How long a claim waits for the answer to its question before it is given back
# (worker questions spec 3.6).
ASK_HOLD_S = 30 * 60.0
# How long the session's container must stay gone before the attempt is reported
# `session_lost`, which Argus takes as a confirmed exit (failure classes 3.2).
SESSION_GONE_S = 90.0
SESSION_CHECK_S = 10.0
# Docker never confirmed it for this long: the attempt ends as a `channel_error`.
SESSION_GONE_LIMIT_S = 10 * 60.0
_EXIT_INFO_TIMEOUT_S = 10
_ENOSPC = re.compile(
    r"no space left on device|\bENOSPC\b|\berrno 28\b|\bos error 28\b", re.IGNORECASE
)

LEASE_NOT_PROXIED = "lease_not_proxied"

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


async def _cancel_and_join(*futs: asyncio.Future[Any]) -> None:
    """Cancel waiter futures and reap them, so a cancelled wait never surfaces as a
    pending-task warning. `asyncio.wait` leaves losers pending; cancelling alone
    does not reap them."""
    for fut in futs:
        fut.cancel()
    if futs:
        await asyncio.gather(*futs, return_exceptions=True)


class GaveUp(Exception):
    """A report kept failing transiently; the lease expiry will release the claim."""


class SessionExited(Exception):
    """The session's container ended while its claim was paused."""

    def __init__(self, info: ExitInfo) -> None:
        super().__init__(f"container exited with code {info.code}")
        self.info = info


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
    steers: asyncio.Queue[tuple[Steer, Receipt]] = field(default_factory=asyncio.Queue)
    receipts: dict[str, Receipt] = field(default_factory=dict)  # by steer id
    lost: asyncio.Event = field(default_factory=asyncio.Event)
    resumed: asyncio.Event = field(default_factory=asyncio.Event)
    quota_back: asyncio.Event = field(default_factory=asyncio.Event)
    exited: asyncio.Future[Any] | None = None
    engine_lease: AccountLease | None = None
    nudged: set[str] = field(default_factory=set)
    deliverable_nudges: int = 0
    completed: bool = False
    ending: bool = False  # the session is over: no steer may start another turn
    gone_since: float | None = None  # its container was seen gone ever since
    scratch_full: asyncio.Future[str] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )  # set once, when the scratch outgrew its limit

    @property
    def number(self) -> int:
        return self.task.attempt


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
        self.dirs = AttemptDirs(settings, runner, dep_cache, dep_prep)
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
        self._beat_lock = asyncio.Lock()  # an older reply never undoes a newer one
        self._first_beat = asyncio.Event()
        self._heartbeat_task: asyncio.Task[None] | None = None
        self.heartbeat_interval_s = 30
        self.scratch_check_s = 30.0
        self.ask_hold_s = ASK_HOLD_S
        self.session_gone_s = SESSION_GONE_S
        self.clock: Callable[[], float] = time.monotonic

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
        self._first_beat.clear()
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        try:
            if self.ca is not None:
                await self._startup_ca(self.ca)
            # Let the first heartbeat publish `runtime.node_id` before startup idle
            # sweeps query retention verdicts.
            await self._first_beat.wait()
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
        async with self._beat_lock:
            await self._beat()

    async def _beat(self) -> None:
        if self.left:
            return
        cur = self.current
        claim = cur or self.preparing
        held = claim.task if claim else None
        seen = await self._observe(cur) if cur else None
        leases = (
            [LeaseRef(task_id=held.id, attempt=held.attempt, observation=seen)]
            if held
            else []
        )
        acks, self._acks = self._acks, []
        try:
            res = await self.client.heartbeat(leases, self.runtime(), acks)
        except BaseException:  # a cancel too: nothing else sends them again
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
        if not cur.lost.is_set() and not cur.ending:
            self._sync_steers(cur, res.steers)
        if (
            not cur.lost.is_set()
            and not self.stop.is_set()
            and (on_hb := getattr(self.hooks, "on_heartbeat", None)) is not None
        ):
            await on_hb(cur.task)

    async def _observe(self, cur: Attempt) -> LeaseObservation:
        """What Docker says of the session's container now (stall visibility 3.7)."""
        state = await self.runner.session_state(cur.container_id or cur.container)
        if state != "gone":
            cur.gone_since = None
        elif cur.gone_since is None:
            cur.gone_since = self.clock()
        return LeaseObservation(session=state)

    def _ack(self, steer_id: str) -> None:
        self._acks.append(steer_id)

    def _sync_steers(self, cur: Attempt, steers: list[Steer]) -> None:
        """Queue the steers not seen yet. Argus lists a steer until it is acked, so one
        that is gone unread was cancelled."""
        mine = {
            s.id: s
            for s in steers
            if s.task_id == cur.task.id and s.attempt == cur.number
        }
        for gone in cur.receipts.keys() - mine.keys():
            cur.receipts.pop(gone).cancelled = True
        for steer_id, steer in mine.items():
            if steer_id not in cur.receipts:
                receipt = Receipt(partial(self._ack, steer_id))
                cur.receipts[steer_id] = receipt
                cur.steers.put_nowait((steer, receipt))

    async def _heartbeat_loop(self) -> None:
        try:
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
                self._first_beat.set()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stop.wait(), self.heartbeat_interval_s)
        finally:
            self._first_beat.set()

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
            if claim not in done:
                # leave releases a claim the server made meanwhile
                await _cancel_and_join(claim, stopper)
                return
            await _cancel_and_join(stopper)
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
                    LEASE_NOT_PROXIED,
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
                await self._lease_failed(task, err)
            await self._release(("engine", "executor"))
            return
        task = task.model_copy(update={"engine_lease": None, "executor_lease": None})
        hooks = self.hooks
        if bind_leases := getattr(hooks, "bind_leases", None):
            bind_leases(leases)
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

    def _abandoned(self, claim: "Claim | Attempt") -> bool:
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
            # Together: a cancellation during the join must not leave `work` running.
            await _cancel_and_join(work, *waiters)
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

    async def _apply_execution(self, claim: Claim, task: ClaimedTask) -> bool:
        """Acknowledge the claimed route before anything runs on it (execution chains
        spec). False when Argus does not accept it: the attempt has ended."""
        selection = task.execution
        if selection is None:
            return True
        applied = ExecutionReport(
            attempt=task.attempt, generation=selection.generation, action="applied"
        )
        error = ""
        for _ in range(MAX_TRANSIENT_RETRIES):
            if self._abandoned(claim):
                return False
            try:
                await self.client.report_execution(task.id, applied)
                return True
            except (ArgusError, httpx.HTTPError) as err:
                log.warning("the execution route was not acknowledged: %s", err)
                error = str(err)
                if not isinstance(err, ArgusError):
                    continue
                if err.code == "execution_lease_missing":
                    # Argus ends the attempt and frees what is left of the tuple.
                    lost = applied.model_copy(
                        update={
                            "action": "advance",
                            "stopped": True,  # nothing was started
                            "reason": "provider_unavailable",
                            "detail": err.message[:300],
                        }
                    )
                    with contextlib.suppress(ArgusError, httpx.HTTPError):
                        await self.client.report_execution(task.id, lost)
                    return False
                if err.status == 409:  # the claim or its selection moved on
                    return False
                if err.permanent:
                    break
        await self._deliver_fail(
            task, f"the execution route was not acknowledged: {error}", "channel_error"
        )
        return False

    async def _release(self, roles: Iterable[Role]) -> None:
        for role in roles:
            with contextlib.suppress(ArgusError, httpx.HTTPError):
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
        if not await self._apply_execution(claim, task):
            await self._release(leases)
            return
        s = self.settings
        name = f"argus-{s.instance_id}-{task.id[:12]}-{task.attempt}"
        workspace = None
        if session_workdir := getattr(self.hooks, "session_workdir", None):
            workspace = session_workdir()
        deps = await self.dirs.prepare_deps(task, name, workspace)
        scratch = await self.dirs.prepare_scratch(name, cleared=deps is not None)
        preps: list[PreparedEco] = []
        try:
            prepared = await self._prepare_unless_stopped(
                task, name, workspace, runtime_selection
            )
            if prepared is None:
                await self._release(leases)
                return
            preps, failures = prepared
            failure = next((f for f in failures if f.required), None)
            if failure is not None:
                # A required ecosystem could not be prepared: hold the task
                # before the container (and any model work) starts, so the
                # deliver gate is not left to fail after a full attempt.
                if not self._abandoned(claim):
                    await self._hold_for_prep(task, failure)
                await self._release(leases)
                return
            if failures and not self._abandoned(claim):
                await self._report_cold(task, failures)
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
                dependency_lines(preps, failures),
            )
        finally:
            await self.dirs.finish(name, deps, preps, workspace, scratch)

    async def _hold_for_prep(self, task: ClaimedTask, failure: PrepFailure) -> None:
        error = (
            f"dependency preparation failed for {failure.ref.id} "
            f"({failure.ref.lockfile}): {failure.error}"
        )
        if self.project_runtime is None:
            log.error("%s; no project runtime resolver to hold the task", error)
            return
        await self.project_runtime.hold(task, error)

    async def _prepare_unless_stopped(
        self,
        task: ClaimedTask,
        name: str,
        workspace: str | None,
        selection: Selection | None,
    ) -> tuple[list[PreparedEco], list[PrepFailure]] | None:
        """A preparation runs for minutes with a launch record on disk. A stopping
        worker cancels it, which removes its container and then the record; killed
        with both left, the record would block this instance's scratch. None: stopped.
        """
        work = asyncio.ensure_future(
            self.dirs.prepare_ecosystems(task, name, workspace, selection)
        )
        stopping = asyncio.ensure_future(self.stop.wait())
        try:
            await asyncio.wait({work, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            await _cancel_and_join(work, stopping)
        return None if work.cancelled() else work.result()

    async def _report_cold(
        self, task: ClaimedTask, failures: Sequence[PrepFailure]
    ) -> None:
        """Say on the task, before any model work, which declared dependencies are
        missing and why. Best effort: the attempt runs either way."""
        try:
            await self.client.progress(task.id, task.attempt, failure_note(failures))
        except (ArgusError, httpx.HTTPError) as err:
            log.warning("could not report the missing dependencies: %s", err)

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
        dep_lines: tuple[str, ...] = (),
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
            # The Kubernetes route and the MCP broker listen on the Docker host.
            host_gateway=bool(task.integrations)
            or needs_host_gateway(leases["engine"], leases.get("executor")),
        )
        expected = await self.dirs.validate_mounts(spec, root)
        if expected is None:
            if self._abandoned(claim):
                await self._release(leases)
            else:
                await self._deliver_fail(
                    task,
                    "container start failed: a mount source is untrusted",
                )
            return
        launch_spec = await self.dirs.launch_begin(spec, bool(deps or preps or scratch))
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
                cid = await self.runner.create(launch_spec)
        except BaseException as err:
            # No id came back. Only a daemon error response (or a spec rejected
            # before docker was called) proves nothing was created; anything else
            # may still produce a container that mounts the attempt.
            await asyncio.shield(self.dirs.launch_unknown(name, err))
            if not isinstance(err, DockerError | ValueError):
                raise
            if self._abandoned(claim):
                await self._release(leases)
            else:
                await self._deliver_fail(task, f"container start failed: {err}")
            return
        # The container exists, stopped: none of the image's code has run. The labels and
        # mounts the daemon recorded are checked, by its exact id, before it starts.
        self.dirs.created(name, cid)
        failure = ""
        try:
            if self.dirs.dep_cache is None or await self.runner.created_as_validated(
                cid, launch_spec.launch_token, expected
            ):
                await asyncio.wait_for(self.runner.begin(cid), _START_TIMEOUT_S)
            else:
                failure = "its mounts are not the validated ones"
        except BaseException as err:
            # a start whose outcome is unknown may still happen: remove by id
            await asyncio.shield(self.dirs.discard_created(name, cid))
            if not isinstance(err, DockerError | OSError | TimeoutError):
                raise
            failure = str(err) or type(err).__name__
        else:
            if failure:
                await asyncio.shield(self.dirs.discard_created(name, cid))
        if failure:
            if self._abandoned(claim):
                await self._release(leases)
            else:
                await self._deliver_fail(task, f"container start failed: {failure}")
            return
        await self.dirs.started(name)
        if self._abandoned(claim):  # while the container was starting
            await self.runner.stop(cid, s.stop_grace_s, name=name)
            await self._release(leases)
            return
        if self.project_runtime is not None and runtime_selection is not None:
            verified = False
            try:
                verified = await self.project_runtime.verify_used(
                    task, name, runtime_selection
                )
            finally:
                if not verified:  # an error or a cancel too: nothing else stops it
                    await asyncio.shield(
                        self.runner.stop(cid, s.stop_grace_s, name=name)
                    )
                    await self._release(leases)
            if not verified:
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
        prompt = getattr(self.hooks, "prompt_context", PromptContext())
        if dep_lines:
            prompt = replace(prompt, lines=(*prompt.lines, *dep_lines))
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
                prompt=prompt,
                mcp_servers=getattr(self.hooks, "mcp_servers", dict),
            )
        )
        cur = Attempt(
            task=task,
            session=session,
            container=name,
            container_id=cid,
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
                    await self._lose_session(cur, "", value)
                    return
                pending = None
                directive: Directive | None = value
                if directive is None:
                    await self._lose_session(
                        cur,
                        "the engine session ended without a result",
                        await self._own_exit(cur),
                    )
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
                except SessionExited as gone:
                    await self._lose_session(cur, "", gone.info)
                    return
        finally:
            if starting is not None and not starting.done():
                starting.cancel()
                await asyncio.wait({starting})
            if pending is not None:
                pending.cancel()  # joined last: the join must not hold up the teardown
            for side in (pump, watch):
                side.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await side
            await self._teardown(cur)
            self.current = None
            await self._release(leases)
            for secret in connect_secrets:
                unregister_redacted_secret(secret)
            if pending is not None:
                await _cancel_and_join(pending)

    async def _teardown(self, cur: Attempt) -> None:
        await self._stop_session(cur)
        if cur.exited is not None:
            await _cancel_and_join(cur.exited)
        self.current = None if self.current is cur else self.current

    async def _stop_session(self, cur: Attempt, *, remove: bool = True) -> None:
        with log_span(log, "teardown"):
            with contextlib.suppress(Exception):
                await cur.session.flush()
            with contextlib.suppress(Exception):
                await cur.session.stop()
            with contextlib.suppress(Exception):
                await self.runner.stop(
                    cur.container_id,
                    self.settings.stop_grace_s,
                    name=cur.container,
                    remove=remove,
                )

    async def _exit_info(self, cur: Attempt) -> ExitInfo:
        """The exit of a container that ended; its code is None when Docker does not
        answer."""
        assert cur.exited is not None
        with contextlib.suppress(TimeoutError, DockerError, OSError):
            return await asyncio.wait_for(
                asyncio.shield(cur.exited), _EXIT_INFO_TIMEOUT_S
            )
        return ExitInfo(None, False)

    async def _own_exit(self, cur: Attempt) -> ExitInfo | None:
        """The exit of a container that ended before the worker stopped it, else None.
        A turn whose container died fails before `docker wait` answers."""
        assert cur.exited is not None
        if not cur.exited.done() and (await self._observe(cur)).session != "gone":
            return None
        return await self._exit_info(cur)

    async def _lose_session(
        self, cur: Attempt, why: str, exited: ExitInfo | None
    ) -> None:
        """End an attempt whose session is gone; `exited` is the container's own exit,
        None when it still runs and the worker stops it (never an OOM kill then)."""
        task = cur.task
        cur.ending = True
        storage = Storage() if exited else await self._storage(cur)
        if storage.full:
            text = await self._before_terminal(task, cur.container, "session_lost", why)
            await self._deliver_block(task, self._explain(storage, text or why)[1])
            return
        # Stopped but not removed yet: its exit code and logs are the evidence.
        await self._stop_session(cur, remove=False)
        info = exited or await self._exit_info(cur)
        code = "unknown" if info.code is None else info.code
        how = "exited" if exited else "was stopped by the worker"
        text = f"session container {how} (code {code})" + (f": {why}" if why else "")
        text = (
            await self._before_terminal(task, cur.container, "session_lost", text)
            or text
        )
        _, text = self._explain(storage, text)
        await self._report_lost(
            cur, text, oom_kill=exited is not None and exited.oom_killed
        )

    async def _report_lost(
        self, cur: Attempt, text: str, *, oom_kill: bool = False
    ) -> None:
        """Report `session_lost` only once the exit is confirmed: Argus may hand the task
        to another worker at once, so this container must be out of the way."""
        gone = await self._confirm_gone(cur)
        if gone:
            await self._deliver_fail(cur.task, text, "session_lost", oom_kill=oom_kill)
        elif gone is False:
            await self._deliver_fail(
                cur.task,
                f"the session container could not be confirmed gone: {text}",
                "channel_error",
            )

    async def _stop_to_advance(self, cur: Attempt) -> bool:
        """Stop the session before its route advances. True only once Docker shows the
        container is not running: `stopped` lets Argus start the next one at once.
        Otherwise the attempt has ended here."""
        cur.ending = True
        await self._stop_session(cur)
        if await self.runner.confirm_stopped(
            cur.container, container_id=cur.container_id
        ):
            return True
        gone = await self._confirm_gone(cur)
        if gone is False:
            await self._deliver_fail(
                cur.task,
                "the session container could not be confirmed gone, so the route "
                "did not advance",
                "channel_error",
            )
        return bool(gone)

    async def _confirm_gone(self, cur: Attempt) -> bool | None:
        """Remove the session's container and see it gone for `session_gone_s` without a
        break, the claim still renewed. False when Docker does not confirm it in
        `SESSION_GONE_LIMIT_S`, None when the claim was lost or the worker stops."""
        self.current, cur.ending = cur, True
        give_up = self.clock() + SESSION_GONE_LIMIT_S
        removed = False
        while not self._abandoned(cur):
            removed = removed or await self.runner.remove_created(
                cur.container_id or cur.container
            )
            await self._observe(cur)
            wait = SESSION_CHECK_S
            if removed and cur.gone_since is not None:
                left = cur.gone_since + self.session_gone_s - self.clock()
                if left <= 0:
                    return True
                wait = min(wait, left)
            if self.clock() >= give_up:
                return False
            await self._pause(cur, wait)
        return None

    async def _pause(self, cur: Attempt, seconds: float) -> None:
        """Wait, or less when the claim is lost or the worker stops."""
        waiters = [
            asyncio.ensure_future(cur.lost.wait()),
            asyncio.ensure_future(self.stop.wait()),
        ]
        try:
            await asyncio.wait(
                waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            await _cancel_and_join(*waiters)

    async def _lease_failed(self, task: ClaimedTask, err: ArgusError) -> None:
        """No model ran. A refused lease is admission: Argus finds or waits for another
        account and no attempt is spent. A delivery that repeats (no proxy, the raw
        credential, a server error) backs off and is bounded; so does a route, whose
        leases only come with the claim."""
        log.error("account lease failed: %s", err)
        refused = (
            err.status == 409
            and err.code != LEASE_NOT_PROXIED
            and not err.proxy_unavailable
            and task.execution is None
        )
        await self._deliver_fail(
            task,
            f"account lease failed: {err.code}: {err.message}",
            "account_unavailable" if refused else "channel_error",
        )

    async def _watch_scratch(self, cur: Attempt, scratch: Path | None) -> None:
        """Bound the scratch: a bind mount has no size of its own, so its use is
        measured and an attempt over the limit ends (dependency-cache spec 3.9)."""
        cache, limit = self.dirs.dep_cache, self.settings.scratch_max_bytes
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
        return self._explain(await self._storage(cur), text)

    @staticmethod
    def _explain(storage: Storage, text: str) -> tuple[bool, str]:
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
            await _cancel_and_join(*waiters)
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
        """Inject each steer into the session, which acks it once a turn takes it. A
        steer ends the wait for an answer. A quota pause ends only on the one Argus
        sends when the account is back: any other says nothing of that."""
        while True:
            steer, receipt = await cur.steers.get()
            if receipt.cancelled or cur.ending:
                continue
            await cur.session.inject(steer.message, receipt)
            cur.resumed.set()
            if steer.resumes == "quota":
                cur.quota_back.set()

    async def _wait_resumed(self, cur: Attempt, signal: asyncio.Event) -> bool:
        """Hold the attempt, lease renewed by heartbeat, until the resume steer.
        False when the claim was lost or the worker is stopping; `SessionExited` when
        there is no session left to resume."""
        fut = asyncio.ensure_future(signal.wait())
        try:
            kind, value = await self._race(cur, fut)
        finally:
            await _cancel_and_join(fut)
        if kind == "exited":
            raise SessionExited(value)
        if kind != "value":
            return False
        signal.clear()
        return True

    async def _wait_answer(self, cur: Attempt, attempt: int) -> bool:
        """`_wait_resumed`, for `ask_hold_s`. Then the claim goes back to Argus, blocked on
        the open question, and the attempt ends (False). While Argus does not take it
        back, the attempt keeps waiting."""
        waiting = asyncio.ensure_future(self._wait_resumed(cur, cur.resumed))
        hold: float | None = self.ask_hold_s
        try:
            while True:
                await asyncio.wait({waiting}, timeout=hold)
                if waiting.done():
                    return waiting.result()
                try:
                    await self.client.block(cur.task.id, attempt, ANSWER_PENDING)
                    log.info("no answer in time: the claim was given back")
                    return False
                except ArgusError as err:
                    if err.claim_lost:
                        return False
                    # Answered meanwhile (`not_paused`: the steer is on its way), or a
                    # server without this reason: only the answer ends the wait.
                    final = err.permanent or err.code == "not_paused"
                    hold = None if final else self.heartbeat_interval_s
                    log.warning("the unanswered claim was not given back: %s", err)
                except httpx.HTTPError as err:  # Argus is away: ask again later
                    hold = self.heartbeat_interval_s
                    log.warning("the unanswered claim was not given back: %s", err)
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)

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
            if not await self._stop_to_advance(cur):
                return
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
            reason = d.reason or "worker_fail"
            if reason in ("worker_fail", "session_lost"):
                exited = await self._own_exit(cur)
                if exited is not None or reason == "session_lost":
                    await self._lose_session(cur, d.text, exited)
                    return True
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
            if reason == "worker_fail":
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
            return paused and not await self._wait_answer(cur, attempt)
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
        cur.quota_back.clear()  # an earlier pause's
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
                if not await self._wait_resumed(cur, cur.quota_back):
                    return True
                # The pause kept the claim's leases: the session continues on its own.
                assert cur.engine_lease is not None
                await cur.session.apply_lease(cur.engine_lease)
                return False
            if not await self._stop_to_advance(cur):
                return True
            stopped = report_exec.model_copy(update={"stopped": True})
            res = await self._send(
                cur, d, lambda: self.client.report_execution(task.id, stopped)
            )
            if res.paused:  # the last other account went away since the probe
                await self._report_lost(
                    cur, "quota pause after the session was stopped"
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
        if result.paused and not await self._wait_resumed(cur, cur.quota_back):
            return True
        if not result.paused and result.next_account_id is None:
            await self._deliver_fail(task, "no account left", "quota")
            return True
        lease = await self._reach(
            lambda: self._lease(task, "engine", providers), task, cur.lost
        )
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
        if self._acks:  # the report may end the attempt, and no ack counts after that
            try:
                await self.beat()
            except Exception as err:  # the report matters more
                log.warning("steer acks not sent: %s", err)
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

    async def _reach[T](
        self,
        make: Callable[[], Awaitable[T]],
        task: ClaimedTask,
        lost: asyncio.Event | None = None,
    ) -> T:
        """`make()`, asked again while Argus cannot be reached, for as long as the
        claim can outlive the silence: one lease. Every report is fenced, so one that
        arrived although its answer was lost is refused as a claim that ended. Raises
        `GaveUp` when time runs out, the claim is lost or the worker stops."""
        give_up = self.clock() + task.lease_ttl_s
        while True:
            try:
                return await make()
            except httpx.HTTPError as err:
                log.warning("Argus cannot be reached: %s", err)
            ended = [self.stop, *([lost] if lost else [])]
            waiters = [asyncio.ensure_future(e.wait()) for e in ended]
            try:
                await asyncio.wait(
                    waiters,
                    timeout=REPORT_RETRY_S,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                await _cancel_and_join(*waiters)
            if any(e.is_set() for e in ended) or self.clock() >= give_up:
                raise GaveUp

    async def _send_retrying(self, cur: Attempt, d: Directive, make: Any) -> Any:
        for _ in range(MAX_TRANSIENT_RETRIES):
            try:
                return await self._reach(make, cur.task, cur.lost)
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
            task,
            lambda: self.client.fail(
                task.id,
                task.attempt,
                error,
                reason,
                details=details,
                oom_kill=oom_kill,
            ),
        )

    async def _deliver_block(self, task: ClaimedTask, error: str) -> None:
        """End the attempt as the worker's environment: it spends no attempt, the
        workspace is checkpointed as after any block, and an operator unblocks."""
        log.error("attempt blocked: %s", error[:300])
        async with log_span(log, "report", kind="block"):
            await self._deliver_terminal(
                task,
                lambda: self.client.block(task.id, task.attempt, "worker_env", error),
            )

    async def _deliver_terminal(
        self, task: ClaimedTask, make: Callable[[], Awaitable[Any]]
    ) -> None:
        for _ in range(MAX_TRANSIENT_RETRIES):
            try:
                await self._reach(make, task)
                return
            except GaveUp:
                return
            except ArgusError as err:
                if err.status == 409 or err.permanent:
                    return
