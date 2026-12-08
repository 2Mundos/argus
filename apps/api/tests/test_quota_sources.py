"""Quota from Claude's OAuth usage and OpenRouter's key, and the diagnostics for
accounts with no readable source (docs/specs/account-usage.spec.md 3.3).

The provider bodies are sanitized stand-ins in the documented shapes, served
through an in-process transport. None is a capture of a live response."""

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2 as httpx
import pytest
from api_support import FakeClock
from argus_api.accounts import quota_probe, quota_readers
from argus_api.accounts import service as accounts
from argus_api.accounts.eligibility import engine_pool
from argus_api.accounts.quota_probe import QuotaProber
from argus_api.config import Settings
from argus_api.db import Database
from argus_api.events import record
from argus_api.main import app
from argus_api.ops import LoopStats
from argus_api.secrets import MemorySecretStore
from argus_api.tasks.engine import _restriction_met, engine_capacity
from argus_core.accounts import AccountCreate
from fastapi.testclient import TestClient

TOKEN = "sk-ant-oat01-FAKEFAKEFAKEFAKEFAKE"
OR_KEY = "sk-or-v1-FAKEKEYFAKEKEY"
ADMIN_TOKEN = "q" * 40
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
OR_CONFIG = {
    "base_url": "https://openrouter.ai/api/v1",
    "label": "openrouter",
    "engine": {"model": "anthropic/claude-sonnet-4"},
}

# Flat shape: `utilization` is the percent USED. One window is zero, one is full,
# one is absent (null): none of them may become another.
CLAUDE_FLAT = {
    "five_hour": {"utilization": 0.0, "resets_at": "2026-10-23T15:00:00.000000+00:00"},
    "seven_day": {"utilization": 100, "resets_at": "2026-10-28T09:00:00+00:00"},
    "seven_day_opus": None,
    "seven_day_sonnet": {"utilization": 42.5, "resets_at": None},
}
CLAUDE_LIMITS = {
    "five_hour": None,
    "limits": [
        {"kind": "session", "percent": 12, "resets_at": "2026-10-23T15:00:00Z"},
        {"kind": "weekly_all", "percent": 64, "resets_at": "2026-10-28T09:00:00Z"},
        {
            "kind": "weekly_scoped",
            "percent": 30,
            "resets_at": "2026-10-28T09:00:00Z",
            "scope": {"model": {"display_name": "Opus 4"}},
        },
    ],
}
OR_CAPPED = {
    "data": {
        "label": "sk-or-v1-abc...xyz",
        "limit": 20.0,
        "limit_remaining": 0,
        "limit_reset": "monthly",
        "usage": 20.0,
        "is_free_tier": False,
    }
}
OR_UNCAPPED = {
    "data": {
        "limit": None,
        "limit_remaining": None,
        "usage": 3.25,
        "is_free_tier": False,
    }
}


class Provider:
    """Answers GETs by script and records the requests."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.body: object = CLAUDE_FLAT
        self.headers: dict[str, str] = {}
        self.error: Exception | None = None
        self.routes: dict[str, tuple[int, object]] = {}  # path -> (status, body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error:
            raise self.error
        if request.url.path in self.routes:
            status, body = self.routes[request.url.path]
            if isinstance(body, bytes):
                return httpx.Response(status, content=body)
            return httpx.Response(status, json=body)
        return httpx.Response(self.status, json=self.body, headers=self.headers)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


@pytest.fixture
def provider() -> Provider:
    return Provider()


@pytest.fixture
def store() -> MemorySecretStore:
    return MemorySecretStore()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def db(tmp_path: Path, clock: FakeClock):
    database = await Database.open(tmp_path / "argus.db", readers=2, clock=clock)
    yield database
    await database.close()


def prober(db, store, tmp_path, provider, clock) -> QuotaProber:
    return QuotaProber(
        db,
        store,
        Settings(data_dir=tmp_path),
        now=lambda: clock.now,
        transport=provider.transport,
    )


async def add(db, store, name, provider, credential, kind, config=None) -> str:
    await store.put(name, credential)
    async with db.write() as tx:
        account = await accounts.create_account(
            tx,
            name,
            AccountCreate(
                name=name,
                provider=provider,
                kind=kind,
                secret_ref=f"sops:{name}",
                config=config,
            ),
            f"sops:{name}",
            "admin:test",
            store,
        )
    return account.id


def cursor_login(expires_in=timedelta(hours=2)) -> dict:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    exp = int((datetime.now(UTC) + expires_in).timestamp())
    return {
        "accessToken": f"{part({'alg': 'none'})}.{part({'exp': exp})}.sig",
        "refreshToken": "cursor-refresh-FAKE",
    }


DASH = "/aiserver.v1.DashboardService/"
# Connect JSON in the shapes the dashboard answers with (sanitized; int64 as strings).
CURSOR_EMPTY_BALANCE: dict = {}
CURSOR_STATUS_NO_GRANT = {
    "usageLimitPolicyStatus": {
        "canConfigureSpendLimit": True,
        "canAdjustOnDemand": True,
        "recommendedOnDemandLimitCents": "5000",
        "onDemandMinCents": "0",
        "onDemandMaxCents": "100000",
        "creditRequestButtonHidden": False,
    }
}
CURSOR_PLAN = {
    "planInfo": {
        "planName": "Pro",
        "price": "$20/mo",
        "billingCycleEnd": "1793000000000",
        "planOwner": "individual",
        "includedUsagePeriod": "monthly",
    },
    "nextUpgrade": {},
}
CURSOR_STATUS_GRANTS = {
    "resetAtMs": "1793000000000",
    "activeGrants": [
        {"remainingCents": "0", "totalCents": "2000", "expiresAtMs": "1793000000000"},
        {"remainingCents": "350", "totalCents": "500", "expiresAtMs": "1794000000000"},
    ],
}


def cursor_routes(provider: Provider, balance=None, status=None, plan=None) -> None:
    provider.routes = {
        DASH + "GetCreditGrantsBalance": (
            200,
            CURSOR_EMPTY_BALANCE if balance is None else balance,
        ),
        DASH + "GetUsageLimitStatusAndActiveGrants": (
            200,
            CURSOR_STATUS_NO_GRANT if status is None else status,
        ),
        DASH + "GetPlanInfo": (200, CURSOR_PLAN if plan is None else plan),
    }


def full_login(expires_in=timedelta(hours=2)) -> dict:
    when = datetime.now(UTC) + expires_in
    return {
        "claudeAiOauth": {
            "accessToken": TOKEN,
            "refreshToken": "sk-ant-ort01-FAKE",
            "expiresAt": int(when.timestamp() * 1000),
            "scopes": ["user:inference", "user:profile"],
        }
    }


async def account_of(db, clock, account_id):
    async with db.read() as conn:
        return await accounts.get_account(conn, account_id, clock.now)


# -- parsing --------------------------------------------------------------------------


def test_claude_flat_windows_read_percent_used_and_keep_zero_and_full() -> None:
    got = {r.window: r for r in quota_readers.claude_windows(CLAUDE_FLAT)}
    assert set(got) == {"300m", "10080m", "weekly_sonnet"}  # the null window is absent
    assert got["300m"].used_percent == 0.0  # zero stays zero
    assert got["10080m"].used_percent == 100.0  # full stays full: no inversion
    assert got["300m"].resets_at == datetime(2026, 10, 23, 15, tzinfo=UTC)
    assert got["weekly_sonnet"].resets_at is None


def test_claude_structured_limits_are_read_when_the_flat_keys_are_null() -> None:
    got = {
        r.window: r.used_percent for r in quota_readers.claude_windows(CLAUDE_LIMITS)
    }
    assert got == {"session": 12.0, "10080m": 64.0, "weekly_opus_4": 30.0}


@pytest.mark.parametrize("body", [None, [], {}, {"five_hour": {"utilization": "x"}}])
def test_claude_unreadable_bodies_give_no_windows(body) -> None:
    assert quota_readers.claude_windows(body) == []


def test_openrouter_credit_keeps_zero_remaining_and_uncapped_keys_apart() -> None:
    capped = quota_readers.openrouter_credit(OR_CAPPED)
    assert (capped.limit, capped.remaining, capped.used) == (20.0, 0.0, 20.0)
    assert capped.limit_reset == "monthly"
    free = quota_readers.openrouter_credit(OR_UNCAPPED)
    assert (free.limit, free.remaining, free.used) == (None, None, 3.25)
    broken = {"data": {"limit": 5, "usage": 1}}  # capped, remaining not stated
    with pytest.raises(quota_readers.ReadError) as err:
        quota_readers.openrouter_credit(broken)
    assert err.value.code == "bad_response"


# -- Claude ---------------------------------------------------------------------------


async def test_claude_login_is_read_with_its_own_token_and_stored(
    db, store, tmp_path, provider, clock, caplog
) -> None:
    c = await add(db, store, "cl", "anthropic", full_login(), "subscription")
    other = await add(db, store, "cl2", "anthropic", full_login(), "subscription")
    p = prober(db, store, tmp_path, provider, clock)
    with caplog.at_level(logging.DEBUG):
        result = await p.refresh(c)
    assert result.status == "updated" and result.code is None
    (req,) = provider.requests
    assert str(req.url) == "https://api.anthropic.com/api/oauth/usage"
    assert req.method == "GET"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert req.headers["anthropic-beta"] == "oauth-2025-04-20"
    assert TOKEN not in caplog.text
    assert [(q.window, q.used_percent, q.source) for q in result.quota] == [
        ("300m", 0.0, "polled"),
        ("10080m", 100.0, "polled"),
        ("weekly_sonnet", 42.5, "polled"),
    ]
    status = result.quota_status
    assert (status.state, status.collector) == ("known", "claude_oauth_usage")
    assert (await account_of(db, clock, other)).quota == []  # nothing is shared


@pytest.mark.parametrize(
    ("status", "headers", "code"),
    [
        (401, {}, "credential_rejected"),
        (403, {}, "oauth_scope_missing"),
        (429, {"retry-after": "30"}, "provider_rate_limited"),
        (503, {}, "fetch_failed"),
    ],
)
async def test_claude_failures_are_distinct_and_keep_the_last_good_figures(
    db, store, tmp_path, provider, clock, status, headers, code
) -> None:
    c = await add(db, store, "cl", "anthropic", full_login(), "subscription")
    p = prober(db, store, tmp_path, provider, clock)
    assert (await p.refresh(c)).status == "updated"
    clock.advance(10 * 60)  # past the per-account floor
    p._last.clear()
    provider.status, provider.headers, provider.body = status, headers, {}
    result = await p.refresh(c)
    assert (result.status, result.code) == ("failed", code)
    assert len(result.quota) == 3  # last known good figures are still there
    account = await account_of(db, clock, c)
    assert account.quota_status.state == "known"  # still fresh, not zeroed
    assert account.quota_status.last_probe.code == code
    clock.advance(2 * 3600)  # and stale once they age, never erased
    aged = (await account_of(db, clock, c)).quota_status
    # A scope gap is its own state, never "stale".
    assert aged.state == ("unknown" if code == "oauth_scope_missing" else "stale")
    assert aged.reason == ("oauth_scope_missing" if aged.state == "unknown" else None)


async def test_a_network_error_is_a_fetch_failure_without_its_text(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "cl", "anthropic", full_login(), "subscription")
    provider.error = httpx.ConnectError(f"boom {TOKEN}")
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.status, result.code) == ("failed", "fetch_failed")
    assert TOKEN not in (result.reason or "")
    assert result.quota_status.reason == "fetch_failed"


async def test_setup_token_scope_gap_is_named(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "cl", "anthropic", {"oauth_token": TOKEN}, "subscription")
    provider.status = 403
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert result.code == "oauth_scope_missing"
    assert "setup-token" in (result.reason or "")
    assert result.quota_status.reason == "oauth_scope_missing"


async def test_expired_login_and_api_key_make_no_request(
    db, store, tmp_path, provider, clock
) -> None:
    expired = await add(db, store, "old", "anthropic", full_login(), "subscription")
    doc = full_login()
    # check-tests: allow elapsed-time — an expiry the prober checks against the real clock
    an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    doc["claudeAiOauth"]["expiresAt"] = int(an_hour_ago.timestamp() * 1000)
    await store.put("old", doc)
    key = await add(
        db, store, "key", "anthropic", {"api_key": "sk-ant-api03-FAKE"}, "api_key"
    )
    p = prober(db, store, tmp_path, provider, clock)
    assert (await p.probe(expired)).code == "credential_expired"
    assert (await p.probe(key)).code == "api_key_account"
    assert provider.requests == []
    assert (await account_of(db, clock, key)).quota_status.reason == "api_key_account"


async def test_a_missing_credential_is_reported_not_raised(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "gone", "anthropic", full_login(), "subscription")
    del store._data["gone"]
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.status, result.code) == ("skipped", "credential_missing")
    assert provider.requests == []


# -- OpenRouter -----------------------------------------------------------------------


async def test_openrouter_key_credit_is_stored_as_credit_not_a_window(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "or", "custom", {"api_key": OR_KEY}, "api_key", OR_CONFIG)
    provider.body = OR_CAPPED
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    (req,) = provider.requests
    assert str(req.url) == "https://openrouter.ai/api/v1/key"
    assert req.headers["authorization"] == f"Bearer {OR_KEY}"
    assert result.quota == []  # no invented token window
    credit = result.credit
    assert (credit.unit, credit.limit, credit.remaining, credit.used) == (
        "usd",
        20.0,
        0.0,  # zero remaining is a measurement
        20.0,
    )
    assert credit.collector == "openrouter_key"
    account = await account_of(db, clock, c)
    assert (account.quota_status.state, account.credit.remaining) == ("known", 0.0)
    assert account.usage_total.cost_usd == 0  # reported spend is a different thing


async def test_uncapped_key_has_a_null_remaining_not_zero(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "or", "custom", {"api_key": OR_KEY}, "api_key", OR_CONFIG)
    provider.body = OR_UNCAPPED
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.credit.limit, result.credit.remaining, result.credit.used) == (
        None,
        None,
        3.25,
    )


async def test_openrouter_failure_keeps_the_last_credit(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "or", "custom", {"api_key": OR_KEY}, "api_key", OR_CONFIG)
    p = prober(db, store, tmp_path, provider, clock)
    provider.body = OR_CAPPED
    await p.refresh(c)
    p._last.clear()
    provider.status = 401
    result = await p.refresh(c)
    assert (result.status, result.code) == ("failed", "credential_rejected")
    assert result.credit.limit == 20.0


# -- accounts with no readable source -------------------------------------------------


async def test_accounts_without_a_source_say_which_kind_of_absence(
    db, store, tmp_path, provider, clock
) -> None:
    cursor = await add(db, store, "cu", "cursor", {"api_key": "k"}, "api_key")
    other_config = OR_CONFIG | {"label": "acme", "base_url": "https://llm.acme.test/v1"}
    acme = await add(
        db, store, "ac", "custom", {"api_key": "k"}, "api_key", other_config
    )
    p = prober(db, store, tmp_path, provider, clock)
    expected = {
        cursor: "no_admin_key",
        acme: "no_provider_source",
    }
    for account_id, code in expected.items():
        before = await account_of(db, clock, account_id)
        assert (before.quota_status.state, before.quota_status.reason) == (
            "unknown",
            code,
        )
        assert (await p.probe(account_id)).code == code
        assert (await account_of(db, clock, account_id)).quota == []
    assert provider.requests == []


# -- triggers -------------------------------------------------------------------------


async def test_sweep_queues_claude_and_openrouter_but_not_unreadable_accounts(
    db, store, tmp_path, provider, clock
) -> None:
    cl = await add(db, store, "cl", "anthropic", full_login(), "subscription")
    orr = await add(
        db, store, "or", "custom", {"api_key": OR_KEY}, "api_key", OR_CONFIG
    )
    await add(db, store, "cu", "cursor", {"api_key": "k"}, "api_key")
    login = await add(db, store, "cul", "cursor", cursor_login(), "subscription")
    await add(db, store, "key", "anthropic", {"api_key": "sk-ant-api03-F"}, "api_key")
    p = prober(db, store, tmp_path, provider, clock)
    assert sorted(await p.sweep()) == sorted([cl, orr, login])
    assert sorted(await p.sweep()) == []  # already queued: no duplicates


async def test_exhaustion_report_queues_a_claude_account_but_not_an_api_key(
    db, store, tmp_path, provider, clock
) -> None:
    from argus_api.events import Event

    cl = await add(db, store, "cl", "anthropic", full_login(), "subscription")
    key = await add(
        db, store, "key", "anthropic", {"api_key": "sk-ant-api03-F"}, "api_key"
    )
    p = prober(db, store, tmp_path, provider, clock)
    for account_id, expected in ((cl, [cl]), (key, [])):
        event = Event(
            1, clock.now, "agent:a", "account", account_id, "account.exhausted", {}
        )
        assert await p._stale_accounts(event) == expected


# -- REST and MCP ---------------------------------------------------------------------


@pytest.fixture
def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app) as c:
        secrets = MemorySecretStore()
        app.state.secrets = secrets
        app.state.quota._secrets = secrets
        app.state.quota._transport = provider.transport
        app.state.quota.request = lambda _id: None  # no background read races a test
        yield c


def create(client, name, provider_name, credential, **extra):
    body = {"name": name, "provider": provider_name, "credential": credential, **extra}
    res = client.post("/api/accounts", json=body, headers=ADMIN)
    assert res.status_code == 201, res.text
    return res.json()


def test_creating_an_account_queues_its_first_reading(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued: list[str] = []
    monkeypatch.setattr(app.state.quota, "request", queued.append)
    made = create(client, "or", "custom", {"api_key": OR_KEY}, config=OR_CONFIG)
    assert queued == [made["id"]]
    unreadable = create(client, "cu", "cursor", {"api_key": "k"})
    assert unreadable["quota_status"]["reason"] == "no_admin_key"
    local = create(client, "lo", "local", {"base_url": "http://127.0.0.1:8080"})
    assert local["quota_status"]["reason"] == "local_no_quota"


def test_refresh_over_rest_returns_the_outcome_and_the_stored_figures(
    client: TestClient, provider: Provider
) -> None:
    made = create(client, "or", "custom", {"api_key": OR_KEY}, config=OR_CONFIG)
    provider.body = OR_CAPPED
    res = client.post(f"/api/accounts/{made['id']}/quota/refresh", headers=ADMIN)
    assert res.status_code == 200
    body = res.json()
    assert (body["status"], body["code"]) == ("updated", None)
    assert body["credit"]["remaining"] == 0.0
    assert body["quota_status"]["state"] == "known"
    got = client.get(f"/api/accounts/{made['id']}", headers=ADMIN).json()
    assert got["credit"]["limit"] == 20.0 and got["credit"]["unit"] == "usd"
    assert OR_KEY not in json.dumps(got) + json.dumps(body)
    again = client.post(f"/api/accounts/{made['id']}/quota/refresh", headers=ADMIN)
    assert again.json()["status"] == "rate_limited"
    assert again.json()["credit"]["remaining"] == 0.0  # still the stored one


def test_refresh_of_an_unreadable_account_is_skipped_with_its_reason(
    client: TestClient,
) -> None:
    made = create(client, "cu", "cursor", {"api_key": "k"})
    assert made["kind"] == "api_key"
    body = client.post(
        f"/api/accounts/{made['id']}/quota/refresh", headers=ADMIN
    ).json()
    assert (body["status"], body["code"]) == ("skipped", "no_admin_key")
    assert body["quota"] == [] and body["credit"] is None
    assert body["quota_status"]["state"] == "unknown"


def test_refresh_needs_a_manager(client: TestClient) -> None:
    made = create(client, "cu", "cursor", {"api_key": "k"})
    url = f"/api/accounts/{made['id']}/quota/refresh"
    assert client.post(url).status_code == 401


def _mcp(client: TestClient, name: str, **arguments):
    res = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers={
            **ADMIN,
            "Accept": "application/json, text/event-stream",
            "Host": "127.0.0.1",
        },
    )
    assert res.status_code == 200, res.text
    return json.loads(res.json()["result"]["content"][0]["text"])


def test_mcp_lists_quota_and_refreshes_like_rest(
    client: TestClient, provider: Provider
) -> None:
    made = create(client, "or", "custom", {"api_key": OR_KEY}, config=OR_CONFIG)
    provider.body = OR_CAPPED
    refreshed = _mcp(client, "refresh_account_quota", account_id=made["id"])
    assert (refreshed["status"], refreshed["credit"]["remaining"]) == ("updated", 0.0)
    listed = _mcp(client, "list_accounts")["accounts"]
    (row,) = [a for a in listed if a["id"] == made["id"]]
    assert row["credit"]["limit"] == 20.0
    assert row["quota_status"]["state"] == "known"


def test_module_constants_bound_the_loop() -> None:
    # bounded: one 15 s read per account, at most 10 queued per sweep, 5 min floor
    assert quota_probe.PROBE_TIMEOUT_S == 15.0
    assert quota_probe.SWEEP_CAP == 10 and quota_probe.MIN_INTERVAL_S == 300.0
    assert quota_readers.TIMEOUT_S == 15.0


# -- Claude: what the live response carries ------------------------------------------

CLAUDE_LIVE = {
    "five_hour": {
        "utilization": "37.5",  # a numeric string
        "resets_at": "2026-10-23T15:00:00Z",
        "limit_dollars": None,
        "used_dollars": None,
        "remaining_dollars": None,
        "locked_reason": None,
    },
    "seven_day": {
        "utilization": 0,
        "resets_at": "2026-10-28T09:00:00Z",
        "locked_reason": "usage_limit_reached",  # locked is not 0% used
    },
    "limits": [
        {
            "kind": "session",
            "percent": 37.5,
            "resets_at": "2026-10-23T15:00:00Z",
            "scope": None,
            "severity": "warning",
            "group": "plan",
            "is_active": True,
        },
        {
            "kind": "weekly_all",
            "percent": 0,
            "resets_at": None,
            "severity": "ok",
            "is_active": True,
        },
        {
            "kind": "weekly_scoped",
            "percent": 80,
            "resets_at": None,
            "severity": "ok",
            "scope": {"model": {"display_name": "Opus 4"}},
            "is_active": False,
        },
    ],
    "extra_usage": {"is_enabled": False},
    "spend": {"used": 1},
    "seven_day_breakdown": {},
}


def test_claude_numeric_strings_and_locked_windows_are_not_misread() -> None:
    got = quota_readers.claude_usage(CLAUDE_LIVE)
    assert [(r.window, r.used_percent) for r in got.windows] == [("300m", 37.5)]
    # the weekly window is locked: absent from the windows, named, never 0% used
    assert got.locked == ["10080m"]


def test_claude_limits_skip_inactive_entries_and_duplicates_of_flat_keys() -> None:
    body = {
        "five_hour": {"utilization": "10"},
        "limits": [
            {
                "kind": "session",
                "percent": 99,
                "is_active": True,
            },  # same window as flat
            {"kind": "weekly_all", "percent": "25", "is_active": True},
            {"kind": "weekly_scoped", "percent": 80, "is_active": False},
        ],
    }
    got = {r.window: r.used_percent for r in quota_readers.claude_usage(body).windows}
    assert got == {"300m": 10.0, "10080m": 25.0}


async def test_a_fully_locked_response_is_a_named_outcome_not_zero(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "cl", "anthropic", full_login(), "subscription")
    provider.body = {"five_hour": {"utilization": 0, "locked_reason": "x"}}
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.status, result.code, result.quota) == ("failed", "window_locked", [])


async def test_a_locked_window_beside_a_readable_one_is_noted(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "cl", "anthropic", full_login(), "subscription")
    provider.body = CLAUDE_LIVE
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert result.status == "updated"
    assert [q.window for q in result.quota] == ["300m"]
    account = await account_of(db, clock, c)
    assert "10080m" in (account.quota_status.last_probe.reason or "")


# -- Cursor (an imported login) -------------------------------------------------------


def test_cursor_empty_and_string_cents_never_become_zero() -> None:
    none = quota_readers.cursor_reading({}, CURSOR_STATUS_NO_GRANT, {})
    assert none.credit is None  # {} and limits-only: nothing numeric to show
    grants = quota_readers.cursor_reading({}, CURSOR_STATUS_GRANTS, CURSOR_PLAN)
    c = grants.credit
    assert (c.limit, c.remaining, c.used) == (25.0, 3.5, 21.5)  # "2000"+"500" cents
    assert c.resets_at == datetime.fromtimestamp(1793000000, UTC)
    balance = quota_readers.cursor_reading(
        {"totalCents": "1000", "usedCents": "1000"}, {}, {}
    )
    assert (balance.credit.limit, balance.credit.remaining) == (10.0, 0.0)  # real zero
    partial = quota_readers.cursor_reading(
        {}, {"activeGrants": [{"remainingCents": "5"}]}, {}
    )
    assert partial.credit is None  # a grant without its total is not summed
    junk = quota_readers.cursor_reading({"totalCents": "abc", "usedCents": -1}, {}, {})
    assert junk.credit is None


async def test_cursor_login_reads_credit_with_the_three_dashboard_calls(
    db, store, tmp_path, provider, clock, caplog
) -> None:
    c = await add(db, store, "cul", "cursor", cursor_login(), "subscription")
    cursor_routes(provider, status=CURSOR_STATUS_GRANTS)
    with caplog.at_level(logging.DEBUG):
        result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.status, result.code) == ("updated", None)
    assert [r.url.path for r in provider.requests] == [
        DASH + n for n in quota_readers.CURSOR_CALLS
    ]
    for r in provider.requests:
        assert r.method == "POST" and r.url.host == "api2.cursor.sh"
        assert r.headers["connect-protocol-version"] == "1"
        assert r.headers["authorization"].startswith("Bearer ")
    token = cursor_login()["accessToken"].split(".")[0]
    assert token not in caplog.text
    assert (result.credit.remaining, result.credit.collector) == (
        3.5,
        "cursor_dashboard",
    )
    assert result.quota == []  # no invented window
    assert result.quota_status.state == "known"


async def test_cursor_login_without_numbers_is_named_not_zero(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "cul", "cursor", cursor_login(), "subscription")
    cursor_routes(provider)  # {} balance, limits-only status, a plan
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.status, result.code, result.credit) == (
        "skipped",
        "no_usage_window_for_login",
        None,
    )
    assert "monthly" in result.reason and "cycle ends" in result.reason
    assert result.quota_status.reason == "no_usage_window_for_login"
    assert result.quota_status.state == "unknown"


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (401, {}, "credential_rejected"),
        (403, {}, "credential_rejected"),
        (429, {}, "provider_rate_limited"),
        (502, {}, "fetch_failed"),
        (200, b"<html>not json</html>", "bad_response"),
        (200, [], "bad_response"),
    ],
)
async def test_cursor_failures_are_distinct(
    db, store, tmp_path, provider, clock, status, body, code
) -> None:
    c = await add(db, store, "cul", "cursor", cursor_login(), "subscription")
    cursor_routes(provider)
    provider.routes[DASH + "GetPlanInfo"] = (status, body)
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.status, result.code) == ("failed", code)


async def test_cursor_api_key_and_expired_login_make_no_request(
    db, store, tmp_path, provider, clock
) -> None:
    key = await add(db, store, "ck", "cursor", {"api_key": "k"}, "api_key")
    old = await add(
        db, store, "co", "cursor", cursor_login(timedelta(hours=-1)), "subscription"
    )
    p = prober(db, store, tmp_path, provider, clock)
    got = await p.probe(key)
    assert (got.status, got.code) == ("skipped", "no_admin_key")
    assert "login" in got.reason and "Admin API" in got.reason  # the other source
    assert (await p.probe(old)).code in ("credential_invalid", "credential_expired")
    assert provider.requests == []
    status = (await account_of(db, clock, key)).quota_status
    assert status.reason == "no_admin_key"


# -- Cursor team Admin API (an admin key is a quota source, never an execution one) ---

ADMIN_KEY = "key_ADMINFAKEADMINFAKE"
SPEND = "/teams/spend"
SPEND_OK = {
    "teamMemberSpend": [
        {"spendCents": 2500, "monthlyLimitDollars": 100},
        {"spendCents": "x", "monthlyLimitDollars": 100},
    ],
    "totalPages": 1,
}


def spend(*members, pages=1) -> dict:
    return {"teamMemberSpend": list(members), "totalPages": pages}


async def with_admin_key(db, store, clock, account_id) -> None:
    await store.put(accounts.admin_secret_name(account_id), {"api_key": ADMIN_KEY})
    async with db.write() as tx:
        await accounts.set_admin_key(tx, account_id, "admin:test")


@pytest.mark.parametrize(
    ("members", "pages"),
    [
        ([{"spendCents": 2500, "monthlyLimitDollars": 100}], 1),
        (
            [
                {"spendCents": 1000, "monthlyLimitDollars": 50},
                {"spendCents": 4000, "monthlyLimitDollars": 50},
            ],
            1,
        ),
    ],
)
async def test_cursor_admin_key_fills_the_team_spend_window(
    db, store, tmp_path, provider, clock, members, pages
) -> None:
    c = await add(db, store, "ck", "cursor", {"api_key": "k"}, "api_key")
    await with_admin_key(db, store, clock, c)
    provider.routes = {SPEND: (200, spend(*members, pages=pages))}
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.status, result.code) == ("updated", None)
    window = result.quota[0]
    assert (window.window, window.source, window.observed_at) == (
        "team_spend",
        "polled",
        clock.now,
    )
    assert window.used_percent == (25.0 if len(members) == 1 else 50.0)
    status = (await account_of(db, clock, c)).quota_status
    assert (status.state, status.collector) == ("known", "cursor_admin_api")
    req = provider.requests[0]
    assert req.url.host == "api.cursor.com" and req.method == "POST"
    assert base64.b64decode(req.headers["authorization"].split()[1]) == (
        f"{ADMIN_KEY}:".encode()
    )


@pytest.mark.parametrize(
    "body",
    [
        {},
        [],
        spend(),
        spend({"spendCents": 100}),  # no stated limit
        spend({"spendCents": 100, "monthlyLimitDollars": 0}),
        spend({"spendCents": "x", "monthlyLimitDollars": 100}),
        spend({"spendCents": 100, "monthlyLimitDollars": 10}, pages=2),  # partial
        SPEND_OK,
    ],
)
async def test_cursor_admin_unknown_shape_has_no_windows_never_zero(
    db, store, tmp_path, provider, clock, body
) -> None:
    c = await add(db, store, "ck", "cursor", {"api_key": "k"}, "api_key")
    await with_admin_key(db, store, clock, c)
    provider.routes = {SPEND: (200, body)}
    result = await prober(db, store, tmp_path, provider, clock).refresh(c)
    assert (result.status, result.code) == ("skipped", "no_usage_windows")
    assert result.quota == [] and result.credit is None
    assert (await account_of(db, clock, c)).quota_status.state == "unknown"


@pytest.mark.parametrize(
    ("status", "error", "code"),
    [
        (401, None, "admin_key_rejected"),
        (403, None, "admin_key_rejected"),
        (500, None, "admin_unavailable"),
        (429, None, "admin_unavailable"),
        (200, httpx.ConnectError("down"), "admin_unavailable"),
        (200, httpx.ReadTimeout("slow"), "admin_unavailable"),
    ],
)
async def test_cursor_admin_failures_keep_figures_and_the_login_untouched(
    db, store, tmp_path, provider, clock, status, error, code
) -> None:
    c = await add(db, store, "ck", "cursor", {"api_key": "k"}, "api_key")
    await with_admin_key(db, store, clock, c)
    p = prober(db, store, tmp_path, provider, clock)
    provider.routes = {
        SPEND: (200, spend({"spendCents": 500, "monthlyLimitDollars": 10}))
    }
    assert (await p.refresh(c)).status == "updated"
    p._last.clear()
    provider.routes = {SPEND: (status, {})}
    provider.error = error
    result = await p.refresh(c)
    assert (result.status, result.code) == ("failed", code)
    assert result.quota[0].used_percent == 50.0  # the last good figure stays
    after = await account_of(db, clock, c)
    assert after.lease_block is None and after.state == "available"
    assert store.get("ck") == {"api_key": "k"}  # the execution secret
    assert store.get(accounts.admin_secret_name(c)) == {"api_key": ADMIN_KEY}
    assert ADMIN_KEY not in json.dumps(after.model_dump(mode="json"))


async def test_cursor_without_an_admin_key_is_named_and_makes_no_request(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "ck", "cursor", {"api_key": "k"}, "api_key")
    got = await prober(db, store, tmp_path, provider, clock).probe(c)
    assert (got.status, got.code) == ("skipped", "no_admin_key")
    assert provider.requests == []
    assert (await account_of(db, clock, c)).admin_key == "missing"


def test_the_admin_key_is_write_only_and_never_an_execution_credential(
    client: TestClient, provider: Provider
) -> None:
    made = create(client, "ck", "cursor", {"api_key": "exec-key"})
    assert made["admin_key"] == "missing"
    url = f"/api/accounts/{made['id']}/admin-key"
    assert client.put(url, json={"api_key": ADMIN_KEY}).status_code == 401
    assert (
        client.put(url, json={"api_key": ADMIN_KEY}, headers=ADMIN).status_code == 204
    )
    secrets = app.state.secrets
    assert secrets.get(f"cursor-admin-{made['id']}")["kind"] == "cursor_admin_key"
    got = client.get(f"/api/accounts/{made['id']}", headers=ADMIN)
    assert got.json()["admin_key"] == "present"
    assert ADMIN_KEY not in got.text and ADMIN_KEY not in str(got.json())
    provider.routes = {SPEND: (403, {})}
    body = client.post(
        f"/api/accounts/{made['id']}/quota/refresh", headers=ADMIN
    ).json()
    assert (body["status"], body["code"]) == ("failed", "admin_key_rejected")
    # The lease hands out the execution secret only.
    boot = client.post("/api/agents/bootstrap-tokens", json={}, headers=ADMIN).json()
    reg = client.post("/api/agents/register", json={"bootstrap_token": boot["token"]})
    worker = {"Authorization": f"Bearer {reg.json()['token']}"}
    client.post("/api/tasks", json={"project": "demo", "title": "t"}, headers=ADMIN)
    task = client.post("/api/tasks/claim", json={}, headers=worker).json()
    leased = client.post(
        "/api/accounts/lease",
        json={
            "runtime_providers": ["cursor"],
            "role": "executor",
            "task_id": task["id"],
            "attempt": task["attempt"],
        },
        headers=worker,
    )
    assert leased.status_code == 200, leased.text
    assert leased.json()["account_id"] == made["id"]
    assert leased.json()["credential"] == {"api_key": "exec-key"}
    assert ADMIN_KEY not in leased.text
    # Rotation touches only the execution secret.
    renew = client.put(
        f"/api/accounts/{made['id']}/credential",
        json={"credential": {"api_key": "exec-key-2"}},
        headers=ADMIN,
    )
    assert renew.status_code == 204
    assert secrets.get(f"account-{made['id']}") == {"api_key": "exec-key-2"}
    assert secrets.get(f"cursor-admin-{made['id']}")["api_key"] == ADMIN_KEY
    # The way back.
    assert client.delete(url, headers=ADMIN).status_code == 204
    assert secrets.get(f"cursor-admin-{made['id']}") is None
    assert (
        client.get(f"/api/accounts/{made['id']}", headers=ADMIN).json()["admin_key"]
        == "missing"
    )


def test_an_admin_key_is_refused_for_a_non_cursor_key_account(
    client: TestClient,
) -> None:
    made = create(client, "or", "custom", {"api_key": OR_KEY}, config=OR_CONFIG)
    res = client.put(
        f"/api/accounts/{made['id']}/admin-key", json={"api_key": "x"}, headers=ADMIN
    )
    assert res.status_code == 422 or res.status_code == 400
    assert made["admin_key"] is None


# -- lease admission (a dead credential is not a spent quota) -------------------------


async def leasable(db) -> list[str]:
    """The engine accounts a claim could lease now, in lease order, and whether the
    claim gate and the pool agree with the capacity list."""
    async with db.write() as tx:
        ids = [c[2] for c in await engine_capacity(tx)]
        gate = await _restriction_met(tx, ["anthropic"], ["anthropic"])
    async with db.read() as conn:
        pool = await engine_pool(conn, None)
    assert gate is bool(ids)
    assert pool.usable == len(ids) and pool.exhausted == 0
    return ids


async def two_logins(db, store, tmp_path, provider, clock):
    dead = await add(db, store, "dead", "anthropic", full_login(), "subscription")
    good = await add(db, store, "good", "anthropic", full_login(), "subscription")
    return dead, good, prober(db, store, tmp_path, provider, clock)


async def test_a_rejected_probe_blocks_leasing_until_a_probe_reads(
    db, store, tmp_path, provider, clock
) -> None:
    dead, good, p = await two_logins(db, store, tmp_path, provider, clock)
    assert set(await leasable(db)) == {dead, good}
    provider.status, provider.body = 401, {}
    assert (await p.refresh(dead)).code == "credential_rejected"
    assert await leasable(db) == [good]
    view = await account_of(db, clock, dead)
    assert (view.state, view.lease_block) == ("available", "credential_rejected")
    assert view.quota_status.last_probe.code == "credential_rejected"
    assert (await account_of(db, clock, good)).lease_block is None

    clock.advance(10 * 60)
    p._last.clear()
    provider.status, provider.body = 200, CLAUDE_FLAT
    assert (await p.refresh(dead)).status == "updated"
    assert set(await leasable(db)) == {dead, good}
    assert (await account_of(db, clock, dead)).lease_block is None


async def test_a_rejected_lease_run_blocks_leasing_until_accepted_or_renewed(
    db, store, tmp_path, provider, clock
) -> None:
    dead, good, p = await two_logins(db, store, tmp_path, provider, clock)

    async def rejected() -> None:
        clock.advance(60)
        async with db.write() as tx:
            await record(
                tx,
                "agent:a",
                "account",
                dead,
                "account.auth_rejected",
                {"role": "engine"},
            )

    await rejected()
    assert await leasable(db) == [good]
    assert (await account_of(db, clock, dead)).lease_block == "auth_rejected"

    clock.advance(60)  # a successful probe after the rejection lifts it
    assert (await p.refresh(dead)).status == "updated"
    assert set(await leasable(db)) == {dead, good}

    await rejected()
    assert await leasable(db) == [good]
    clock.advance(60)  # so does an operator renewing the credential
    async with db.write() as tx:
        await accounts.credential_renewed(
            tx, dead, "subscription", "oauth", "admin:test"
        )
    assert set(await leasable(db)) == {dead, good}


async def test_a_scope_gap_never_blocks_leasing_and_is_not_stale(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "cl", "anthropic", full_login(), "subscription")
    p = prober(db, store, tmp_path, provider, clock)
    assert (await p.refresh(c)).status == "updated"  # figures exist, then age
    clock.advance(2 * 3600)
    p._last.clear()
    provider.status, provider.body = 403, {}
    assert (await p.refresh(c)).code == "oauth_scope_missing"
    assert await leasable(db) == [c]
    view = await account_of(db, clock, c)
    assert view.lease_block is None
    assert len(view.quota) == 3  # the old snapshots are still there
    assert (view.quota_status.state, view.quota_status.reason) == (
        "unknown",
        "oauth_scope_missing",
    )
    assert view.quota_status.last_probe.code == "oauth_scope_missing"


async def test_a_credential_blocked_account_is_neither_usable_nor_exhausted(
    db, store, tmp_path, provider, clock
) -> None:
    dead, good, p = await two_logins(db, store, tmp_path, provider, clock)
    provider.status, provider.body = 401, {}
    await p.refresh(dead)
    until = clock.now + timedelta(hours=1)
    async with db.write() as tx:
        await tx.conn.execute(
            "UPDATE accounts SET state = 'exhausted', exhausted_until = ? WHERE id = ?",
            (until.isoformat(), good),
        )
    async with db.read() as conn:
        pool = await engine_pool(conn, clock.now)
    # Only the spent quota waits for a refill; the dead credential adds nothing.
    assert (pool.usable, pool.exhausted, pool.awaiting_quota) == (0, 1, True)


async def test_a_sweep_leaves_a_rejected_login_alone_for_the_backoff(
    db, store, tmp_path, provider, clock
) -> None:
    dead, _, p = await two_logins(db, store, tmp_path, provider, clock)
    provider.status, provider.body = 401, {}
    await p.refresh(dead)
    clock.advance(quota_probe.REFRESH_AFTER.total_seconds() + 60)
    assert dead not in await p.sweep()
    clock.advance(quota_probe.REJECTED_BACKOFF.total_seconds())
    assert dead in await p.sweep()


async def _run_loop_pass(prober_, account_id, stats) -> None:
    done = asyncio.Event()
    record = stats.record

    def record_and_signal(*args) -> None:
        record(*args)
        done.set()

    stats.record = record_and_signal
    task = asyncio.create_task(prober_.run(stats))
    try:
        prober_.request(account_id)
        await asyncio.wait_for(done.wait(), timeout=10)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _loop_stats() -> LoopStats:
    return LoopStats(name="quota", interval_s=60, event_driven=True)


async def test_scope_gap_pass_is_an_ok_loop_pass_and_keeps_the_stored_outcome(
    db, store, tmp_path, provider, clock
) -> None:
    c = await add(db, store, "cl", "anthropic", {"oauth_token": TOKEN}, "subscription")
    provider.status = 403
    p = prober(db, store, tmp_path, provider, clock)
    stats = _loop_stats()
    await _run_loop_pass(p, c, stats)
    assert stats.passes_total == 1
    assert stats.errors_total == 0
    assert stats.status() == "ok"
    async with db.read() as conn:
        row = await quota_probe._account(conn, c)
        status = await quota_probe.usage.quota_status(
            conn, row, await quota_probe.usage.list_quota(conn, c), clock.now
        )
    assert status.state == "unknown"
    assert status.reason == "oauth_scope_missing"
    assert status.last_probe.status == "failed"
    assert status.last_probe.code == "oauth_scope_missing"


async def test_other_failed_codes_and_exceptions_still_fail_the_loop(
    db, store, tmp_path, provider, clock, monkeypatch
) -> None:
    c = await add(db, store, "cl", "anthropic", {"oauth_token": TOKEN}, "subscription")
    provider.status = 500
    stats = _loop_stats()
    await _run_loop_pass(prober(db, store, tmp_path, provider, clock), c, stats)
    assert stats.errors_total == 1
    assert stats.status() == "failing"

    p = prober(db, store, tmp_path, provider, clock)

    async def boom(account_id):
        raise RuntimeError("boom")

    monkeypatch.setattr(p, "probe", boom)
    stats = _loop_stats()
    await _run_loop_pass(p, c, stats)
    assert stats.errors_total == 1
    assert stats.status() == "failing"
