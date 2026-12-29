"""Lease resolver with an in-memory cache (credential-proxy spec 3.1, 3.4).

A verified lease id becomes a `LeaseGrant` only while its `account_leases` row is
active. The lookup is a database read plus an in-memory `SecretStore` read: it never
makes a network call and never holds a SQLite lock across upstream I/O. Material
that is expired (or inside the provider's margin) fails closed: refreshing is the
control plane's job, never the proxy's.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from argus_core import (
    claude_auth,
    cursor_auth,
    google_auth,
)
from argus_core.accounts import REPOSITORY_PROVIDERS, repository_provider
from argus_core.custom_accounts import PROVIDER as CUSTOM_PROVIDER
from argus_core.custom_accounts import CustomConfig
from pydantic import ValidationError

from argus_api.accounts.eligibility import LEASE_BLOCK_SQL
from argus_api.db import Database
from argus_api.events import Event, EventBus, OverflowedError
from argus_api.proxy.cursor_exchange import CursorExchanger, ExchangeError
from argus_api.proxy.scopes import ForgeTarget, ScopeSpec, hosts_for, is_fresh
from argus_api.secrets import SecretStore, ref_name
from argus_api.settings.service import MERGE_QUEUE_KEY

log = logging.getLogger(__name__)

CACHE_TTL_S = 30.0
LEASE_INACTIVE = "proxy_lease_inactive"
CREDENTIAL_UNAVAILABLE = "proxy_credential_unavailable"
CREDENTIAL_EXPIRED = "proxy_credential_expired"

# Events that end or change a lease. Only `data.lease_id` names a lease directly;
# the account and task kinds below name the account or task whose leases end.
_ACCOUNT_KINDS = frozenset(
    {
        "account.updated",
        "account.exhausted",
        "account.auth_rejected",
        "account.auth_expired",
        "account.disabled",
        "account.deleted",
        "account.credential_rotated",
        "account.credential_renewed",
    }
)
_TASK_KINDS = frozenset(
    {
        "task.run_ended",
        "task.worker_run_ended",
        "task.released",
        "task.archived",
        # The claim ended (a completed, handed-off, failed, expired, requeued or
        # cancelled task): the next resolve re-reads the lease and its task.
        "task.complete",
        "task.handoff",
        "task.fail",
        "task.expire",
        "task.requeue",
        "task.cancel",
    }
)
_INTEGRATION_KINDS = frozenset(
    {
        "integration.revoked",
        "integration.rotated",
        "integration.deleted",
        "integration.updated",
    }
)


class ProxyAuthError(Exception):
    """A request the proxy refuses before any upstream call: `401 <code>`."""

    status = 401

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class UpstreamCredential:
    """Real upstream material. `value` never reaches a log or a repr."""

    kind: Literal["api_key", "bearer"]
    value: str = field(repr=False)
    expires_at: datetime | None = None
    username: str | None = field(default=None, repr=False)  # forge Basic auth


@dataclass(frozen=True)
class LeaseGrant:
    agent_id: str
    task_id: str | None
    lease_id: str
    account_id: str
    role: str
    provider: str
    scope: ScopeSpec
    credential: UpstreamCredential = field(repr=False)

    @property
    def hosts(self) -> frozenset[str]:
        return hosts_for(self.scope)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _expiry(raw: Any) -> datetime | None:
    try:
        return google_auth.parse_expiry(raw) if raw is not None else None
    except google_auth.GoogleAuthError:
        return None


def extract(
    provider: str, doc: dict[str, Any]
) -> tuple[UpstreamCredential, str | None] | None:
    """The injectable token of a stored credential document and its auth mode
    (`ScopeSpec.auth_mode`), or None when the document holds nothing the proxy may
    inject. Refresh tokens are never read."""
    if provider == "anthropic":
        if token := _text(doc.get("api_key")):
            return UpstreamCredential("api_key", token), "api_key"
        if token := _text(doc.get("oauth_token")):
            return UpstreamCredential("bearer", token), "oauth_token"
        oauth = doc.get("claudeAiOauth")
        if isinstance(oauth, dict) and (token := _text(oauth.get("accessToken"))):
            expires = claude_auth.stored_expiry(doc)
            return UpstreamCredential("bearer", token, expires), "claude_ai_oauth"
    elif provider == "openai":
        if doc.get("auth_mode") == "apikey" and (
            token := _text(doc.get("OPENAI_API_KEY"))
        ):
            return UpstreamCredential("api_key", token), "apikey"
        tokens = doc.get("tokens")
        if isinstance(tokens, dict) and (token := _text(tokens.get("access_token"))):
            return (
                UpstreamCredential("bearer", token, cursor_auth.jwt_expiry(token)),
                "chatgpt",
            )
    elif provider == CUSTOM_PROVIDER:
        if token := _text(doc.get("api_key")):
            return UpstreamCredential("bearer", token), "api_key"
    elif provider == "cursor":
        # An `api_key` account is exchanged in `LeaseResolver._load` (a network
        # call); this function only reads material that needs none.
        if token := _text(doc.get("accessToken")):
            return UpstreamCredential(
                "bearer", token, cursor_auth.jwt_expiry(token)
            ), "oauth"
    elif provider == "google":
        if token := _text(doc.get("api_key")):
            return UpstreamCredential("api_key", token), "api_key"
        try:
            fields = google_auth.extract_oauth_fields(doc)
        except google_auth.GoogleAuthError:
            return None
        if token := _text(fields.get("access_token")):
            return (
                UpstreamCredential("bearer", token, _expiry(fields.get("expiry"))),
                "oauth",
            )
    elif provider == "muse":
        if token := _text(doc.get("api_key")):
            return UpstreamCredential("api_key", token), "api_key"
        native = (doc.get("providers") or {}).get("meta") if "providers" in doc else {}
        token = _text(doc.get("oauth_token")) or (
            _text(native.get("access_token")) if isinstance(native, dict) else None
        )
        if token:
            return UpstreamCredential("bearer", token), "oauth_token"
    return None


@dataclass
class _Entry:
    grant: LeaseGrant
    until: float


class LeaseResolver:
    def __init__(
        self,
        db: Database,
        secrets: SecretStore,
        *,
        ttl_s: float = CACHE_TTL_S,
        monotonic: Callable[[], float] = time.monotonic,
        exchanger: CursorExchanger | None = None,
    ) -> None:
        self._db = db
        self._secrets = secrets
        self._ttl_s = ttl_s
        self._monotonic = monotonic
        self._cache: dict[str, _Entry] = {}
        self._exchanger = CursorExchanger() if exchanger is None else exchanger

    def __len__(self) -> int:
        return len(self._cache)

    def evict(self, lease_id: str) -> None:
        self._cache.pop(lease_id, None)

    def evict_all(self) -> None:
        self._cache.clear()

    def evict_where(self, **match: str) -> None:
        """Drop every entry whose grant has all the given attributes."""
        for lease_id, entry in list(self._cache.items()):
            if all(getattr(entry.grant, k) == v for k, v in match.items()):
                del self._cache[lease_id]

    def apply_event(self, event: Event) -> None:
        """Evict what a lease-ending event touches (published after the commit)."""
        if event.kind == "settings.changed":
            if event.data.get("key") == MERGE_QUEUE_KEY:
                self.evict_where(role="repository")
            return
        lease_id = event.data.get("lease_id")
        if isinstance(lease_id, str):
            self.evict(lease_id)
        if event.kind in _ACCOUNT_KINDS or event.kind in _INTEGRATION_KINDS:
            self.evict_where(account_id=event.subject_id)
            self._exchanger.evict(event.subject_id)
        elif event.kind in _TASK_KINDS:
            self.evict_where(task_id=event.subject_id)
        agent_id = event.data.get("agent_id")
        if event.kind in _ACCOUNT_KINDS and isinstance(agent_id, str):
            self.evict_where(agent_id=agent_id, account_id=event.subject_id)

    async def watch(self, bus: EventBus | None = None) -> None:
        """Evict on bus events until cancelled. A subscriber that fell behind
        re-reads state: the whole cache goes."""
        bus = bus or self._db.bus
        while True:
            with bus.subscribe() as sub:
                try:
                    while True:
                        self.apply_event(await sub.next_matching(lambda _e: True))
                except OverflowedError:
                    log.warning("proxy lease watcher overflowed; cache cleared")
                    self._cache.clear()

    async def resolve(
        self, lease_id: str, *, now: datetime | None = None
    ) -> LeaseGrant:
        """The grant of an active lease, or `ProxyAuthError`."""
        now = now or datetime.now(UTC)
        entry = self._cache.get(lease_id)
        if entry is not None and entry.until <= self._monotonic():
            del self._cache[lease_id]
            entry = None
        grant = entry.grant if entry else await self._load(lease_id)
        if not self._fresh(grant, now) and grant.provider == cursor_auth.PROVIDER:
            # An exchanged token inside the margin is exchanged again; an imported
            # login re-reads the same expired material and is refused below.
            self.evict(lease_id)
            entry = None
            grant = await self._load(lease_id)
        if not self._fresh(grant, now):
            self.evict(lease_id)
            raise ProxyAuthError(CREDENTIAL_EXPIRED)
        if entry is None:
            self._cache[lease_id] = _Entry(grant, self._monotonic() + self._ttl_s)
        return grant

    @staticmethod
    def _fresh(grant: LeaseGrant, now: datetime) -> bool:
        return is_fresh(
            grant.provider,
            grant.credential.expires_at,
            now,
            auth_mode=grant.scope.auth_mode,
        )

    async def active_lease_ids(self, agent_id: str) -> list[str]:
        """The ids of the agent's active proxy leases, read from the database every
        time so a released lease drops out at once, whatever the cache holds."""
        async with self._db.read() as conn:
            async with conn.execute(
                "SELECT id FROM account_leases WHERE agent_id = ?"
                " AND proxy = 1 AND released_at IS NULL ORDER BY leased_at, id",
                (agent_id,),
            ) as cur:
                ids = [row["id"] async for row in cur]
            async with conn.execute(
                "SELECT id FROM repository_leases WHERE agent_id = ?"
                " AND released_at IS NULL ORDER BY leased_at, id",
                (agent_id,),
            ) as cur:
                ids.extend([row["id"] async for row in cur])
        return ids

    async def _load(self, lease_id: str) -> LeaseGrant:
        async with self._db.read() as conn:
            async with conn.execute(
                "SELECT l.agent_id, l.account_id, l.role, a.provider, a.secret_ref,"  # noqa: S608
                " a.state, a.config FROM account_leases l"
                " JOIN accounts a ON a.id = l.account_id"
                " WHERE l.id = ? AND l.proxy = 1 AND l.released_at IS NULL"
                f" AND {LEASE_BLOCK_SQL} IS NULL",
                (lease_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return await self._load_repository_lease(conn, lease_id)
            if row["state"] == "disabled":
                raise ProxyAuthError(LEASE_INACTIVE)
            async with conn.execute(
                "SELECT id FROM tasks WHERE assignee_agent_id = ? AND state = 'claimed'",
                (row["agent_id"],),
            ) as cur:
                claim = await cur.fetchone()
        provider = row["provider"]
        if provider in REPOSITORY_PROVIDERS:
            # Forge accounts moved to `integrations` (`repository_leases`).
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE)
        name = ref_name(row["secret_ref"])
        doc = self._secrets.get(name) if name else None
        found = extract(provider, doc) if doc else None
        if found is None and provider == cursor_auth.PROVIDER and doc:
            found = await self._exchange_cursor(row["account_id"], doc)
        if found is None:
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE)
        credential, auth_mode = found
        base_url = None
        if provider == CUSTOM_PROVIDER and row["config"]:
            try:
                base_url = CustomConfig.model_validate(
                    json.loads(row["config"])
                ).base_url
            except (ValueError, ValidationError) as exc:
                raise ProxyAuthError(CREDENTIAL_UNAVAILABLE) from exc
        return LeaseGrant(
            agent_id=row["agent_id"],
            task_id=claim["id"] if claim else None,
            lease_id=lease_id,
            account_id=row["account_id"],
            role=row["role"],
            provider=provider,
            scope=ScopeSpec(
                role=row["role"],
                provider=provider,
                auth_mode=auth_mode,
                base_url=base_url,
            ),
            credential=credential,
        )

    async def _exchange_cursor(
        self, account_id: str, doc: dict[str, Any]
    ) -> tuple[UpstreamCredential, str] | None:
        api_key = _text(doc.get("api_key"))
        if api_key is None:
            return None
        try:
            token = await self._exchanger.token_for(account_id, api_key)
        except ExchangeError as exc:
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE) from exc
        return UpstreamCredential("bearer", token.value, token.expires_at), "oauth"

    async def _load_repository_lease(self, conn: Any, lease_id: str) -> LeaseGrant:
        async with conn.execute(
            "SELECT l.agent_id, l.task_id, l.attempt, l.integration_id,"
            " i.project AS integration_project, i.kind, i.config, i.access,"
            " i.secret_ref, i.secret_version, i.state AS integration_state,"
            " i.validation, i.expires_at,"
            " t.project AS task_project, t.state AS task_state,"
            " t.assignee_agent_id, t.attempt AS task_attempt,"
            " t.required_capabilities,"
            " p.repository_url"
            " FROM repository_leases l"
            " JOIN integrations i ON i.id = l.integration_id"
            " JOIN tasks t ON t.id = l.task_id"
            " JOIN projects p ON p.slug = t.project"
            " WHERE l.id = ? AND l.released_at IS NULL",
            (lease_id,),
        ) as cur:
            row = await cur.fetchone()
        if (
            row is None
            or row["integration_state"] != "active"
            or row["kind"] != "forge"
            or row["integration_project"] != row["task_project"]
            or row["task_state"] != "claimed"
            or row["assignee_agent_id"] != row["agent_id"]
            or row["task_attempt"] != row["attempt"]
        ):
            raise ProxyAuthError(LEASE_INACTIVE)
        if row["validation"] == "failed":
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE)
        caps = json.loads(row["required_capabilities"])
        if "repository:write" in caps and row["access"] != "read_write":
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE)
        from argus_api.merge_queue import landing_bases
        from argus_api.tasks.delivery import parse_repository

        parsed = parse_repository(row["repository_url"] or "")
        if parsed is None:
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE)
        host, owner, repo = parsed
        try:
            config = json.loads(row["config"]) if row["config"] else {}
        except ValueError as exc:
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE) from exc
        if (
            not isinstance(config, dict)
            or str(config.get("host") or "").lower() != host
        ):
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE)
        name = ref_name(row["secret_ref"]) if row["secret_ref"] else None
        stored = self._secrets.get(name) if name else None
        token = _text(stored.get("token")) if stored else None
        if stored is None or token is None:
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE)
        if stored.get("version") not in (None, row["secret_version"]):
            raise ProxyAuthError(CREDENTIAL_UNAVAILABLE)
        username = _text(config.get("username"))
        provider = repository_provider(host)
        return LeaseGrant(
            agent_id=row["agent_id"],
            task_id=row["task_id"],
            lease_id=lease_id,
            account_id=row["integration_id"],
            role="repository",
            provider=provider,
            scope=ScopeSpec(
                role="repository",
                provider=provider,
                forge=ForgeTarget(
                    provider,
                    host,
                    owner,
                    repo,
                    guarded=await landing_bases(conn, parsed),
                ),
            ),
            credential=UpstreamCredential(
                "bearer",
                token,
                _expiry(row["expires_at"]),
                username=username,
            ),
        )
