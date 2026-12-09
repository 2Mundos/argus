"""Cursor `api_key` exchange for the credential proxy (credential-proxy spec 3.4).

The Cursor CLI trades an API key for a short-lived access token with
`POST https://api2.cursor.sh/auth/exchange_user_api_key` (key as bearer). The proxy
does it here, in the control plane: the key and the exchange endpoint never reach a
container, and the answer's refresh token is dropped. Tokens live in memory only, so
a restart exchanges again. Failures carry a fixed reason; no key, token or upstream
text is logged or returned.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx2 as httpx
from argus_core import cursor_auth

from argus_api.proxy.scopes import CURSOR_HOST, margin_for

log = logging.getLogger(__name__)

EXCHANGE_URL = f"https://{CURSOR_HOST}/auth/exchange_user_api_key"
TIMEOUT_S = 15.0
ATTEMPTS = 2  # one retry, on a network error, a timeout or a 5xx/429 only
RETRY_DELAY_S = 0.5

REJECTED = "key_rejected"
UNAVAILABLE = "exchange_unavailable"
BAD_ANSWER = "no_usable_token"


class ExchangeError(Exception):
    """The exchange gave no token. `reason` is one of the fixed codes above."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ExchangedToken:
    value: str = field(repr=False)
    expires_at: datetime


def _fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()


class CursorExchanger:
    """Per-account in-memory cache of exchanged tokens with single-flight."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        retry_delay_s: float = RETRY_DELAY_S,
    ) -> None:
        self._transport = transport
        self._now = now
        self._retry_delay_s = retry_delay_s
        # account id -> (key fingerprint, token); a rotated key misses the cache.
        self._cache: dict[str, tuple[str, ExchangedToken]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def __len__(self) -> int:
        return len(self._cache)

    def evict(self, account_id: str) -> None:
        self._cache.pop(account_id, None)

    def _usable(self, token: ExchangedToken) -> bool:
        return token.expires_at - margin_for("cursor") > self._now()

    async def token_for(self, account_id: str, api_key: str) -> ExchangedToken:
        fingerprint = _fingerprint(api_key)
        if (token := self._hit(account_id, fingerprint)) is not None:
            return token
        lock = self._locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            if (token := self._hit(account_id, fingerprint)) is not None:
                return token
            try:
                token = await self._exchange(api_key)
            except ExchangeError as exc:
                self._cache.pop(account_id, None)
                log.warning(
                    "cursor api_key exchange failed: account=%s reason=%s",
                    account_id,
                    exc.reason,
                )
                raise
            self._cache[account_id] = (fingerprint, token)
            return token

    def _hit(self, account_id: str, fingerprint: str) -> ExchangedToken | None:
        cached = self._cache.get(account_id)
        if cached and cached[0] == fingerprint and self._usable(cached[1]):
            return cached[1]
        return None

    async def _exchange(self, api_key: str) -> ExchangedToken:
        for attempt in range(ATTEMPTS):
            try:
                return await self._once(api_key)
            except ExchangeError as exc:
                if exc.reason != UNAVAILABLE or attempt == ATTEMPTS - 1:
                    raise
                await asyncio.sleep(self._retry_delay_s)
        raise ExchangeError(UNAVAILABLE)  # pragma: no cover

    async def _once(self, api_key: str) -> ExchangedToken:
        try:
            # An injected transport (tests) must not be bypassed by proxy variables.
            async with httpx.AsyncClient(
                timeout=TIMEOUT_S,
                transport=self._transport,
                follow_redirects=False,
                trust_env=self._transport is None,
            ) as client:
                res = await client.post(
                    EXCHANGE_URL,
                    content=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {api_key}",
                    },
                )
        except httpx.HTTPError as exc:
            raise ExchangeError(UNAVAILABLE) from exc
        if res.status_code in (401, 403):
            raise ExchangeError(REJECTED)
        if res.status_code == 429 or res.status_code >= 500:
            raise ExchangeError(UNAVAILABLE)
        if res.status_code != 200:
            raise ExchangeError(REJECTED)
        try:
            body: Any = res.json()
        except ValueError as exc:
            raise ExchangeError(BAD_ANSWER) from exc
        access = body.get("accessToken") if isinstance(body, dict) else None
        expires = (
            cursor_auth.jwt_expiry(access)
            if isinstance(access, str) and access.strip()
            else None
        )
        # The refresh token in the answer is never read.
        if not isinstance(access, str) or expires is None:
            raise ExchangeError(BAD_ANSWER)
        token = ExchangedToken(access, expires)
        if not self._usable(token):
            raise ExchangeError(BAD_ANSWER)
        return token
