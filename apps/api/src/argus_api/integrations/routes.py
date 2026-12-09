"""REST routes for integrations (docs/specs/integrations.spec.md 3.4, 3.6).

Records and task opt-in are admin only and never return a secret. The two worker
routes are internal (left out of the OpenAPI document): the non-secret status and
the one route that returns a credential, to the worker holding the attempt.
"""

from typing import Annotated

from argus_core.auth import Scope
from argus_core.tasks import Task
from fastapi import APIRouter, Query, Request, Response, status

from argus_api.auth import Identity
from argus_api.deps import AdminDep, DbDep, SecretsDep, SettingsDep, require
from argus_api.errors import ConflictError
from argus_api.integrations import delivery, service
from argus_api.integrations.delivery import (
    DeliveryRequest,
    ForgeCredential,
    ForgeProxyLease,
    IntegrationState,
    KubernetesCredential,
    McpCredential,
    RepositoryDeliveryRequest,
    TaskIntegrations,
)
from argus_api.integrations.service import (
    Integration,
    IntegrationCreate,
    IntegrationRotate,
    IntegrationUpdate,
)

router = APIRouter(tags=["integrations"])


def _probe(request: Request) -> dict:
    # Tests install a fake transport and resolver; production uses neither.
    return {
        "transport": getattr(request.app.state, "integration_transport", None),
        "resolve": getattr(request.app.state, "integration_resolver", None),
    }


@router.get("/integrations")
async def list_integrations(db: DbDep, _: AdminDep) -> list[Integration]:
    """Every project's integrations, revoked included. Never a secret."""
    return await service.list_all(db)


@router.get("/projects/{slug}/integrations")
async def list_project_integrations(
    slug: str, db: DbDep, _: AdminDep
) -> list[Integration]:
    return await service.list_all(db, slug)


@router.post("/projects/{slug}/integrations", status_code=status.HTTP_201_CREATED)
async def create_integration(
    slug: str,
    body: IntegrationCreate,
    request: Request,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
) -> Integration:
    """The token goes to the SOPS file; the row keeps only its reference."""
    return await service.create(
        db,
        secrets,
        slug,
        body,
        caller.actor,
        store_available=request.app.state.secrets_ok,
    )


@router.get("/projects/{slug}/integrations/{integration_id}")
async def get_integration(
    slug: str, integration_id: str, db: DbDep, _: AdminDep
) -> Integration:
    return await service.get(db, slug, integration_id)


@router.patch("/projects/{slug}/integrations/{integration_id}")
async def update_integration(
    slug: str, integration_id: str, body: IntegrationUpdate, db: DbDep, caller: AdminDep
) -> Integration:
    """Correct the config or access, keeping the credential: pass the `version` you
    read as `expected_version`. Validation goes back to `unchecked`."""
    return await service.update(db, slug, integration_id, body, caller.actor)


@router.post("/projects/{slug}/integrations/{integration_id}/validate")
async def validate_integration(
    slug: str,
    integration_id: str,
    request: Request,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
) -> Integration:
    return await service.validate(
        db,
        secrets,
        slug,
        integration_id,
        caller.actor,
        store_available=request.app.state.secrets_ok,
        **_probe(request),
    )


@router.post("/projects/{slug}/integrations/{integration_id}/rotate")
async def rotate_integration(
    slug: str,
    integration_id: str,
    body: IntegrationRotate,
    request: Request,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
) -> Integration:
    """Replace the token; validation goes back to `unchecked`."""
    return await service.rotate(
        db,
        secrets,
        slug,
        integration_id,
        body,
        caller.actor,
        store_available=request.app.state.secrets_ok,
    )


@router.post("/projects/{slug}/integrations/{integration_id}/revoke")
async def revoke_integration(
    slug: str,
    integration_id: str,
    request: Request,
    db: DbDep,
    caller: AdminDep,
    secrets: SecretsDep,
) -> Integration:
    """Delete the token from the SOPS file; the record stays, revoked."""
    return await service.revoke(
        db,
        secrets,
        slug,
        integration_id,
        caller.actor,
        store_available=request.app.state.secrets_ok,
    )


@router.delete(
    "/projects/{slug}/integrations/{integration_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_integration(
    slug: str, integration_id: str, db: DbDep, caller: AdminDep
) -> Response:
    """Remove a revoked record; an active one is `409 integration_active`."""
    await service.delete(db, slug, integration_id, caller.actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/tasks/{task_id}/integrations")
async def set_task_integrations(
    task_id: str, body: TaskIntegrations, db: DbDep, caller: AdminDep
) -> Task:
    """Opt a task into Kubernetes and MCP integrations of its own project (ids
    only), or clear the list. Each id must be active, and an MCP one must not be
    read-only without a tool allowlist; not while an attempt runs. Selecting is
    the only grant: capabilities, titles and pool labels never give a task a
    credential."""
    async with db.write() as tx:
        return await delivery.set_selection(tx, task_id, body, caller.actor)


# Worker only: an orchestrator or admin token holds no attempt and gets 403.
WorkerDep = Annotated[Identity, require(Scope.WORKER)]


@router.get("/tasks/{task_id}/integrations/status", include_in_schema=False)
async def task_integration_status(
    task_id: str,
    attempt: Annotated[int, Query()],
    request: Request,
    db: DbDep,
    caller: WorkerDep,
    secrets: SecretsDep,
) -> list[IntegrationState]:
    """Non-secret: each selected integration and whether it is deliverable now."""
    assert caller.agent_id is not None
    async with db.snapshot() as snap:
        return await delivery.status(
            snap,
            task_id,
            attempt,
            caller.agent_id,
            secrets,
            store_available=request.app.state.secrets_ok,
        )


@router.post(
    "/tasks/{task_id}/integrations/{integration_id}/credential",
    include_in_schema=False,
)
async def deliver_task_integration(
    task_id: str,
    integration_id: str,
    body: DeliveryRequest,
    request: Request,
    response: Response,
    db: DbDep,
    caller: WorkerDep,
    secrets: SecretsDep,
) -> KubernetesCredential | McpCredential:
    """The credential, to the worker holding this exact attempt (spec 3.6)."""
    assert caller.agent_id is not None
    response.headers["Cache-Control"] = "no-store"
    async with db.write() as tx:
        return await delivery.deliver(
            tx,
            task_id,
            integration_id,
            body,
            caller.agent_id,
            caller.actor,
            secrets,
            store_available=request.app.state.secrets_ok,
        )


@router.post("/tasks/{task_id}/repository/credential", include_in_schema=False)
async def deliver_repository_credential(
    task_id: str,
    body: RepositoryDeliveryRequest,
    request: Request,
    response: Response,
    db: DbDep,
    caller: WorkerDep,
    secrets: SecretsDep,
    settings: SettingsDep,
) -> ForgeCredential | ForgeProxyLease:
    """The project's forge credential, to the worker holding this exact attempt
    (forge integrations spec 3.4). `credential_delivery="proxy"` returns a
    claim-scoped proxy lease instead of the raw token."""
    assert caller.agent_id is not None
    response.headers["Cache-Control"] = "no-store"
    if body.credential_delivery == "proxy":
        proxy_base = settings.credential_proxy_client_addr
        proxy_svc = getattr(request.app.state, "credential_proxy", None)
        if (
            settings.credential_proxy_bind is None
            or proxy_base is None
            or proxy_svc is None
        ):
            raise ConflictError(
                "the credential proxy is disabled",
                code="credential_proxy_disabled",
            )
        async with db.write() as tx:
            return await delivery.repository_proxy_lease(
                tx,
                task_id,
                body,
                caller.agent_id,
                caller.actor,
                secrets,
                minter=proxy_svc.tokens,
                proxy_base=proxy_base,
                store_available=request.app.state.secrets_ok,
            )
    async with db.write() as tx:
        return await delivery.repository_credential(
            tx,
            task_id,
            body,
            caller.agent_id,
            caller.actor,
            secrets,
            store_available=request.app.state.secrets_ok,
        )
