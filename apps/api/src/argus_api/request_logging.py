"""Pure-ASGI request correlation and completion logging (logging spec 3.3).

Never buffers streaming responses or SSE (does not use `BaseHTTPMiddleware`).
Reads/mints `X-Request-ID`, reuses an already-bound `req_id` on in-process ASGI
subrequests (MCP → REST), echoes `X-Request-ID` on every HTTP response, and
emits one structured completion record with poll-flood filtering.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Any

from argus_core.logging import current_req_id, log_context
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger("argus_api.http")

REQUEST_ID_HEADER = b"x-request-id"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HEARTBEAT_PATH = re.compile(r"^/api/agents/[^/]+/heartbeat$")


def _extract_request_id(scope: Scope) -> str:
    for name, value in scope.get("headers", ()):
        if name.lower() == REQUEST_ID_HEADER:
            try:
                text = value.decode("ascii").strip()
            except UnicodeDecodeError:
                break
            if _VALID_REQUEST_ID.fullmatch(text):
                return text
            break
    return secrets.token_hex(6)


def _with_request_id_header(
    headers: list[tuple[bytes, bytes]], req_id: str
) -> list[tuple[bytes, bytes]]:
    encoded = req_id.encode("ascii")
    out = [(k, v) for k, v in headers if k.lower() != REQUEST_ID_HEADER]
    out.append((REQUEST_ID_HEADER, encoded))
    return out


def _completion_level(*, method: str, path: str, status: int, internal: bool) -> int:
    if status >= 500:
        return logging.ERROR
    if status in (401, 403, 429):
        return logging.WARNING
    if status >= 400:
        return logging.INFO
    if internal:
        return logging.DEBUG
    if method in ("GET", "HEAD"):
        return logging.DEBUG
    if method == "POST" and path == "/api/tasks/claim" and status == 204:
        return logging.DEBUG
    if method == "POST" and _HEARTBEAT_PATH.fullmatch(path) and status == 200:
        return logging.DEBUG
    return logging.INFO


class RequestLoggingMiddleware:
    """Outermost pure-ASGI middleware for `X-Request-ID` and HTTP access logs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        bound = current_req_id()
        internal = bound is not None
        req_id = bound if bound is not None else _extract_request_id(scope)

        # Ensure `scope["state"]` exists so `get_caller` can record caller_kind.
        state: dict[str, Any] = scope.setdefault("state", {})
        method = str(scope.get("method", ""))
        path = str(scope.get("path", ""))
        started = time.monotonic()
        status: int | None = None
        logged = False

        def emit(final_status: int) -> None:
            nonlocal logged
            if logged:
                return
            logged = True
            duration_ms = round((time.monotonic() - started) * 1000)
            caller = state.get("caller_kind", "anonymous")
            level = _completion_level(
                method=method, path=path, status=final_status, internal=internal
            )
            log.log(
                level,
                "%s %s %d",
                method,
                path,
                final_status,
                extra={
                    "fields": {
                        "method": method,
                        "path": path,
                        "status": final_status,
                        "duration_ms": duration_ms,
                        "caller": caller,
                    }
                },
            )

        async def send_wrapped(message: Message) -> None:
            nonlocal status
            msg_type = message["type"]
            if msg_type == "http.response.start":
                status = int(message["status"])
                raw_headers = list(message.get("headers", ()))
                message = {
                    **message,
                    "headers": _with_request_id_header(raw_headers, req_id),
                }
                await send(message)
                return
            await send(message)
            if msg_type == "http.response.body" and not message.get("more_body", False):
                emit(status if status is not None else 200)

        with log_context(req_id=req_id):
            try:
                await self.app(scope, receive, send_wrapped)
            except BaseException:
                emit(status if status is not None else 500)
                raise
            finally:
                if not logged and status is not None:
                    emit(status)
