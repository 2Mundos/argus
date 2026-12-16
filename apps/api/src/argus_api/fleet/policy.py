"""Process-level fleet policy that pool upserts cannot override."""

from argus_core.fleet import PoolUpsert

from argus_api.config import Settings
from argus_api.errors import ValidationFailedError

ROUTE_BIND_ENV = "ARGUS_INTEGRATION_ROUTE_BIND"
# Worker integration route and MCP broker listeners (integrations 3.6): set by the
# operator, never by a create_worker request.
ROUTE_TOPOLOGY_ENV = (
    ROUTE_BIND_ENV,
    "ARGUS_INTEGRATION_ROUTE_PORT",
    "ARGUS_INTEGRATION_MCP_PORT",
)


def enforce_route_bind(
    body: PoolUpsert, settings: Settings, previous: str | None = None
) -> None:
    """Refuse `ARGUS_INTEGRATION_ROUTE_BIND` in pool env (unless keeping an
    unchanged legacy value on PATCH)."""
    _ = settings
    value = body.env.get(ROUTE_BIND_ENV)
    if value is None or (previous is not None and value == previous):
        return
    raise ValidationFailedError(
        f"{ROUTE_BIND_ENV} cannot be set in pool env; remove it from this pool",
        code="invalid_pool",
    )
