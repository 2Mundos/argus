"""MCP endpoint for agents (worker lifecycle 3.7), served at /mcp/.

Every tool is a thin call to the REST API, made in-process with the agent's own
bearer token. Scopes, validation, leases, and errors therefore behave exactly
as over HTTP; this module holds no state or logic of its own.

Connect with `Authorization: Bearer <agent token>` (or an admin token for the
orchestrator-style tools).
"""

# Importing `mcp_tools` registers every domain's tools on `server`.
from argus_api import mcp_tools as _mcp_tools
from argus_api.mcp_tools._core import (
    ADMINS,
    ANYONE,
    INSTRUCTIONS,
    MANAGERS,
    ORCHESTRATOR_SKILL,
    WORKERS,
    Endpoint,
    SlashAlias,
    _attachment_bytes,
    _call,
    _compact_schema,
    _describe,
    allowed_mcp_hosts,
    audiences,
    b64decode,
    bind,
    endpoint,
    orchestrator_skill,
    server,
    tool,
)
from argus_api.mcp_tools.worker import claim_task

__all__ = [
    "ADMINS",
    "ANYONE",
    "INSTRUCTIONS",
    "MANAGERS",
    "ORCHESTRATOR_SKILL",
    "WORKERS",
    "Endpoint",
    "SlashAlias",
    "_attachment_bytes",
    "_call",
    "_compact_schema",
    "_describe",
    "_mcp_tools",
    "allowed_mcp_hosts",
    "audiences",
    "b64decode",
    "bind",
    "claim_task",
    "endpoint",
    "orchestrator_skill",
    "server",
    "tool",
]
