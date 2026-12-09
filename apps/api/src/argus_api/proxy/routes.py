"""HTTP routes for the optional credential proxy (credential-proxy spec 3.2)."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response

from argus_api.deps import CallerDep, SettingsDep
from argus_api.errors import ConflictError

router = APIRouter(prefix="/proxy", tags=["proxy"])


@router.get("/ca.pem")
async def get_proxy_ca(
    request: Request, settings: SettingsDep, _caller: CallerDep
) -> Response:
    """Return the public PEM certificate of the install's credential-proxy CA so
    host-native workers can bind-mount it read-only into task containers."""
    proxy = getattr(request.app.state, "credential_proxy", None)
    if settings.credential_proxy_bind is None or proxy is None:
        raise ConflictError(
            "the credential proxy is disabled", code="credential_proxy_disabled"
        )
    if not proxy.ca.cert_path.exists():
        raise ConflictError(
            "the credential proxy CA is not ready yet",
            code="credential_proxy_not_ready",
        )
    return Response(
        content=proxy.ca.cert_pem,
        media_type="application/x-pem-file",
        headers={"Cache-Control": "no-store"},
    )
