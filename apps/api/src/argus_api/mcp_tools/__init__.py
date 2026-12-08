"""Domain modules that register Argus MCP tools on the shared server."""

from argus_api.mcp_tools import fleet, inbox, platform, tasks, worker

__all__ = ["fleet", "inbox", "platform", "tasks", "worker"]
