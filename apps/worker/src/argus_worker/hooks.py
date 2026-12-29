"""End-to-end attempt lifecycle hooks wiring workspace, inputs, integrations,
delivery policy, and async relays into the 3b supervisor loop (native-worker 3d).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from argus_core.accounts import AccountKind, AccountLease
from argus_core.tasks import ClaimedTask

from argus_worker.api_client import ArgusClient, ArgusError, ForgeProxyLease, Role
from argus_worker.delivery import (
    PROCESS_ENV,
    GitIdentity,
    claimed_git_identity,
    clear_process_file_async,
    parse_forge_repository,
    pool_git_identity,
    pr_body_refs_only,
    review_before_pr,
    scope_command_guard,
    scope_forge_review,
    scope_git_identity,
    scope_git_proxy,
    scope_merge_authorization,
    scope_pr_body_refs_only,
    scope_review_before_pr,
    task_denies_merge,
    task_may_merge,
    write_process_file_async,
)
from argus_worker.integrations.install import (
    TASK_INTEGRATIONS_DIR,
    Installed,
    InstalledIntegrations,
    IntegrationTransports,
    install_task_integrations,
    integration_lines,
    recheck_task_integrations,
    remove_task_integrations,
    sweep_task_integrations,
)
from argus_worker.integrations.install import ClientSource as ClientIntegrationsSource
from argus_worker.integrations.types import McpServerEntry, SessionServers
from argus_worker.integrations.types import Refused as IntegrationRefused
from argus_worker.loop import Refusal
from argus_worker.relays._common import (
    POLL_INTERVAL_S,
    Clock,
    HeldAccountIds,
    PollingRelay,
    reset_relay_file,
    wall_ms,
)
from argus_worker.relays.attach import (
    ATTACH_RECEIPTS_FILE,
    ATTACH_REQUESTS_FILE,
    AttachRelay,
    api_store,
    reset_attach_spool,
)
from argus_worker.relays.changes import CHANGES_RELAY_FILE, ChangesRelay
from argus_worker.relays.command_blocked import CommandBlockedRelay
from argus_worker.relays.git_bridge import (
    GIT_BRIDGE_ENV,
    GitBridgeRelay,
    git_bridge_path,
    reset_git_bridge,
)
from argus_worker.relays.knowledge import (
    KNOWLEDGE_RECEIPTS_FILE,
    KNOWLEDGE_REQUESTS_FILE,
    KnowledgeRelay,
    KnowledgeStored,
    reset_knowledge_spool,
)
from argus_worker.relays.live_log import TASK_LOG_RELAY_FILE, LiveLogRelay
from argus_worker.relays.milestones import MILESTONE_RELAY_FILE, MilestoneRelay
from argus_worker.relays.model_trace import ModelTraceRelay
from argus_worker.relays.pr_urls import pull_requests_of
from argus_worker.relays.provisional_usage import (
    PROVISIONAL_RELAY_FILE,
    ProvisionalUsageRelay,
)
from argus_worker.relays.stderr_tail import (
    STDERR_TAIL_ARTIFACT,
    STDERR_TAIL_POINTER,
    DockerRun,
    inline_excerpt,
    read_session_evidence,
    session_tail,
    stderr_tail_media_type,
)
from argus_worker.relays.task_signals import TaskSignalsRelay
from argus_worker.relays.usage import USAGE_RELAY_FILE, UsageRelay
from argus_worker.runner import DockerCli, DockerError
from argus_worker.sessions.base import PromptContext
from argus_worker.sessions.engine import refresh_google_lease
from argus_worker.sessions.failures import STRUCTURED_AGY_AUTH_REASON
from argus_worker.workspace.cachereclaim import CacheReclaimMode
from argus_worker.workspace.depcache import DepCache
from argus_worker.workspace.git import GitRunner, default_git, git_with_env
from argus_worker.workspace.inputs import (
    HeldInputs,
    InputsFailed,
    inputs_after_attempt,
    inputs_preflight,
    is_canonical_task_id,
    task_input_lines,
)
from argus_worker.workspace.lifecycle import PublishedHead, WorkspaceLifecycle
from argus_worker.workspace.preflight import run_repository_preflight
from argus_worker.workspace.pressure import DiskPressure, PressureSettings
from argus_worker.workspace.repository import has_credentials, normalize_repository_url
from argus_worker.workspace.retention import WorkspaceRetention

log = logging.getLogger("argus_worker.hooks")

MODEL_POLICY_FILE = "argus-model-policy.json"
MAX_PAGES_INLINED = 3
MAX_PAGE_CHARS = 4_000
_POLICY_SCOPES = ("harness", "implementation")
_OPTIONAL_POLICY_SCOPES = ("trivial", "hard_harness", "hard_implementation")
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
    **_BY_PROVIDER,
    "copilot": "copilot",
}


def _canonical_policy(raw: dict[str, dict[str, list[str]]]) -> tuple[dict, str] | None:
    if not set(_POLICY_SCOPES) <= raw.keys() or not raw.keys() <= {
        *_POLICY_SCOPES,
        *_OPTIONAL_POLICY_SCOPES,
    }:
        return None
    policy: dict[str, dict[str, list[str]]] = {}
    for scope in (*_POLICY_SCOPES, *(s for s in _OPTIONAL_POLICY_SCOPES if s in raw)):
        chains = raw[scope]
        if not isinstance(chains, dict):
            return None
        policy[scope] = {name: list(chains[name]) for name in sorted(chains)}
    text = json.dumps(policy, separators=(",", ":"), ensure_ascii=True)
    return policy, hashlib.sha256(text.encode()).hexdigest()


def _preferred_executor(
    engine_provider: str | None, executor_provider: str | None
) -> str | None:
    if executor_provider is not None:
        if engine_provider == "local" and executor_provider == "anthropic":
            return None
        return _EXECUTOR_BY_PROVIDER.get(executor_provider)
    if engine_provider in (None, "local", "custom"):
        return None
    return _EXECUTOR_BY_PROVIDER.get(engine_provider)


def _model_policy_snapshot(
    task: ClaimedTask, leases: Mapping[Role, AccountLease]
) -> dict[str, Any] | None:
    execution = task.execution
    if task.model_policy is not None:
        canonical = _canonical_policy(task.model_policy)
        if canonical is None:
            log.warning("model policy snapshot skipped: invalid claim policy")
            return None
        policy, revision = canonical
        if task.model_policy_revision and revision != task.model_policy_revision:
            log.warning(
                "model policy snapshot skipped: revision mismatch (claim %s, computed %s)",
                task.model_policy_revision,
                revision,
            )
            return None
    elif execution is not None:
        policy: dict[str, dict[str, list[str]]] = {
            "harness": {execution.harness.selector.adapter: [execution.harness.model]},
            "implementation": {},
        }
        if execution.executor is not None:
            policy["implementation"][execution.executor.selector.adapter] = [
                execution.executor.model
            ]
        canonical = _canonical_policy(policy)
        if canonical is None:
            return None
        policy, revision = canonical
    else:
        return None

    engine_lease = leases.get("engine")
    executor_lease = leases.get("executor")
    executor_account = executor_lease or engine_lease
    engine_provider = engine_lease.provider if engine_lease else None
    executor_provider = executor_account.provider if executor_account else None
    adapter = (
        execution.harness.selector.adapter
        if execution is not None
        else _BY_PROVIDER.get(engine_provider or "")
        or (task.harness_model.engine if task.harness_model else None)
    )
    context: dict[str, Any] = {
        "task_id": task.id,
        "attempt": task.attempt,
        "engine": adapter,
        "account_provider": engine_provider,
        "executor_account_provider": executor_provider,
        "engine_account_id": engine_lease.account_id if engine_lease else None,
        "executor_account_id": executor_account.account_id
        if executor_account
        else None,
        "preferred_executor": (
            task.executor_model.executor
            if task.executor_model is not None
            else _preferred_executor(engine_provider, executor_provider)
        ),
        "executor_model": (
            task.executor_model.model_dump(mode="json", exclude_none=True)
            if task.executor_model is not None
            else None
        ),
        "model_switch": task.model_switch,
        "complexity": task.complexity,
        "engine_settings": (
            engine_lease.settings.model_dump(mode="json", exclude_none=True)
            if engine_lease is not None and engine_lease.settings is not None
            else None
        ),
        "executor_settings": (
            executor_lease.settings.model_dump(mode="json", exclude_none=True)
            if executor_lease is not None and executor_lease.settings is not None
            else None
        ),
    }
    if execution is not None:
        context["execution"] = execution.model_dump(mode="json", exclude_none=True)
    return {"policy": policy, "revision": revision, "context": context}


def docker_run_adapter(docker: DockerCli) -> DockerRun:
    """Adapt `DockerCli.run(*args)` to `stderr_tail.DockerRun`."""

    async def _run(args: list[str]) -> tuple[str, str]:
        code, out, err = await docker.run(*args)
        if code != 0:
            raise DockerError(f"docker {args[0]} failed: {err.strip()[:200]}")
        return out, err

    return _run


def _connect_url(leases: Mapping[Role, AccountLease]) -> str | None:
    """The agent's CONNECT URL, identical on all of its delivered leases."""
    return next(
        (
            x.proxy.connect_url
            for x in leases.values()
            if x.proxy and x.proxy.connect_url
        ),
        None,
    )


class NativeAttemptHooks:
    """Composes workspace lifecycle, task inputs, task integrations, delivery env,
    and async spool relays around each attempt in `Worker`."""

    def __init__(
        self,
        client: ArgusClient,
        *,
        group_dir: str,
        checkpoint_dir: str | None = None,
        recovery_dir: str | None = None,
        node_id: str | None = None,
        prior_recheck_s: float = 2.0,
        published_head: PublishedHead | None = None,
        git: GitRunner = default_git,
        docker_run: DockerRun | None = None,
        transports: IntegrationTransports | None = None,
        pool_git_identity_env: Mapping[str, str] | None = None,
        pool_command_guard: str | None = None,
        git_proxy_url: str | None = None,
        git_ca_path: str | None = None,
        host_git_ca_path: str | None = None,
        probe_repository: bool = False,
        cache_reclaim: CacheReclaimMode = "on",
        claude_projects_dir: Callable[[], Awaitable[Path | str | None]] | None = None,
        relay_interval_s: float = POLL_INTERVAL_S,
        clock: Clock | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        disk_pressure: PressureSettings | None = None,
        dep_cache: DepCache | None = None,
    ) -> None:
        self.client = client
        self.group_dir = group_dir
        self._base_git = git
        self.workspace = WorkspaceLifecycle(
            client,
            group_dir=group_dir,
            checkpoint_dir=checkpoint_dir,
            recovery_dir=recovery_dir,
            node_id=node_id,
            prior_recheck_s=prior_recheck_s,
            published_head=published_head,
            git=git,
        )
        self.docker_run = docker_run
        self._session_mcp = SessionServers()
        self.transports = replace(
            transports or IntegrationTransports(), session_mcp=self._session_mcp
        )
        self.pool_identity = pool_git_identity(pool_git_identity_env or {})
        self.pool_command_guard = pool_command_guard
        self.git_proxy_url = git_proxy_url
        self.git_ca_path = git_ca_path
        self.host_git_ca_path = host_git_ca_path
        self.probe_repository = probe_repository
        self.claude_projects_dir = claude_projects_dir
        self.relay_interval_s = relay_interval_s
        self.clock: Clock = clock or wall_ms
        self._sleep = sleep

        self._held_inputs: HeldInputs | None = None
        self.prompt_context = PromptContext()
        self._installed: InstalledIntegrations | None = None
        self._leases: dict[Role, AccountLease] = {}
        self._repo_lease: ForgeProxyLease | None = None
        self._active: tuple[str, int] | None = None
        self._claimed_at_ms: float = 0.0
        self._pr_relayed: set[str] = set()
        self._relays: list[PollingRelay] = []
        self._live_logs: list[LiveLogRelay] = []
        self._session: object | None = None
        self._tail_uploaded: set[tuple[str, int]] = set()
        self._executor_agy_retried = False
        self._executor_recovery_pending = False
        self._executor_terminal_failure: tuple[str, str, str] | None = None
        self._git_bridge_ready = False
        self.retention = WorkspaceRetention(
            client,
            group_dir=group_dir,
            protected=(checkpoint_dir, recovery_dir),
            git=git,
            cache_reclaim=cache_reclaim,
        )
        self.pressure = DiskPressure(
            disk_pressure or PressureSettings(),
            group_dir=group_dir,
            retention=self.retention,
            dep_cache=dep_cache,
        )

    # -- startup ----------------------------------------------------------------

    async def on_startup(self) -> None:
        with contextlib.suppress(Exception):
            await sweep_task_integrations(self.group_dir)

    async def on_idle(self) -> None:
        """Between claims: reclaim under disk pressure (disk-pressure spec), then
        expire finished task workspaces and reclaim terminal tasks' dependency and
        tool caches (task-workspace spec 3.8, 3.8.1)."""
        try:
            await self.pressure.maybe_run()
        except Exception:
            log.exception("disk pressure reclamation failed")
        await self.retention.maybe_sweep()

    # -- before_start -----------------------------------------------------------

    async def _prepare_repository_lease(self, task: ClaimedTask) -> Refusal | None:
        repository_url = task.project_repository
        writes = "repository:write" in (task.required_capabilities or [])
        if not repository_url:
            if not writes:
                return None
            return Refusal(
                "env_repository_unconfigured",
                f"the task needs repository:write, but project {task.project} has no"
                " repository configured",
            )
        if has_credentials(repository_url):
            return None
        try:
            normalized = normalize_repository_url(repository_url)
        except ValueError as err:
            return Refusal("env_workspace_remote_mismatch", str(err))
        try:
            repo_lease = await self.client.repository_proxy_lease(task.id, task.attempt)
        except ArgusError as err:
            return Refusal("env_repository_unavailable", f"{err.code}: {err.message}")
        if repo_lease.provider != normalized.provider:
            return Refusal(
                "env_repository_unavailable",
                f"the forge credential is for {repo_lease.provider}, not this repository",
            )
        self._repo_lease = repo_lease
        proxy_url = self.git_proxy_url or repo_lease.proxy.connect_url
        if self._base_git is default_git and (proxy_url or self.host_git_ca_path):
            extra: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
            if proxy_url:
                extra |= {
                    "HTTPS_PROXY": proxy_url,
                    "https_proxy": proxy_url,
                    "GIT_HTTP_PROXY_AUTHMETHOD": "basic",
                }
            if self.host_git_ca_path:
                extra["GIT_SSL_CAINFO"] = self.host_git_ca_path
            self.workspace.git = git_with_env(extra)
        if self.probe_repository:
            await asyncio.to_thread(os.makedirs, self.group_dir, exist_ok=True)
            failure = await run_repository_preflight(
                repo_lease,
                normalized.clone_url,
                git=self.workspace.git,
                cwd=self.group_dir,
                write=writes,
            )
            if failure is not None:
                return Refusal(failure.reason, failure.error)
        return None

    async def before_start(self, task: ClaimedTask) -> Refusal | None:
        self._held_inputs = None
        self.prompt_context = PromptContext()
        self._installed = None
        self._repo_lease = None
        self._git_bridge_ready = False
        self.workspace.git = self._base_git
        self._pr_relayed = set()
        self._executor_agy_retried = False
        self._executor_recovery_pending = False
        self._executor_terminal_failure = None
        key = f"{task.id}:{task.attempt}"

        repo_refusal = await self._prepare_repository_lease(task)
        if repo_refusal is not None:
            self.workspace.git = self._base_git
            self._repo_lease = None
            return repo_refusal

        refusal = await self.workspace.before_start(task)
        if refusal is not None:
            self.workspace.git = self._base_git
            self._repo_lease = None
            return refusal

        # A first task without a repository finds no instance directory yet.
        await asyncio.to_thread(os.makedirs, self.group_dir, mode=0o700, exist_ok=True)
        wip_ref = (
            task.continuation.wip.ref
            if task.continuation and task.continuation.wip
            else None
        )
        inp = await inputs_preflight(
            self.client,
            self.group_dir,
            task.id,
            task.attempt,
            wip_ref,
        )
        if isinstance(inp, InputsFailed):
            self.workspace._prepared.discard(key)
            return Refusal(inp.reason, inp.error)
        self._held_inputs = inp.held

        engine_provider, executor_provider = self._providers(task)
        if task.integrations or is_canonical_task_id(task.id):
            inst = await install_task_integrations(
                group_dir=self.group_dir,
                task_id=task.id,
                attempt=task.attempt,
                selected=task.integrations,
                engine_provider=engine_provider,
                executor_provider=executor_provider,
                source=ClientIntegrationsSource(self.client),
                transports=self.transports,
            )
            if isinstance(inst, IntegrationRefused):
                self.workspace._prepared.discard(key)
                self._held_inputs = None
                return Refusal(inst.reason, inst.error)
            assert isinstance(inst, Installed)
            self._installed = inst.installed

        self.prompt_context = PromptContext(
            lines=(
                *task_input_lines(inp.inputs),
                *(integration_lines(self._installed) if self._installed else ()),
            ),
            knowledge=await self._knowledge(task),
        )
        await self._sync_process_file(task)
        writable = (
            "repository:write" in (task.required_capabilities or ())
            and self.workspace.workspace is not None
        )
        await asyncio.to_thread(self._reset_spools, writable)
        return None

    async def _knowledge(self, task: ClaimedTask) -> tuple[dict[str, Any], ...]:
        """The claim's pages, the first few with their text (knowledge spec 3.4). A page
        that cannot be read stays a reference."""
        pages: list[dict[str, Any]] = []
        for n, ref in enumerate(
            sorted(task.knowledge_refs, key=lambda r: r.why != "pinned")
        ):
            page = ref.model_dump(mode="json")
            if n < MAX_PAGES_INLINED:
                try:
                    body = str(
                        (await self.client.knowledge_page(ref.page_id)).get("body")
                        or ""
                    )
                    page["body"] = body[:MAX_PAGE_CHARS]
                    page["truncated"] = len(body) > MAX_PAGE_CHARS
                except Exception as err:
                    log.warning("knowledge page %s not read: %s", ref.page_id, err)
            pages.append(page)
        return tuple(pages)

    def bind_leases(self, leases: Mapping[Role, AccountLease]) -> None:
        """The attempt's leases, before `before_start`: integrations depend on them."""
        self._leases = dict(leases)

    def mcp_servers(self) -> Mapping[str, McpServerEntry]:
        return self._session_mcp.servers

    def _providers(self, task: ClaimedTask) -> tuple[str | None, str | None]:
        engine_provider: str | None = None
        executor_provider: str | None = None
        if task.execution is not None:
            engine_provider = task.execution.harness.selector.provider
            if task.execution.executor is not None:
                executor_provider = task.execution.executor.selector.provider
        if engine := self._leases.get("engine"):
            engine_provider = engine.provider
        if executor := self._leases.get("executor"):
            executor_provider = executor.provider
        return engine_provider, executor_provider

    async def _sync_process_file(self, task: ClaimedTask) -> None:
        if not await asyncio.to_thread(os.path.isdir, self.group_dir):
            return
        root = Path(self.group_dir)
        with contextlib.suppress(OSError):
            if task.delivery_process is not None:
                await write_process_file_async(
                    root,
                    task.id,
                    task.attempt,
                    task.delivery_process.model_dump(mode="json"),
                )
            else:
                await clear_process_file_async(root)

    def _reset_spools(self, writable: bool = False) -> None:
        if not os.path.isdir(self.group_dir):
            self._git_bridge_ready = False
            return
        root = Path(self.group_dir)
        for name in (
            CHANGES_RELAY_FILE,
            USAGE_RELAY_FILE,
            PROVISIONAL_RELAY_FILE,
            MILESTONE_RELAY_FILE,
            TASK_LOG_RELAY_FILE,
            ATTACH_REQUESTS_FILE,
            ATTACH_RECEIPTS_FILE,
            KNOWLEDGE_REQUESTS_FILE,
            KNOWLEDGE_RECEIPTS_FILE,
        ):
            with contextlib.suppress(OSError):
                reset_relay_file(root / name)
        with contextlib.suppress(OSError):
            (root / MODEL_POLICY_FILE).unlink()
        with contextlib.suppress(OSError):
            reset_attach_spool(root)
        with contextlib.suppress(OSError):
            reset_knowledge_spool(root)
        self._git_bridge_ready = False
        with contextlib.suppress(OSError):
            self._git_bridge_ready = (
                reset_git_bridge(root, writable=writable) is not None
            )

    def session_workdir(self) -> str | None:
        """The prepared task checkout the engine runs in; None for a task without a
        repository. The path is the same inside the container's workspace mount."""
        ready = self.workspace.workspace
        return ready.path if ready else None

    def git_bridge_dir(self) -> str | None:
        """The narrow per-attempt git write bridge directory, offered only for
        `repository:write` tasks with a prepared workspace."""
        if not self._git_bridge_ready:
            return None
        return str(git_bridge_path(self.group_dir))

    # -- container env ----------------------------------------------------------

    def container_env(
        self,
        task: ClaimedTask,
        env: dict[str, str],
        leases: Mapping[Role, AccountLease],
    ) -> None:
        self._leases = dict(leases)
        scope_forge_review(env, task)
        scope_review_before_pr(env, task)
        scope_pr_body_refs_only(env, task)
        if task.delivery_process is not None:
            env[PROCESS_ENV] = json.dumps(task.delivery_process.model_dump(mode="json"))
        else:
            env.pop(PROCESS_ENV, None)
        scope_merge_authorization(
            env, task, task_may_merge(task), task_denies_merge(task)
        )
        scope_git_identity(
            env, self.pool_identity, claimed_git_identity(task.git_identity)
        )
        scope_command_guard(env, self.pool_command_guard, task.command_guard_enabled)
        repo_connect = self._repo_lease.proxy.connect_url if self._repo_lease else None
        scope_git_proxy(
            env,
            # Per attempt: the CONNECT URL the claim or repository lease delivered, unless pinned.
            proxy_url=self.git_proxy_url or repo_connect or _connect_url(leases),
            ca_path=self.git_ca_path,
            repository=task.project_repository,
        )
        if (
            task.project_repository
            and parse_forge_repository(task.project_repository) is not None
        ):
            env["ARGUS_REPOSITORY_URL"] = task.project_repository
            env["ARGUS_REPOSITORIES_JSON"] = json.dumps(
                {task.project: task.project_repository}
            )
        else:
            env.pop("ARGUS_REPOSITORY_URL", None)
            env.pop("ARGUS_REPOSITORIES_JSON", None)
        if self._installed and self._installed.kubeconfig:
            env["KUBECONFIG"] = self._installed.kubeconfig
        else:
            env.pop("KUBECONFIG", None)
        # `argus-task attach` finds the file bridge here; its default is the retired
        # NanoClaw `/workspace/agent`. Files may come from the task checkout only.
        env["ARGUS_TASK_BRIDGE_DIR"] = self.group_dir
        env["ARGUS_TASK_ATTACH_ROOTS"] = self.session_workdir() or self.group_dir
        # So does `argus-delegate`: where it may run, the frozen policy (its relay files go
        # beside it), and the kubeconfig that only a Claude executor may use.
        env["ARGUS_DELEGATE_ROOTS"] = self.group_dir
        env["ARGUS_MODEL_POLICY_FILE"] = f"{self.group_dir}/{MODEL_POLICY_FILE}"
        env["ARGUS_TASK_INTEGRATIONS_ROOT"] = (
            f"{self.group_dir}/{TASK_INTEGRATIONS_DIR}"
        )
        if bridge := self.git_bridge_dir():
            env[GIT_BRIDGE_ENV] = bridge
        else:
            env.pop(GIT_BRIDGE_ENV, None)

    # -- running attempt (relays + heartbeat + failover) ------------------------

    def bind_session(self, session: object) -> None:
        """The loop hands over the attempt's session: its engine turns feed the usage relay."""
        self._session = session

    async def before_session_start(
        self, task: ClaimedTask, leases: Mapping[Role, AccountLease]
    ) -> None:
        await self._write_model_policy(task, leases)

    async def _write_model_policy(
        self, task: ClaimedTask, leases: Mapping[Role, AccountLease]
    ) -> None:
        if not await asyncio.to_thread(os.path.isdir, self.group_dir):
            return
        root = Path(self.group_dir)
        path = root / MODEL_POLICY_FILE
        snapshot = _model_policy_snapshot(task, leases)
        if snapshot is None:
            with contextlib.suppress(OSError):
                path.unlink()
            return
        tmp = root / f"{MODEL_POLICY_FILE}.tmp"
        try:
            await asyncio.to_thread(
                tmp.write_text, json.dumps(snapshot, separators=(",", ":")) + "\n"
            )
            await asyncio.to_thread(os.replace, tmp, path)
        except OSError as err:
            log.warning("model policy snapshot write failed: %s", err)

    async def on_started(
        self,
        task: ClaimedTask,
        _container: str,
        leases: Mapping[Role, AccountLease],
    ) -> None:
        self._leases = dict(leases)
        self._active = (task.id, task.attempt)
        self._claimed_at_ms = self.clock()

        token = getattr(self.client, "token", None)
        token_secrets = (token,) if isinstance(token, str) and token else ()

        def live_log(source: Literal["worker", "delegate"], **kw: Any) -> LiveLogRelay:
            return LiveLogRelay(
                task.id,
                task.attempt,
                source,
                lambda src, lines: self.client.log(task.id, task.attempt, src, lines),
                secrets=token_secrets,
                now=self.clock,
                **kw,
            )

        self._live_logs = [
            live_log("worker", feed=lambda: getattr(self._session, "live", None))
        ]
        self._relays = list(self._live_logs)
        self._live_logs[0].start(self.relay_interval_s)
        if not await asyncio.to_thread(os.path.isdir, self.group_dir):
            return
        await self._write_model_policy(task, leases)
        root = Path(self.group_dir)

        def held() -> HeldAccountIds:
            eng = self._leases.get("engine")
            exe = self._leases.get("executor")
            return HeldAccountIds(
                engine=eng.account_id if eng else None,
                executor=exe.account_id if exe else None,
            )

        git_bridge: GitBridgeRelay | None = None
        if (
            self._git_bridge_ready
            and "repository:write" in (task.required_capabilities or ())
            and self.workspace.workspace is not None
        ):
            pool_name = self.pool_identity.get("name")
            pool_email = self.pool_identity.get("email")
            fallback_id = (
                GitIdentity(pool_name, pool_email) if pool_name and pool_email else None
            )
            identity = claimed_git_identity(task.git_identity) or fallback_id
            repo_connect = (
                self._repo_lease.proxy.connect_url if self._repo_lease else None
            )

            async def on_pr_published(number: int, url: str, _head_sha: str) -> None:
                if url in self._pr_relayed:
                    return
                with contextlib.suppress(Exception):
                    await self.client.progress(
                        task.id,
                        task.attempt,
                        f"Pull request opened: {url}",
                        kind="pr_opened",
                        data={"number": number, "url": url},
                    )
                    self._pr_relayed.add(url)

            git_bridge = GitBridgeRelay(
                root,
                task.id,
                task.attempt,
                lambda: self._active == (task.id, task.attempt),
                writable=True,
                repository_url=task.project_repository,
                git_identity=identity,
                local_git=self._base_git,
                remote_git=self.workspace.git,
                proxy_url=self.git_proxy_url or repo_connect or _connect_url(leases),
                ca_path=self.host_git_ca_path,
                pr_body_refs_only=pr_body_refs_only(task),
                review_before_pr=review_before_pr(task),
                on_pr_published=on_pr_published,
                now=self.clock,
            )
            with contextlib.suppress(OSError):
                git_bridge.open()
        self._live_logs.append(live_log("delegate", file=root / TASK_LOG_RELAY_FILE))

        attach = AttachRelay(
            root,
            task.id,
            task.attempt,
            lambda: self._active == (task.id, task.attempt),
            api_store(self.client, task.id, task.attempt),
            now=self.clock,
        )
        with contextlib.suppress(OSError):
            attach.open()

        async def store_knowledge(req: dict[str, Any]) -> KnowledgeStored:
            try:
                res = await self.client.write_knowledge(
                    {
                        "title": req["title"],
                        "summary": req["summary"],
                        "tags": list(req["tags"]),
                        "body": req["body"],
                        "reason": req["reason"] or f"Written by task {task.id}",
                        "project": req["project"] or task.project,
                        "sources": [{"type": "task", "ref": task.id}],
                    }
                )
            except ArgusError as err:
                lost = err.claim_lost
                return {
                    "ok": False,
                    "code": "stale_attempt" if lost else err.code,
                    "message": f"{err.status} {err.code}: {err.message}",
                    "retryable": not lost and not err.permanent,
                }
            page = res.get("page") or {}
            proposal = res.get("proposal") or {}
            record = page or proposal
            return KnowledgeStored(
                ok=True,
                status=str(res.get("status")),
                page_id=page.get("id"),
                proposal_id=proposal.get("id"),
                revision=page.get("revision_number"),
                project=str(record.get("project") or ""),
                slug=str(record.get("slug") or ""),
                title=str(record.get("title") or req["title"]),
                bytes=int(req["bytes"]),
                sha256=str(req["sha256"]),
            )

        knowledge = KnowledgeRelay(
            root,
            task.id,
            task.attempt,
            lambda: self._active == (task.id, task.attempt),
            store_knowledge,
            now=self.clock,
        )
        with contextlib.suppress(OSError):
            knowledge.open()

        usage_relay: UsageRelay | None = None

        async def handle_auth_rejected(acct: str) -> None:
            lease = self._leases.get("executor")
            if (
                lease is not None
                and lease.account_id == acct
                and lease.provider == "google"
                and lease.kind == AccountKind.SUBSCRIPTION
            ):
                if self._executor_agy_retried:
                    self._executor_terminal_failure = (
                        STRUCTURED_AGY_AUTH_REASON,
                        "provider_failure",
                        "provider_protocol",
                    )
                    return
                self._executor_agy_retried = True
                outcome = await refresh_google_lease(
                    self.client,
                    lease,
                    task_id=task.id,
                    attempt=task.attempt,
                    role="executor",
                    sleep=self._sleep,
                )
                if outcome.status == "refreshed" and outcome.lease is not None:
                    self._leases["executor"] = outcome.lease
                    if usage_relay is not None:
                        usage_relay.rearm_auth_rejected(acct)
                    self._executor_recovery_pending = True
                    return
                if outcome.status == "rejected":
                    self._executor_terminal_failure = (
                        outcome.error,
                        "provider_failure",
                        "auth_expired",
                    )
                    return
                if outcome.status == "gone" and outcome.claim_lost:
                    return
                self._executor_terminal_failure = (
                    outcome.error or STRUCTURED_AGY_AUTH_REASON,
                    "provider_failure",
                    "provider_protocol",
                )
                return
            await self.client.auth_rejected(
                acct, {"task_id": task.id, "attempt": task.attempt, "role": "executor"}
            )

        usage_relay = UsageRelay(
            root / USAGE_RELAY_FILE,
            task.id,
            task.attempt,
            held,
            lambda acct, body: self.client.usage(acct, dict(body)),
            auth_rejected=handle_auth_rejected,
            feed=lambda: getattr(self._session, "usage_records", ()),
            now=self.clock,
        )

        relays: list[PollingRelay] = [
            *self._live_logs,
            ModelTraceRelay(
                task.id,
                task.attempt,
                held,
                lambda report: self.client.report_models(task.id, report),
                file=root / TASK_LOG_RELAY_FILE,
                generation=(
                    task.execution.generation if task.execution is not None else None
                ),
                feed=lambda: getattr(self._session, "model_reports", ()),
                now=self.clock,
            ),
            ChangesRelay(
                root / CHANGES_RELAY_FILE,
                task.id,
                task.attempt,
                lambda body: self.client.put_changes(task.id, dict(body)),
                now=self.clock,
            ),
            usage_relay,
            ProvisionalUsageRelay(
                root / PROVISIONAL_RELAY_FILE,
                task.id,
                task.attempt,
                held,
                lambda acct, body: self.client.provisional_usage(acct, dict(body)),
                now=self.clock,
            ),
            MilestoneRelay(
                root / MILESTONE_RELAY_FILE,
                task.id,
                task.attempt,
                task.project_repository,
                lambda body: self.client.progress(
                    task.id,
                    int(body["attempt"]),
                    str(body["message"]),
                    kind=str(body["kind"]),
                    data=dict(body["data"]),
                ),
                already_posted=lambda b: (
                    b["kind"] == "pr_opened"
                    and str(b["data"].get("url")) in self._pr_relayed
                ),
                on_posted=lambda b: (
                    self._pr_relayed.add(str(b["data"].get("url")))
                    if b["kind"] == "pr_opened"
                    else None
                ),
                now=self.clock,
            ),
            attach,
            knowledge,
            TaskSignalsRelay(
                root,
                task.id,
                task.attempt,
                self._claimed_at_ms,
                lambda body: self.client.progress(
                    task.id,
                    int(body["attempt"]),
                    str(body["message"]),
                    kind=str(body["kind"]),
                    data=dict(body["data"]),
                ),
                now=self.clock,
                steer_pending=lambda: getattr(self._session, "steer_pending", False),
            ),
        ]
        if git_bridge is not None:
            relays.append(git_bridge)
        if self.claude_projects_dir is not None:
            relays.append(
                CommandBlockedRelay(
                    self.claude_projects_dir,
                    lambda: self._claimed_at_ms,
                    task.id,
                    task.attempt,
                    lambda body: self.client.command_blocked(task.id, dict(body)),
                )
            )
        self._relays = relays
        for relay in relays:
            interval = (
                min(self.relay_interval_s, 0.1)
                if relay is git_bridge
                else self.relay_interval_s
            )
            relay.start(interval)

    async def on_heartbeat(self, task: ClaimedTask) -> None:
        inst = self._installed
        if inst is None or inst.task_id != task.id or inst.attempt != task.attempt:
            return
        with contextlib.suppress(Exception):
            res = await recheck_task_integrations(
                self.group_dir,
                inst,
                ClientIntegrationsSource(self.client),
                self.transports,
            )
            if res.state == "removed":
                self._installed = None
            elif res.state == "refreshed":
                self._installed = res.installed

    async def on_lease_changed(
        self, task: ClaimedTask, leases: Mapping[Role, AccountLease]
    ) -> None:
        self._leases.update(leases)
        await self._write_model_policy(task, self._leases)

    # -- before_terminal & after_attempt ----------------------------------------

    def consume_executor_failure(self) -> tuple[str, str, str] | None:
        failure = self._executor_terminal_failure
        self._executor_terminal_failure = None
        return failure

    def consume_executor_recovery(self) -> bool:
        pending = self._executor_recovery_pending
        self._executor_recovery_pending = False
        return pending

    def on_deliverable_missing(self) -> None:
        """Argus refused a COMPLETE for a missing deliverable: forget the PR URLs
        relayed so far so the next mention is relayed and verified again."""
        self._pr_relayed = set()

    async def drain_live_log(self) -> None:
        """Post both live log sources before COMPLETE/FAIL/ASK (spec 3.7), together,
        within their drain deadline."""
        await asyncio.gather(
            *(relay.drain() for relay in self._live_logs), return_exceptions=True
        )

    async def before_terminal(
        self, task: ClaimedTask, container: str, kind: str, text: str | None
    ) -> str | None:
        await self.drain_live_log()
        for relay in self._relays:
            if relay in self._live_logs:
                continue
            with contextlib.suppress(Exception):
                await relay.drain(timeout_s=2.0)
        if kind == "complete" and text:
            await self._relay_pr_urls(task, text)
        uploaded = await self._upload_stderr_tail(task, container)
        if uploaded is not None and kind in ("fail", "session_lost") and text:
            return inline_excerpt(
                f"{text}; last output: ", uploaded, STDERR_TAIL_POINTER
            )
        return text

    async def _relay_pr_urls(self, task: ClaimedTask, text: str) -> None:
        for pr in pull_requests_of(task.project_repository, text):
            url = str(pr["url"])
            if url in self._pr_relayed:
                continue
            with contextlib.suppress(Exception):
                await self.client.progress(
                    task.id,
                    task.attempt,
                    f"Pull request opened: {url}",
                    kind="pr_opened",
                    data=pr,
                )
                self._pr_relayed.add(url)

    async def _upload_stderr_tail(
        self, task: ClaimedTask, container: str
    ) -> str | None:
        key = (task.id, task.attempt)
        if self.docker_run is None or key in self._tail_uploaded:
            return None
        self._tail_uploaded.add(key)
        try:
            ev = await read_session_evidence(self.docker_run, container)
            tail = session_tail(ev)
            if not tail.text:
                return None
            await asyncio.wait_for(
                self.client.attach(
                    task.id,
                    task.attempt,
                    STDERR_TAIL_ARTIFACT,
                    tail.text.encode("utf-8"),
                    stderr_tail_media_type(tail),
                    role="other",
                ),
                timeout=10.0,
            )
            return tail.text
        except Exception as err:
            log.warning("Could not store stderr-tail (%s): %s", task.id, str(err)[:200])
            return None

    async def after_attempt(self, task: ClaimedTask, *, completed: bool) -> None:
        self._active = None
        relays, self._relays = self._relays, []
        self._live_logs = []
        for relay in relays:
            with contextlib.suppress(Exception):
                await relay.stop()
        with contextlib.suppress(Exception):
            await inputs_after_attempt(
                self.client, self._held_inputs, task.id, task.attempt
            )
        self._held_inputs = None

        await self._cleanup_integrations(task)
        with contextlib.suppress(OSError):
            await clear_process_file_async(Path(self.group_dir))
        try:
            await self.workspace.after_attempt(task, completed=completed)
        finally:
            self.workspace.git = self._base_git
            self._repo_lease = None
            self._git_bridge_ready = False

    async def _cleanup_integrations(self, task: ClaimedTask) -> None:
        self._installed = None
        if self.transports.transport is not None:
            with contextlib.suppress(Exception):
                self.transports.transport.revoke(task.id, task.attempt)
        if self.transports.mcp is not None:
            with contextlib.suppress(Exception):
                self.transports.mcp.revoke(task.id, task.attempt)
        if self.transports.session_mcp is not None:
            with contextlib.suppress(Exception):
                await self.transports.session_mcp.set({})
        if is_canonical_task_id(task.id):
            with contextlib.suppress(Exception):
                await remove_task_integrations(self.group_dir, task.id)
