"""FastAPI dependencies: database access and scope checks (worker lifecycle 3.6)."""

from typing import Annotated

from argus_core.auth import Scope
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from argus_api.auth import Identity, authenticate
from argus_api.config import Settings
from argus_api.db import Database
from argus_api.errors import ForbiddenError, UnauthorizedError
from argus_api.secrets import SecretStore

_bearer = HTTPBearer(auto_error=False)


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_secrets(request: Request) -> SecretStore:
    return request.app.state.secrets


async def get_token_identity(
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Identity:
    """Every route except /healthz and /agents/register needs a valid token."""
    if credentials is None:
        raise UnauthorizedError("missing bearer token", code="missing_token")
    async with db.read() as conn:
        identity = await authenticate(conn, credentials.credentials, now=db.now())
    request.state.caller_kind = (
        "agent"
        if identity.agent_id is not None and identity.scope == Scope.WORKER
        else identity.scope.value
    )
    return identity


def get_caller(
    identity: Annotated[Identity, Depends(get_token_identity)],
) -> Identity:
    """The caller of every route but the supervisor sync, which alone takes a
    supervisor token."""
    if identity.scope is Scope.SUPERVISOR:
        raise ForbiddenError("a supervisor token only works on its own pool's sync")
    return identity


def require_supervisor(
    name: str, identity: Annotated[Identity, Depends(get_token_identity)]
) -> Identity:
    """An admin, or the supervisor token of the pool named in the path."""
    if identity.scope is Scope.ADMIN or (
        identity.scope is Scope.SUPERVISOR and identity.pool == name
    ):
        return identity
    raise ForbiddenError(f"requires scope admin or the supervisor token of {name}")


def require(*scopes: Scope):
    def check(caller: Annotated[Identity, Depends(get_caller)]) -> Identity:
        if caller.scope not in scopes:
            raise ForbiddenError(
                f"requires scope {' or '.join(scopes)}; this token is {caller.scope}"
            )
        return caller

    return Depends(check)


def require_agent(caller: Annotated[Identity, Depends(get_caller)]) -> str:
    """Worker operations need an agent identity (worker or orchestrator)."""
    if caller.agent_id is None:
        raise ForbiddenError("requires an agent token; admin tokens are not agents")
    return caller.agent_id


def bearer_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str | None:
    """The raw token exactly as `get_caller` parsed it (the same, cached dependency)."""
    return credentials.credentials if credentials else None


DbDep = Annotated[Database, Depends(get_db)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
SecretsDep = Annotated[SecretStore, Depends(get_secrets)]
CallerDep = Annotated[Identity, Depends(get_caller)]
AgentDep = Annotated[str, Depends(require_agent)]
TokenDep = Annotated[str | None, Depends(bearer_token)]
ManagerDep = Annotated[Identity, require(Scope.ORCHESTRATOR, Scope.ADMIN)]
AdminDep = Annotated[Identity, require(Scope.ADMIN)]
SupervisorDep = Annotated[Identity, Depends(require_supervisor)]
