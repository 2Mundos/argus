import asyncio
import contextlib
import hashlib
import logging
import os
import time
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager
from typing import Any

from argus_core.logging import configure_logging, log_context
from argus_core.tasks import InvalidTransitionError
from fastapi import APIRouter, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response
from starlette.types import Scope

from argus_api import mcp_server, reaper
from argus_api.accounts import local_health, pricing, quota_probe
from argus_api.accounts import service as accounts
from argus_api.accounts.claude_login import ClaudeLoginManager
from argus_api.accounts.codex_login import CodexLoginManager
from argus_api.accounts.google_login import GoogleLoginManager
from argus_api.accounts.google_refresh import GoogleTokenRefresher
from argus_api.accounts.local_health import LocalHealth
from argus_api.accounts.quota_probe import QuotaProber
from argus_api.accounts.routes import router as accounts_router
from argus_api.admin.routes import router as admin_router
from argus_api.agents.routes import router as agents_router
from argus_api.artifacts.routes import router as artifacts_router
from argus_api.artifacts.store import LocalArtifactStore
from argus_api.auth import ensure_admin_token
from argus_api.compression import Compression
from argus_api.config import Settings, refuse_preview_data
from argus_api.conversations.routes import router as conversations_router
from argus_api.db import Database, DataDirLock
from argus_api.decisions import merge_supersede
from argus_api.decisions.routes import router as decisions_router
from argus_api.deps import get_db
from argus_api.disk_guard import DiskGuard
from argus_api.disk_guard_pause import PauseController
from argus_api.engines.local import LocalModel
from argus_api.engines.routes import router as engines_router
from argus_api.errors import DomainError
from argus_api.eventlog.routes import router as events_router
from argus_api.fleet import preservation_retention, reconciler, task_workspace_retention
from argus_api.fleet.host_supervisor import HostLogStore
from argus_api.fleet.reconciler import FleetSettings
from argus_api.fleet.routes import router as fleet_router
from argus_api.fleet.storage_usage import StorageScanner
from argus_api.fleet.targets import InProcessTarget, TargetRegistry
from argus_api.fleet.termination_preserve import TerminationPreserver
from argus_api.fleet.workspace_cleanup import WorkspaceCleaner
from argus_api.goals import cycles as goal_cycles
from argus_api.goals.routes import router as goals_router
from argus_api.integrations import forge_move
from argus_api.integrations.routes import router as integrations_router
from argus_api.kinds.routes import router as kinds_router
from argus_api.knowledge.routes import router as knowledge_router
from argus_api.merge_queue import MergeQueue
from argus_api.merge_queue_credentials import router as merge_queue_router
from argus_api.merge_queue_forge import LandingForge
from argus_api.merge_queue_land import Lander
from argus_api.merge_queue_logs import CheckLogs
from argus_api.merge_queue_logs import router as merge_queue_logs_router
from argus_api.merge_queue_switch import router as merge_queue_switch_router
from argus_api.merge_queue_verifier import DockerVerifier
from argus_api.merge_queue_view import router as merge_queue_view_router
from argus_api.model_policy import router as models_router
from argus_api.modeltrace.routes import router as model_trace_router
from argus_api.onboarding import router as onboarding_router
from argus_api.ops import VERSION, LoopStats, ReadinessCache, supervise_task
from argus_api.ops_routes import probes as probes_router
from argus_api.ops_routes import router as ops_router
from argus_api.orchestrator_builtin import loop as builtin_loop
from argus_api.portability.routes import router as portability_router
from argus_api.proxy.routes import router as proxy_router
from argus_api.proxy.wiring import CredentialProxy
from argus_api.request_logging import RequestLoggingMiddleware
from argus_api.routines import runs as routine_runs
from argus_api.routines.routes import router as routines_router
from argus_api.runtime import service as runtime_service
from argus_api.runtime.docker import CliDocker
from argus_api.runtime.routes import router as runtime_router
from argus_api.runtime.service import RuntimeManager
from argus_api.secrets import open_store
from argus_api.settings.routes import router as settings_router
from argus_api.tasks import delivery_dispatch, independent_review, review_settle
from argus_api.tasks.delivery import PrChecker
from argus_api.tasks.draft_routes import router as task_drafts_router
from argus_api.tasks.graph import router as task_graph_router
from argus_api.tasks.review_report import router as review_report_router
from argus_api.tasks.routes import router as tasks_router

log = logging.getLogger("argus")

# HTML CSP for the dashboard; API/JSON responses only get frame-ancestors.
_DASHBOARD_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
    "object-src 'none'; base-uri 'none'"
)
_API_CSP = "frame-ancestors 'none'"


def _api_docs_enabled() -> bool:
    return os.environ.get("ARGUS_API_DOCS") == "1"


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Baseline browser hardening on every response (security-hardening spec)."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        ct = response.headers.get("content-type", "")
        csp = _DASHBOARD_CSP if "text/html" in ct else _API_CSP
        response.headers.setdefault("Content-Security-Policy", csp)
        return response


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    settings = Settings.from_env()
    configure_logging(settings.log_level, settings.log_format)
    refuse_preview_data(settings.data_dir)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with DataDirLock(settings.data_dir):
        db = await Database.open(settings.db_path)
        app.state.db = db
        app.state.settings = settings
        independent_review.model_policy_path = settings.model_policy_path
        pricing.use(settings.pricing_file)
        app.state.artifacts = LocalArtifactStore(
            settings.artifacts_dir, settings.artifact_max_bytes
        )
        secrets, secrets_error = await open_store(
            settings.secrets_path, settings.sops_bin
        )
        if secrets_error:
            log.error("secret store unavailable: %s", secrets_error)
        app.state.secrets = secrets
        try:
            async with db.write() as tx:
                generated = await ensure_admin_token(
                    tx, settings.data_dir, settings.admin_token
                )
        except BaseException:
            await db.close()
            raise
        async with db.write() as tx:
            await accounts.reconcile_secrets(tx, secrets)
        async with db.write() as tx:
            await independent_review.backfill_manual_reviews(tx)
        async with db.write() as tx:
            await goal_cycles.recover_interrupted_cycles(tx)
        if secrets_error is None:
            await forge_move.move_forge_accounts(db, secrets)
        if generated:
            log.warning(
                "Created the initial admin token; read it from %s",
                settings.data_dir / "admin-token",
            )
        app.state.local_model = (
            LocalModel(
                settings.local_model_url,
                settings.local_model,
                timeout_s=settings.local_timeout_s,
            )
            if settings.local_model_url and settings.local_model
            else None
        )
        app.state.codex_login = CodexLoginManager(db, secrets, settings)
        app.state.claude_login = ClaudeLoginManager(db, secrets, settings)
        app.state.google_login = GoogleLoginManager(db, secrets, settings)
        app.state.google_refresher = GoogleTokenRefresher(settings=settings)
        # The built-in orchestrator's loops run here (builtin-orchestrator 3.2).
        app.state.builtin_ready = asyncio.Event()  # set once MCP serves
        app.state.inprocess = InProcessTarget(builtin_loop.make_runner(app))
        app.state.targets = TargetRegistry(inprocess=app.state.inprocess)
        app.state.host_logs = HostLogStore()
        app.state.workspace_cleanup = WorkspaceCleaner(db, app.state.targets, settings)
        app.state.storage_usage = StorageScanner(db, app.state.targets, settings)
        app.state.termination_preserve = TerminationPreserver(
            db, app.state.workspace_cleanup.notify_terminated
        )
        app.state.fleet = FleetSettings(
            argus_url=settings.public_url,
            model_policy_path=settings.model_policy_path,
            launcher=settings.launcher,
            project_runtime=settings.project_runtime,
        )
        app.state.secrets_ok = secrets_error is None
        app.state.started_at = time.monotonic()
        app.state.readiness = ReadinessCache()
        app.state.quota = QuotaProber(db, secrets, settings)
        if settings.credential_proxy_bind:
            app.state.credential_proxy = CredentialProxy(settings, db, secrets)
        app.state.pr_checker = PrChecker(secrets)
        owner = hashlib.sha256(str(settings.data_dir.resolve()).encode()).hexdigest()[
            :12
        ]
        app.state.runtime = RuntimeManager(db, CliDocker(owner), settings)
        app.state.loops = {
            "reaper": LoopStats("reaper", reaper.REAP_INTERVAL_S),
            "reconciler": LoopStats("reconciler", settings.reconcile_interval_s),
        }
        # Every other started loop reports here: authenticated /system and /metrics
        # only, never /readyz (operations 3.5). Loops whose setting is off are absent.
        supervised: dict[str, LoopStats] = {
            "quota": LoopStats(
                "quota", quota_probe.SWEEP_INTERVAL_S, event_driven=True
            ),
            "routines": LoopStats("routines", routine_runs.SCHEDULER_INTERVAL_S),
        }
        if settings.project_runtime:
            # A build may run up to this long between records (runtime/service.py).
            supervised["runtime"] = LoopStats(
                "runtime",
                settings.runtime_build_timeout_s + runtime_service.WORK_SLACK_S,
            )
        if settings.merge_supersede_interval_s > 0:
            for name in (
                "merge_supersede",
                "delivery_dispatch",
                "review_settle",
                "merge_queue",
            ):
                supervised[name] = LoopStats(name, settings.merge_supersede_interval_s)
        if settings.workspace_cleanup_enabled:
            supervised["workspace_cleanup"] = LoopStats(
                "workspace_cleanup", settings.workspace_cleanup_interval_s
            )
            supervised["workspace_cleanup_terminations"] = LoopStats(
                "workspace_cleanup_terminations",
                settings.workspace_cleanup_interval_s,
                event_driven=True,
            )
        supervised["workspace_retention"] = LoopStats(
            "workspace_retention", preservation_retention.INTERVAL_S
        )
        supervised["task_workspace_retention"] = LoopStats(
            "task_workspace_retention", task_workspace_retention.INTERVAL_S
        )
        if settings.credential_proxy_bind:
            supervised["credential_proxy"] = LoopStats(
                "credential_proxy", 60.0, event_driven=True
            )
        google_refresh_on = (
            bool(settings.credential_proxy_bind)
            and settings.google_refresh_interval_s > 0
        )
        if google_refresh_on:
            supervised["google_refresh"] = LoopStats(
                "google_refresh", settings.google_refresh_interval_s
            )
        app.state.supervised = supervised
        # Disk guard keeps its own LoopStats but must not join readiness `loops`
        # (operations 3.5: /readyz checks stay database/reaper/reconciler/disk/secrets).
        # `app.state.disk_guard_loop` exposes it to authenticated /system only.
        disk_guard_stats = LoopStats("disk_guard", settings.disk_guard_interval_s)
        app.state.disk_guard_loop = disk_guard_stats
        if settings.disk_guard_enabled:
            supervised["disk_guard"] = disk_guard_stats
        app.state.disk_guard = DiskGuard(
            settings,
            db,
            disk_guard_stats,
            pause=PauseController(settings, db, app.state.targets)
            if settings.disk_guard_pause
            else None,
        )
        if settings.disk_guard_enabled:
            started = time.monotonic()
            try:
                await app.state.disk_guard.measure_once()
                disk_guard_stats.record(time.monotonic() - started)
            except Exception:
                disk_guard_stats.record(time.monotonic() - started, ok=False)
                raise
        # Local accounts as this process reaches them (local harness spec).
        app.state.local_health = LocalHealth()
        local_due = time.monotonic() + settings.local_health_interval_s

        async def local_probe() -> dict[str, tuple[bool | None, str]]:
            """What the reaper tells the registry about each local account: its own
            API endpoint and models, once per interval (the first one interval
            after start; the stored state stands until then)."""
            nonlocal local_due
            if time.monotonic() < local_due:
                return {}
            local_due = time.monotonic() + settings.local_health_interval_s
            return await local_health.probe_all(
                db,
                app.state.secrets,
                app.state.local_health,
                settings.model_policy_path,
            )

        def start_loop(
            coro: Coroutine[Any, Any, None], stats: LoopStats
        ) -> asyncio.Task[None]:
            # create_task copies the current context, so bind `loop` around it.
            with log_context(loop=stats.name):
                return supervise_task(asyncio.create_task(coro), stats)

        if settings.credential_proxy_bind:
            await app.state.credential_proxy.prepare()
        loops = [
            start_loop(
                reaper.run(
                    db,
                    stats=app.state.loops["reaper"],
                    local_probe=local_probe,
                    quiet_claim_s=settings.quiet_claim_s,
                    stall_fail_s=settings.stall_fail_s,
                ),
                app.state.loops["reaper"],
            ),
            start_loop(app.state.quota.run(supervised["quota"]), supervised["quota"]),
            start_loop(
                routine_runs.run(
                    db, settings.model_policy_path, stats=supervised["routines"]
                ),
                supervised["routines"],
            ),
            *(
                [
                    start_loop(
                        app.state.runtime.run(stats=supervised["runtime"]),
                        supervised["runtime"],
                    )
                ]
                if settings.project_runtime
                else []
            ),
            start_loop(
                reconciler.run(
                    db,
                    app.state.targets,
                    app.state.fleet,
                    settings.reconcile_interval_s,
                    app.state.loops["reconciler"],
                    app.state.termination_preserve.notify_terminated,
                ),
                app.state.loops["reconciler"],
            ),
            *(
                [
                    start_loop(
                        merge_supersede.run(
                            db,
                            app.state.pr_checker,
                            settings.merge_supersede_interval_s,
                            supervised["merge_supersede"],
                        ),
                        supervised["merge_supersede"],
                    )
                ]
                if settings.merge_supersede_interval_s > 0
                else []
            ),
            *(
                [
                    start_loop(
                        delivery_dispatch.run(
                            db,
                            app.state.pr_checker,
                            settings.merge_supersede_interval_s,
                            supervised["delivery_dispatch"],
                        ),
                        supervised["delivery_dispatch"],
                    )
                ]
                if settings.merge_supersede_interval_s > 0
                else []
            ),
            *(
                [
                    start_loop(
                        review_settle.run(
                            db,
                            app.state.pr_checker,
                            settings.merge_supersede_interval_s,
                            supervised["review_settle"],
                        ),
                        supervised["review_settle"],
                    ),
                    start_loop(
                        MergeQueue(
                            db,
                            app.state.pr_checker,
                            DockerVerifier(
                                CliDocker(owner),
                                app.state.secrets,
                                owner,
                                CheckLogs(settings.merge_queue_logs_dir),
                            ),
                            disk_admits=lambda: (
                                app.state.disk_guard.snapshot().claim_admission
                                == "admitted"
                            ),
                            lander=Lander(db, LandingForge(app.state.secrets)),
                        ).run(
                            settings.merge_supersede_interval_s,
                            supervised["merge_queue"],
                        ),
                        supervised["merge_queue"],
                    ),
                ]
                if settings.merge_supersede_interval_s > 0
                else []
            ),
            *(
                [
                    start_loop(
                        app.state.workspace_cleanup.loop(
                            supervised["workspace_cleanup"]
                        ),
                        supervised["workspace_cleanup"],
                    ),
                    start_loop(
                        app.state.workspace_cleanup.follow_terminations(
                            supervised["workspace_cleanup_terminations"]
                        ),
                        supervised["workspace_cleanup_terminations"],
                    ),
                ]
                if settings.workspace_cleanup_enabled
                else []
            ),
            start_loop(
                preservation_retention.run(db, supervised["workspace_retention"]),
                supervised["workspace_retention"],
            ),
            start_loop(
                task_workspace_retention.run(
                    db, supervised["task_workspace_retention"]
                ),
                supervised["task_workspace_retention"],
            ),
            *(
                [start_loop(app.state.disk_guard.run(), disk_guard_stats)]
                if settings.disk_guard_enabled
                else []
            ),
            *(
                [
                    start_loop(
                        app.state.credential_proxy.run(supervised["credential_proxy"]),
                        supervised["credential_proxy"],
                    )
                ]
                if settings.credential_proxy_bind
                else []
            ),
            *(
                [
                    start_loop(
                        app.state.google_refresher.run(
                            db,
                            app.state.secrets,
                            settings.google_refresh_interval_s,
                            supervised["google_refresh"],
                        ),
                        supervised["google_refresh"],
                    )
                ]
                if google_refresh_on
                else []
            ),
        ]
        try:
            if settings.credential_proxy_bind:
                await asyncio.wait_for(
                    app.state.credential_proxy.server.started.wait(), 10.0
                )
            async with mcp_server.endpoint.running():
                app.state.builtin_ready.set()
                try:
                    yield
                finally:
                    # Before MCP and the database close: the loops use both.
                    await app.state.inprocess.stop_all(app.state.fleet.stop_grace)
        finally:
            await app.state.codex_login.shutdown()
            await app.state.claude_login.shutdown()
            await app.state.google_login.shutdown()
            if app.state.workspace_cleanup.current:
                loops.append(app.state.workspace_cleanup.current)
            if app.state.storage_usage.current:
                loops.append(app.state.storage_usage.current)
            for loop in loops:
                loop.cancel()
            for loop in loops:
                with contextlib.suppress(asyncio.CancelledError):
                    await loop
            await app.state.termination_preserve.shutdown()
            await db.close()


_docs = _api_docs_enabled()
app = FastAPI(
    title="Argus",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

# The API lives under /api; the dashboard is served at / by the same process.
api = APIRouter(prefix="/api")
for router in (
    tasks_router,
    review_report_router,
    task_drafts_router,
    task_graph_router,
    model_trace_router,
    agents_router,
    admin_router,
    portability_router,
    kinds_router,
    artifacts_router,
    decisions_router,
    events_router,
    knowledge_router,
    accounts_router,
    integrations_router,
    fleet_router,
    engines_router,
    models_router,
    settings_router,
    merge_queue_router,
    merge_queue_logs_router,
    merge_queue_view_router,
    merge_queue_switch_router,
    onboarding_router,
    conversations_router,
    ops_router,
    proxy_router,
    runtime_router,
    routines_router,
    goals_router,
):
    api.include_router(router)
app.include_router(api)
app.include_router(probes_router)

mcp_server.bind(app)
app.mount("/mcp", mcp_server.endpoint)
app.add_middleware(mcp_server.SlashAlias)
app.add_middleware(SecurityHeadersMiddleware)
# Outermost, so every response is compressed after the others have set their headers.
app.add_middleware(Compression)
# Truly outermost: binds req_id, sets X-Request-ID, and logs request completion.
app.add_middleware(RequestLoggingMiddleware)


@app.exception_handler(DomainError)
async def domain_error(request: Request, exc: DomainError) -> JSONResponse:
    _log_error(request, exc.status, exc.code)
    return _error(exc.status, exc.code, exc.message, exc.details)


@app.exception_handler(RequestValidationError)
async def request_invalid(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """FastAPI's 422, without the offending input: a body can hold a secret."""
    _log_error(request, 422, "request_invalid")
    errors = [
        {k: v for k, v in e.items() if k not in ("input", "ctx", "url")}
        for e in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


@app.exception_handler(InvalidTransitionError)
async def invalid_transition(
    request: Request, exc: InvalidTransitionError
) -> JSONResponse:
    _log_error(request, 409, "invalid_transition")
    return _error(409, "invalid_transition", str(exc))


def _log_error(request: Request, status: int, code: str) -> None:
    """One record per handled error; never the body, query or validation input."""
    log.log(
        logging.WARNING if status in (401, 403, 429) or status >= 500 else logging.INFO,
        "request rejected",
        extra={
            "fields": {
                "status": status,
                "code": code,
                "method": request.method,
                "path": request.url.path,
            }
        },
    )


def _error(
    status: int, code: str, message: str, details: list[str] | None = None
) -> JSONResponse:
    body: dict[str, object] = {"code": code, "message": message}
    if details:
        body["details"] = details
    return JSONResponse({"detail": body}, status)


@app.get("/healthz")
async def healthz(request: Request) -> dict[str, str]:
    async with get_db(request).read() as conn:
        await conn.execute("SELECT 1")
    return {"status": "ok", "version": VERSION}


# Mounted last: it matches every path the API did not. Unset in development,
# where Vite serves the dashboard and proxies /api.
class DashboardFiles(StaticFiles):
    """index.html must be revalidated on every load so an upgrade takes effect at
    once; Vite's content-hashed /assets/* never change, so they cache forever."""

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        if scope["path"].startswith("/assets/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


if (dashboard := Settings.from_env().dashboard_dir) is not None:
    app.mount("/", DashboardFiles(directory=dashboard, html=True), name="dashboard")
