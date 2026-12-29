"""Typed client for the existing Argus worker REST API (no server change).

Every method is one call the NanoClaw channel makes (`integrations/nanoclaw/argus.ts`,
`argus-accounts.ts`); the wire models come from `argus_core`. A 4xx/5xx answer is an
`ArgusError` carrying the domain `code`, so the loop can tell a lost claim from a
transient failure.
"""

import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal

import httpx2 as httpx
from argus_core.accounts import (
    AccountLease,
    ExhaustedReport,
    FallbackResult,
    ProxyDelivery,
    proxy_lease_has_raw_credential,
)
from argus_core.agents import AgentRuntime, AgentState
from argus_core.execution_chains import ExecutionReport, ExecutionReportResult
from argus_core.fleet import (
    WorkspaceCacheReport,
    WorkspaceRetentionQuery,
    WorkspaceRetentionReport,
    WorkspaceRetentionVerdicts,
)
from argus_core.logging import register_redacted_secret, unregister_redacted_secret
from argus_core.model_trace import ModelTrace, ModelTraceReport
from argus_core.runtime import (
    HoldRequest,
    PrepareRequest,
    Selection,
    UsedRequest,
    UsedResult,
)
from argus_core.tasks import ClaimedTask, LeaseObservation, TaskResult
from pydantic import BaseModel

# 409 codes meaning the claim is no longer ours: released, superseded or reassigned.
Role = Literal["engine", "executor"]

CLAIM_LOST = frozenset({"stale_attempt", "not_assignee", "not_claimed"})

# 409 codes meaning the install's credential proxy cannot serve this worker: a
# configuration failure (`ARGUS_CREDENTIAL_PROXY_BIND`), not a transient error.
PROXY_UNAVAILABLE = frozenset(
    {"credential_proxy_disabled", "credential_proxy_not_ready"}
)


class ArgusError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: list[str] | None = None,
        *,
        request_id: str | None = None,
    ) -> None:
        suffix = f" [req_id={request_id}]" if request_id else ""
        super().__init__(f"{status} {code}: {message}{suffix}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details or []
        self.request_id = request_id

    @property
    def claim_lost(self) -> bool:
        return self.status == 409 and self.code in CLAIM_LOST

    @property
    def proxy_unavailable(self) -> bool:
        return self.status == 409 and self.code in PROXY_UNAVAILABLE

    @property
    def permanent(self) -> bool:
        """A rejection retrying cannot fix: 4xx other than auth, timeout, conflict,
        early and rate-limit answers."""
        return 400 <= self.status < 500 and self.status not in (401, 408, 409, 425, 429)


def describe_error(
    data: object, status_text: str, raw: str = ""
) -> tuple[str, str, list[str]]:
    """The server's real error whatever its shape: `{detail:{code,message}}` (domain),
    `{detail:[{loc,msg}]}` (request validation), `{detail:"text"}` or no JSON at all."""
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, list):
        parts = []
        for item in detail:
            loc = item.get("loc") if isinstance(item, dict) else None
            msg = item.get("msg") if isinstance(item, dict) else str(item)
            prefix = ".".join(str(x) for x in loc[1:]) + ": " if loc else ""
            parts.append(f"{prefix}{msg}")
        return "validation_failed", "; ".join(parts) or status_text, []
    if isinstance(detail, dict):
        raw_details = detail.get("details")
        details = (
            [d[:300] for d in raw_details if isinstance(d, str)][:20]
            if isinstance(raw_details, list)
            else []
        )
        code = detail.get("code")
        message = detail.get("message")
        return (
            code if isinstance(code, str) else "error",
            message if isinstance(message, str) else str(detail)[:300],
            details,
        )
    if isinstance(detail, str):
        return "error", detail, []
    return "error", raw.strip()[:200] or status_text, []


class Registration(BaseModel):
    agent: dict[str, Any]
    token: str
    heartbeat_interval_s: int


class LeaseRef(BaseModel):
    task_id: str
    attempt: int
    activity_at: datetime | None = None
    observation: LeaseObservation | None = None


class Steer(BaseModel):
    id: str
    task_id: str
    attempt: int
    message: str
    actor: str = ""
    created_at: datetime | None = None
    resumes: str | None = None  # the pause it ends: "ask" or "quota"


class Renewed(BaseModel):
    task_id: str
    attempt: int
    lease_expires_at: datetime


class Rejected(BaseModel):
    task_id: str
    attempt: int
    code: str
    message: str = ""


class HeartbeatResult(BaseModel):
    state: AgentState
    renewed: list[Renewed] = []
    rejected: list[Rejected] = []
    heartbeat_interval_s: int
    steers: list[Steer] = []


class AskResult(BaseModel):
    """POST /tasks/{id}/ask: the decision, plus whether the claim stayed held."""

    id: str | None = None
    paused: bool = False
    pause_reason: str | None = None


class NativeSession(BaseModel):
    session_id: str
    engine: str


class ForgeProxyLease(BaseModel):
    """Proxy-delivered repository lease from `POST /tasks/{id}/repository/credential`."""

    kind: Literal["forge_proxy"] = "forge_proxy"
    lease_id: str
    integration_id: str
    name: str
    provider: Literal["gitea", "github"]
    host: str
    owner: str
    repo: str
    access: Literal["read_only", "read_write"]
    secret_version: int
    config_version: int
    expires_at: datetime | None = None
    proxy: ProxyDelivery


class ArgusClient:
    def __init__(
        self,
        url: str,
        token: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        self.token = token
        if token:
            register_redacted_secret(token)
        self.agent_id: str | None = None
        self._http = httpx.AsyncClient(
            base_url=url.rstrip("/") + "/api", transport=transport, timeout=timeout_s
        )

    async def aclose(self) -> None:
        if self.token:
            unregister_redacted_secret(self.token)
            self.token = None
        await self._http.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | BaseModel | None = None,
        *,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
        as_text: bool = False,
    ) -> Any:
        req_id = secrets.token_hex(6)
        headers: dict[str, str] = {"X-Request-ID": req_id}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if content_type:
            headers["Content-Type"] = content_type
        payload = (
            body.model_dump(mode="json", exclude_none=True)
            if isinstance(body, BaseModel)
            else body
        )
        res = await self._http.request(
            method,
            path,
            json=payload if content is None else None,
            content=content,
            params=params,
            headers=headers,
        )
        data: Any = None
        if as_text and res.status_code < 400:
            return res.text
        if res.content:
            try:
                data = res.json()
            except ValueError:
                data = None  # a proxy's HTML error page: handled by the status below
        if res.status_code >= 400:
            code, message, details = describe_error(
                data, res.reason_phrase, res.text if data is None else ""
            )
            raise ArgusError(res.status_code, code, message, details, request_id=req_id)
        return data

    # -- identity ------------------------------------------------------------------

    async def register(
        self, bootstrap_token: str, name: str, capabilities: list[str]
    ) -> Registration:
        data = await self._call(
            "POST",
            "/agents/register",
            {
                "bootstrap_token": bootstrap_token,
                "name": name,
                "capabilities": capabilities,
            },
        )
        registration = Registration.model_validate(data)
        if self.token:
            unregister_redacted_secret(self.token)
        self.token = registration.token
        register_redacted_secret(registration.token)
        self.agent_id = str(registration.agent.get("id") or "") or None
        return registration

    async def heartbeat(
        self,
        leases: list[LeaseRef],
        runtime: AgentRuntime,
        steer_acks: list[str],
    ) -> HeartbeatResult:
        data = await self._call(
            "POST",
            "/agents/me/heartbeat",
            {
                "leases": [
                    x.model_dump(mode="json", exclude_none=True) for x in leases
                ],
                "runtime": runtime.model_dump(mode="json", exclude_none=True),
                "steer_acks": steer_acks,
            },
        )
        return HeartbeatResult.model_validate(data)

    async def leave(self) -> None:
        await self._call("POST", "/agents/me/leave")

    async def workspace_retention(
        self, task_ids: list[str]
    ) -> WorkspaceRetentionVerdicts:
        """Which of this worker's task workspaces are expired (task workspace 3.8)."""
        data = await self._call(
            "POST",
            "/agents/me/workspace-retention",
            WorkspaceRetentionQuery(task_ids=task_ids),
        )
        return WorkspaceRetentionVerdicts.model_validate(data)

    async def workspace_retention_report(
        self, report: WorkspaceRetentionReport
    ) -> None:
        await self._call("POST", "/agents/me/workspace-retention/report", report)

    async def workspace_cache_report(self, report: WorkspaceCacheReport) -> None:
        await self._call("POST", "/agents/me/workspace-retention/caches", report)

    # -- claim and reports ---------------------------------------------------------

    async def claim(
        self, capabilities: list[str], runtime_providers: list[str], wait_s: float
    ) -> ClaimedTask | None:
        data = await self._call(
            "POST",
            "/tasks/claim",
            {
                "capabilities": capabilities,
                "runtime_providers": runtime_providers,
                "wait_s": wait_s,
                "credential_delivery": "proxy",
            },
        )
        return ClaimedTask.model_validate(data) if data else None

    async def proxy_ca(self) -> str:
        """The public PEM certificate of the credential proxy's CA."""
        return await self._call("GET", "/proxy/ca.pem", as_text=True)

    # -- project runtime -----------------------------------------------------------

    async def runtime_prepare(self, req: PrepareRequest) -> Selection:
        """POST /runtime/prepare: resolve or queue the project's derived image."""
        data = await self._call("POST", "/runtime/prepare", req)
        return Selection.model_validate(data)

    async def runtime_used(self, req: UsedRequest) -> UsedResult:
        """POST /runtime/used: confirm the started container runs the selected image."""
        data = await self._call("POST", "/runtime/used", req)
        return UsedResult.model_validate(data)

    async def runtime_hold(self, req: HoldRequest) -> None:
        """POST /runtime/hold: hold the task without spending an attempt on host/image errors."""
        await self._call("POST", "/runtime/hold", req)

    async def complete(
        self,
        task_id: str,
        attempt: int,
        result: TaskResult,
        native_session: NativeSession | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "attempt": attempt,
            "result": result.model_dump(mode="json", exclude_none=True),
        }
        if native_session:
            body["native_session"] = native_session.model_dump()
        return await self._call("POST", f"/tasks/{task_id}/complete", body)

    async def fail(
        self,
        task_id: str,
        attempt: int,
        error: str,
        reason: str = "worker_fail",
        *,
        details: list[str] | None = None,
        native_session: NativeSession | None = None,
        oom_kill: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "attempt": attempt,
            "error": error[:2000],
            "reason": reason,
        }
        if details:
            body["details"] = details
        if native_session:
            body["native_session"] = native_session.model_dump()
        if oom_kill:
            body["oom_kill"] = True
        return await self._call("POST", f"/tasks/{task_id}/fail", body)

    async def block(
        self,
        task_id: str,
        attempt: int,
        reason: str,
        error: str | None = None,
        *,
        workspace_refused: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"attempt": attempt, "reason": reason}
        if error:
            body["error"] = error[:1500]
        if workspace_refused:
            body["workspace_refused"] = True
        return await self._call("POST", f"/tasks/{task_id}/block", body)

    async def ask(
        self,
        task_id: str,
        attempt: int,
        question: str,
        *,
        options: list[str] | None = None,
        category: Literal["decision", "assistance"] = "decision",
        resource: str | None = None,
    ) -> AskResult:
        body: dict[str, Any] = {
            "attempt": attempt,
            "question": question,
            "category": category,
        }
        if options:
            body["options"] = options
        if resource:
            body["resource"] = resource
        return AskResult.model_validate(
            await self._call("POST", f"/tasks/{task_id}/ask", body)
        )

    async def report_execution(
        self, task_id: str, report: ExecutionReport
    ) -> ExecutionReportResult:
        data = await self._call(
            "POST", f"/tasks/{task_id}/execution", report.model_dump(mode="json")
        )
        return ExecutionReportResult.model_validate(data or {})

    async def report_models(
        self, task_id: str, report: ModelTraceReport
    ) -> ModelTrace | None:
        data = await self._call(
            "POST", f"/tasks/{task_id}/models", report.model_dump(mode="json")
        )
        return ModelTrace.model_validate(data) if data else None

    async def progress(
        self,
        task_id: str,
        attempt: int,
        message: str,
        *,
        percent: int | None = None,
        kind: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        """A progress note, or a milestone when `kind` and `data` are given."""
        body: dict[str, Any] = {"attempt": attempt, "message": message}
        if percent is not None:
            body["percent"] = percent
        if kind:
            body["kind"] = kind
            body["data"] = data or {}
        await self._call("POST", f"/tasks/{task_id}/progress", body)

    async def log(
        self, task_id: str, attempt: int, source: str, lines: list[str]
    ) -> None:
        await self._call(
            "POST",
            f"/tasks/{task_id}/log",
            {"attempt": attempt, "source": source, "lines": lines},
        )

    async def put_changes(self, task_id: str, body: dict[str, Any]) -> None:
        await self._call("PUT", f"/tasks/{task_id}/changes", body)

    async def command_blocked(self, task_id: str, body: dict[str, Any]) -> None:
        await self._call("POST", f"/tasks/{task_id}/command-blocked", body)

    async def attach(
        self,
        task_id: str,
        attempt: int,
        name: str,
        data: bytes,
        media_type: str,
        role: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"attempt": attempt, "name": name}
        if role:
            params["role"] = role
        return await self._call(
            "POST",
            f"/tasks/{task_id}/artifacts",
            params=params,
            content=data,
            content_type=media_type,
        )

    async def write_knowledge(self, body: dict[str, Any]) -> dict[str, Any]:
        """Create a knowledge page as this agent (`agent:<id>` is its author); the answer
        says whether it was `published` or `proposed`."""
        return await self._call("POST", "/knowledge/pages", body)

    async def knowledge_page(self, page_id: str) -> dict[str, Any]:
        return await self._call("GET", f"/knowledge/pages/{page_id}")

    # -- account leases ------------------------------------------------------------

    async def lease(
        self,
        runtime_providers: list[str],
        *,
        task_id: str,
        attempt: int,
        role: Role = "engine",
        reuse_held: bool = False,
    ) -> AccountLease:
        """Always the credential-proxy delivery: the lease carries an opaque token
        and base URLs, never the credential. `409 credential_proxy_disabled` means
        the API has no proxy listener."""
        data = await self._call(
            "POST",
            "/accounts/lease",
            {
                "runtime_providers": runtime_providers,
                "role": role,
                "reuse_held": reuse_held,
                "task_id": task_id,
                "attempt": attempt,
                "credential_delivery": "proxy",
            },
        )
        return AccountLease.model_validate(data)

    async def release(self, role: Role | None = None) -> None:
        await self._call(
            "POST", "/accounts/release", params={"role": role} if role else None
        )

    async def awaiting_quota(
        self, capabilities: list[str], runtime_providers: list[str]
    ) -> dict[str, Any]:
        return await self._call(
            "POST",
            "/accounts/awaiting-quota",
            {"capabilities": capabilities, "runtime_providers": runtime_providers},
        )

    async def exhausted(
        self, account_id: str, report: ExhaustedReport
    ) -> FallbackResult:
        data = await self._call(
            "POST",
            f"/accounts/{account_id}/exhausted",
            report.model_dump(mode="json", exclude_none=True),
        )
        return FallbackResult.model_validate(data)

    async def auth_rejected(self, account_id: str, body: dict[str, Any]) -> None:
        await self._call("POST", f"/accounts/{account_id}/auth-rejected", body)

    async def refresh_credential(
        self,
        account_id: str,
        *,
        task_id: str,
        attempt: int,
        role: Role,
        force: bool = False,
    ) -> AccountLease:
        """Ask the control plane for a refreshed proxy-delivered lease mid-attempt."""
        data = await self._call(
            "POST",
            f"/accounts/{account_id}/credential/refresh",
            {
                "task_id": task_id,
                "attempt": attempt,
                "role": role,
                "force": force,
            },
        )
        refreshed = AccountLease.model_validate(data)
        if refreshed.provider != "local" and (
            proxy_lease_has_raw_credential(refreshed.credential)
            or refreshed.proxy is None
        ):
            raise ArgusError(
                409,
                "lease_not_proxied",
                f"the refreshed {role} lease for {refreshed.provider} was not delivered "
                "through the credential proxy",
            )
        return refreshed

    async def usage(self, account_id: str, body: dict[str, Any]) -> None:
        await self._call("POST", f"/accounts/{account_id}/usage", body)

    async def provisional_usage(self, account_id: str, body: dict[str, Any]) -> None:
        await self._call("POST", f"/accounts/{account_id}/usage/provisional", body)

    # -- workspace, checkpoint and task inputs -------------------------------------

    async def report_checkpoint(
        self, task_id: str, attempt: int, state: str, detail: str | None = None
    ) -> dict[str, Any]:
        """POST /tasks/{id}/attempts/{attempt}/checkpoint (task-finalization 3.3)."""
        body: dict[str, Any] = {"state": state}
        if detail:
            body["detail"] = detail[:200]
        return await self._call(
            "POST", f"/tasks/{task_id}/attempts/{attempt}/checkpoint", body
        )

    async def attest_checkpoint(
        self, task_id: str, attempt: int, body: dict[str, Any]
    ) -> dict[str, Any]:
        """POST .../checkpoint/attest (admin token; task-finalization 3.3.1)."""
        return await self._call(
            "POST", f"/tasks/{task_id}/attempts/{attempt}/checkpoint/attest", body
        )

    async def prior_workspaces(self, task_id: str, attempt: int) -> list[Any]:
        data = await self._call(
            "GET", f"/tasks/{task_id}/prior-workspaces", params={"attempt": attempt}
        )
        return data if isinstance(data, list) else []

    async def observe_wip(
        self, task_id: str, attempt: int, summary: str, ref: str
    ) -> dict[str, Any]:
        """POST /tasks/{id}/observations with a WIP reference; the answer carries the
        task's effective `continuation`."""
        data = await self._call(
            "POST",
            f"/tasks/{task_id}/observations",
            {"attempt": attempt, "wip": {"summary": summary, "ref": ref}},
        )
        return data if isinstance(data, dict) else {}

    async def integrations_status(self, task_id: str, attempt: int) -> list[Any]:
        """GET /tasks/{id}/integrations/status: the non-secret state of every
        integration the task opted into (integrations spec 3.6)."""
        data = await self._call(
            "GET", f"/tasks/{task_id}/integrations/status", params={"attempt": attempt}
        )
        return data if isinstance(data, list) else []

    async def integrations_credential(
        self, task_id: str, integration_id: str, attempt: int, secret_version: int
    ) -> dict[str, Any]:
        """POST /tasks/{id}/integrations/{iid}/credential: the one answer with a token.
        The caller never logs it."""
        data = await self._call(
            "POST",
            f"/tasks/{task_id}/integrations/{integration_id}/credential",
            {"attempt": attempt, "secret_version": secret_version},
        )
        return data if isinstance(data, dict) else {}

    async def repository_proxy_lease(
        self, task_id: str, attempt: int
    ) -> ForgeProxyLease:
        """POST /tasks/{id}/repository/credential with `credential_delivery="proxy"`."""
        data = await self._call(
            "POST",
            f"/tasks/{task_id}/repository/credential",
            {"attempt": attempt, "credential_delivery": "proxy"},
        )
        return ForgeProxyLease.model_validate(data)

    async def list_inputs(self, task_id: str) -> Any:
        return await self._call("GET", f"/tasks/{task_id}/inputs")

    @asynccontextmanager
    async def input_content(
        self, artifact_id: str, range_header: str | None = None
    ) -> AsyncGenerator[httpx.Response]:
        """GET /artifacts/{id}/content as an unbuffered stream. A status is not an
        error here: a Range answer and its headers reach the caller as they are."""
        headers = {"X-Request-ID": secrets.token_hex(6)}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if range_header:
            headers["Range"] = range_header
        async with self._http.stream(
            "GET", f"/artifacts/{artifact_id}/content", headers=headers
        ) as res:
            yield res

    async def input_receipt(
        self, task_id: str, artifact_id: str, attempt: int, receipt: dict[str, Any]
    ) -> None:
        """POST /tasks/{id}/inputs/{artifact_id}/receipt; the caller treats it as best
        effort."""
        await self._call(
            "POST",
            f"/tasks/{task_id}/inputs/{artifact_id}/receipt",
            {"attempt": attempt, **receipt},
        )


__all__ = [
    "CLAIM_LOST",
    "ArgusClient",
    "ArgusError",
    "AskResult",
    "ForgeProxyLease",
    "HeartbeatResult",
    "LeaseRef",
    "NativeSession",
    "Registration",
    "Role",
    "Steer",
    "describe_error",
]
