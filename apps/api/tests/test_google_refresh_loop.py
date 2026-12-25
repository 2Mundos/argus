"""Periodic Google OAuth refresh in the control plane (google-accounts spec,
credential-proxy spec): fake clock, fake token endpoint, no network."""

import asyncio
import contextlib
import logging
import socket
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from api_support import insert_agent
from argus_api.accounts.eligibility import LEASE_BLOCK_SQL
from argus_api.accounts.google_refresh import (
    ATTEMPT_COOLDOWN,
    GoogleTokenRefresher,
    refresher_for,
)
from argus_api.db import Database, ts
from argus_api.main import app
from argus_api.ops import LoopStats
from argus_api.proxy.resolver import CREDENTIAL_EXPIRED, LeaseResolver, ProxyAuthError
from argus_api.secrets import MemorySecretStore
from fastapi.testclient import TestClient

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
AGENT = "agent-g"
OLD_ACCESS = "ya29.DISTINCT_OLD_ACCESS_TOKEN_1111"
NEW_ACCESS = "ya29.DISTINCT_NEW_ACCESS_TOKEN_2222"
REFRESH = "1//DISTINCT_REFRESH_TOKEN_3333"
ROTATED = "1//DISTINCT_ROTATED_TOKEN_4444"


@pytest.fixture(autouse=True)
async def agent(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARGUS_GOOGLE_OAUTH_CLIENT_ID", "client-id-test")
    monkeypatch.setenv("ARGUS_GOOGLE_OAUTH_CLIENT_SECRET", "client-secret-test")
    await insert_agent(db, AGENT)


class FakeEndpoint:
    def __init__(self, status: int = 200, body: dict | None = None) -> None:
        self.status = status
        self.body = body or {
            "access_token": NEW_ACCESS,
            "expires_in": 3600,
            "refresh_token": ROTATED,
        }
        self.calls = 0

    async def __call__(self, url: str, form: dict[str, str]) -> tuple[int, dict]:
        self.calls += 1
        return self.status, self.body


async def add_google(
    db: Database,
    store: MemorySecretStore,
    name: str,
    expires_in: timedelta,
    *,
    lease: str | None = None,
) -> str:
    doc = {
        "access_token": OLD_ACCESS,
        "refresh_token": REFRESH,
        "expiry": (NOW + expires_in).isoformat(),
    }
    await store.put(f"account-{name}", doc)
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO accounts (id, name, provider, kind, secret_ref, priority,"
            " max_leases, state, disabled_reason, exhausted_until, auto_disabled,"
            " labels, created_at, updated_at, token_limits, config)"
            " VALUES (?, ?, 'google', 'subscription', ?, 0, NULL, 'available',"
            " NULL, NULL, 0, '{}', ?, ?, NULL, NULL)",
            (f"acct-{name}", name, f"sops:account-{name}", ts(tx.now), ts(tx.now)),
        )
        if lease:
            await tx.conn.execute(
                "INSERT INTO account_leases"
                " (id, account_id, agent_id, providers, leased_at, role, proxy)"
                " VALUES (?, ?, ?, '[]', ?, 'engine', 1)",
                (lease, f"acct-{name}", AGENT, ts(tx.now)),
            )
    return f"acct-{name}"


async def events(db: Database, kind: str) -> int:
    async with (
        db.read() as conn,
        conn.execute("SELECT COUNT(*) FROM events WHERE kind = ?", (kind,)) as cur,
    ):
        row = await cur.fetchone()
    return int(row[0])


async def test_token_near_expiry_is_refreshed_without_claim_or_lease(
    db: Database,
) -> None:
    store = MemorySecretStore()
    endpoint = FakeEndpoint()
    acct = await add_google(db, store, "near", timedelta(minutes=9))
    refresher = GoogleTokenRefresher(post_form=endpoint)
    assert await refresher.refresh_pass(db, store, now=NOW) == ["refreshed"]
    assert endpoint.calls == 1
    assert store.get("account-near")["access_token"] == NEW_ACCESS
    assert acct == "acct-near"
    assert await events(db, "account.credential_rotated") == 1


async def test_token_with_time_left_is_not_touched(db: Database) -> None:
    store = MemorySecretStore()
    endpoint = FakeEndpoint()
    await add_google(db, store, "far", timedelta(minutes=30))
    refresher = GoogleTokenRefresher(post_form=endpoint)
    assert await refresher.refresh_pass(db, store, now=NOW) == ["current"]
    assert endpoint.calls == 0
    assert store.get("account-far")["access_token"] == OLD_ACCESS


async def test_resolver_serves_the_new_token_after_a_pass(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MemorySecretStore()
    now = datetime.now(UTC)
    await add_google(db, store, "live", timedelta(minutes=9), lease="lease-1")
    # The fixture's expiry is relative to NOW; rewrite it relative to the real clock.
    doc = store.get("account-live")
    doc["expiry"] = (now + timedelta(minutes=9)).isoformat()
    await store.put("account-live", doc)
    resolver = LeaseResolver(db, store, ttl_s=30.0)
    # Inside the five-minute margin the proxy would fail closed; at 9 minutes it
    # still serves the old token, which it caches.
    assert (await resolver.resolve("lease-1", now=now)).credential.value == OLD_ACCESS
    applied = asyncio.Event()
    real_apply = resolver.apply_event

    def on_event(evt) -> None:
        real_apply(evt)
        if evt.kind == "account.credential_rotated":
            applied.set()

    monkeypatch.setattr(resolver, "apply_event", on_event)
    refresher = GoogleTokenRefresher(post_form=FakeEndpoint())
    watcher = asyncio.create_task(resolver.watch())
    await asyncio.sleep(0)
    try:
        assert await refresher.refresh_pass(db, store, now=now) == ["refreshed"]
        await asyncio.wait_for(applied.wait(), timeout=2.0)
        assert len(resolver) == 0
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
    grant = await resolver.resolve("lease-1", now=now)
    assert grant.credential.value == NEW_ACCESS


async def test_expired_inside_margin_is_served_again_after_refresh(
    db: Database,
) -> None:
    store = MemorySecretStore()
    now = datetime.now(UTC)
    await add_google(db, store, "gap", timedelta(minutes=3), lease="lease-1")
    doc = store.get("account-gap")
    doc["expiry"] = (now + timedelta(minutes=3)).isoformat()
    await store.put("account-gap", doc)
    resolver = LeaseResolver(db, store, ttl_s=30.0)
    with pytest.raises(ProxyAuthError) as err:
        await resolver.resolve("lease-1", now=now)
    assert err.value.code == CREDENTIAL_EXPIRED
    await GoogleTokenRefresher(post_form=FakeEndpoint()).refresh_pass(
        db, store, now=now
    )
    assert (await resolver.resolve("lease-1", now=now)).credential.value == NEW_ACCESS


async def test_permanent_failure_records_rejection_once_and_others_still_refresh(
    db: Database,
) -> None:
    store = MemorySecretStore()
    await add_google(db, store, "a-revoked", timedelta(minutes=2))
    await add_google(db, store, "b-fine", timedelta(minutes=2))

    calls = {"n": 0}

    async def post(url: str, form: dict[str, str]) -> tuple[int, dict]:
        n = calls["n"]
        calls["n"] += 1
        if form["refresh_token"] == REFRESH and n == 0:
            return 400, {"error": "invalid_grant"}
        return 200, {"access_token": NEW_ACCESS, "expires_in": 3600}

    refresher = GoogleTokenRefresher(post_form=post)
    first = await refresher.refresh_pass(db, store, now=NOW)
    assert sorted(first) == ["permanent", "refreshed"]
    assert await events(db, "account.auth_rejected") == 1
    # The rejected account is now blocked from the account set; later passes do
    # not record a second rejection.
    await refresher.refresh_pass(db, store, now=NOW + timedelta(minutes=5))
    assert await events(db, "account.auth_rejected") == 1


# What agy 1.6.1 does, observed against a fake Google: it picks the OAuth client by
# token file (a token only works with its issuer), reads the `-unified` file only next
# to its `-session` marker, and after any failed refresh asks for a sign-in and waits,
# with the reason only in cli.log.
FAKE_AGY = """#!{python}
import json, os, pathlib, signal
cli = pathlib.Path(os.environ["HOME"], ".gemini", "antigravity-cli")
unified = cli / "antigravity-oauth-token-unified"
legacy = cli / "antigravity-oauth-token"
session = cli / "antigravity-oauth-token-unified-session"
path, client = (unified, "login") if unified.exists() and session.exists() else (legacy, "legacy")
error = {error!r}
if path.exists():
    doc = json.loads(path.read_text())
    if not error and client != {issuer!r}:
        error = 'oauth2: "invalid_grant" "Bad Request"'
    if not error:
        doc["token"].update(access_token={access!r}, expiry="2099-01-01T00:00:00Z")
        path.write_text(json.dumps(doc))
        raise SystemExit(1)
    (cli / "cli.log").write_text("token refresh failed: " + error + "\\n")
print("Authentication required. Please visit the URL to log in:", flush=True)
print("  https://accounts.google.com/o/oauth2/auth?state=SIGNIN_STATE", flush=True)
signal.pause()
"""


@pytest.mark.parametrize("unified", [True, False], ids=["dashboard-login", "legacy"])
@pytest.mark.parametrize(
    ("error", "outcome", "rejections"),
    [
        ("", "refreshed", 0),
        ('oauth2: "invalid_grant" "Bad Request"', "permanent", 1),
        ('oauth2: "unauthorized_client" "Unauthorized"', "permanent", 1),
        ("oauth2: cannot fetch token: 503", "transient", 0),
    ],
    ids=["ok", "invalid-grant", "unauthorized-client", "unavailable"],
)
async def test_agy_refresh_outcome_when_the_client_falls_into_interactive_login(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unified: bool,
    error: str,
    outcome: str,
    rejections: int,
) -> None:
    monkeypatch.delenv("ARGUS_GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("ARGUS_GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    agy = tmp_path / "agy"
    agy.write_text(
        FAKE_AGY.format(
            python=sys.executable,
            error=error,
            access=NEW_ACCESS,
            issuer="login" if unified else "legacy",
        )
    )
    agy.chmod(0o755)
    store = MemorySecretStore()
    account = await add_google(db, store, "cli", timedelta(minutes=2))
    doc: dict = {
        "token": store.get("account-cli"),
        "auth_method": "consumer",
        "tier_display_name": "kept",
    }
    if unified:
        doc["unified"] = True
    await store.put("account-cli", doc)

    refresher = GoogleTokenRefresher(agy_bin=str(agy))
    with caplog.at_level(logging.DEBUG):
        assert await refresher.refresh_pass(db, store, now=NOW) == [outcome]
    assert await events(db, "account.auth_rejected") == rejections
    async with (
        db.read() as conn,
        conn.execute(
            f"SELECT {LEASE_BLOCK_SQL} FROM accounts a WHERE a.id = ?",
            (account,),
        ) as cur,
    ):
        row = await cur.fetchone()
    assert row is not None and (row[0] is not None) == bool(rejections)
    stored = store.get("account-cli")
    assert stored is not None
    expected = NEW_ACCESS if outcome == "refreshed" else OLD_ACCESS
    assert stored["token"]["access_token"] == expected
    assert stored["token"]["refresh_token"] == REFRESH
    assert {**stored, "token": None} == {**doc, "token": None}  # metadata kept
    for secret in (OLD_ACCESS, NEW_ACCESS, REFRESH, "SIGNIN_STATE"):
        assert secret not in caplog.text


async def test_transient_failure_is_retried_only_after_the_cooldown(
    db: Database,
) -> None:
    store = MemorySecretStore()
    await add_google(db, store, "flaky", timedelta(minutes=2))
    endpoint = FakeEndpoint(503, {"error": "temporarily_unavailable"})
    refresher = GoogleTokenRefresher(post_form=endpoint)
    assert await refresher.refresh_pass(db, store, now=NOW) == ["transient"]
    inside = NOW + ATTEMPT_COOLDOWN - timedelta(seconds=1)
    assert await refresher.refresh_pass(db, store, now=inside) == ["transient"]
    assert endpoint.calls == 1
    endpoint.status, endpoint.body = (
        200,
        {"access_token": NEW_ACCESS, "expires_in": 3600},
    )
    after = NOW + ATTEMPT_COOLDOWN + timedelta(seconds=1)
    assert await refresher.refresh_pass(db, store, now=after) == ["refreshed"]
    assert endpoint.calls == 2


async def test_pass_shares_cooldown_with_the_claim_path(db: Database) -> None:
    store = MemorySecretStore()
    await add_google(db, store, "shared", timedelta(minutes=2))
    endpoint = FakeEndpoint()
    refresher = GoogleTokenRefresher(post_form=endpoint)
    await refresher.refresh_for_lease(db, store, now=NOW)
    await refresher.refresh_pass(db, store, now=NOW)
    await refresher.refresh_account(db, store, "acct-shared", now=NOW)
    assert endpoint.calls == 1


async def test_loop_runs_passes_and_survives_a_failed_one(db: Database) -> None:
    store = MemorySecretStore()
    stats = LoopStats("google_refresh", 0.01)
    seen = {"n": 0}
    done = asyncio.Event()

    class _LoopRefresher(GoogleTokenRefresher):
        async def refresh_pass(self, db_, secrets_, *, now=None):
            seen["n"] += 1
            if seen["n"] == 1:
                raise RuntimeError("boom")
            if seen["n"] >= 3:
                done.set()
            return []

    refresher = _LoopRefresher(post_form=FakeEndpoint())
    task = asyncio.create_task(refresher.run(db, store, 0.01, stats))
    try:
        await asyncio.wait_for(done.wait(), timeout=2.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert seen["n"] >= 3
    assert stats.passes_total >= 3
    assert stats.errors_total == 1
    assert stats.last_ok is True


async def test_loop_refreshes_outside_write_transaction(db: Database) -> None:
    store = MemorySecretStore()
    now = datetime.now(UTC)
    await add_google(db, store, "loop-real", timedelta(minutes=9))
    doc = store.get("account-loop-real")
    doc["expiry"] = (now + timedelta(minutes=9)).isoformat()
    await store.put("account-loop-real", doc)
    write_locked_during_network: list[bool] = []
    done = asyncio.Event()

    async def post(url: str, form: dict[str, str]) -> tuple[int, dict]:
        write_locked_during_network.append(db._write_lock.locked())
        return 200, {"access_token": NEW_ACCESS, "expires_in": 3600}

    class _SignallingRefresher(GoogleTokenRefresher):
        async def refresh_pass(self, db_, secrets_, *, now=None):
            try:
                return await super().refresh_pass(db_, secrets_, now=now)
            finally:
                done.set()

    stats = LoopStats("google_refresh", 0.01)
    refresher = _SignallingRefresher(post_form=post)
    task = asyncio.create_task(refresher.run(db, store, 0.01, stats))
    try:
        await asyncio.wait_for(done.wait(), timeout=2.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert write_locked_during_network == [False]
    assert store.get("account-loop-real")["access_token"] == NEW_ACCESS


async def test_no_token_value_reaches_the_logs(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    store = MemorySecretStore()
    await add_google(db, store, "logs-ok", timedelta(minutes=2))
    await add_google(db, store, "logs-bad", timedelta(minutes=2))
    calls = {"n": 0}

    async def post(url: str, form: dict[str, str]) -> tuple[int, dict]:
        calls["n"] += 1
        if calls["n"] == 1:
            return 400, {"error": "invalid_grant", "error_description": REFRESH}
        return 200, {"access_token": NEW_ACCESS, "expires_in": 3600}

    with caplog.at_level(logging.DEBUG):
        await GoogleTokenRefresher(post_form=post).refresh_pass(db, store, now=NOW)
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (OLD_ACCESS, NEW_ACCESS, REFRESH, ROTATED):
        assert secret not in text


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, bind: bool, interval: str
) -> None:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", "t" * 32)
    monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_CA_DIR", raising=False)
    monkeypatch.setenv("ARGUS_GOOGLE_REFRESH_INTERVAL_S", interval)
    if bind:
        monkeypatch.setenv("ARGUS_CREDENTIAL_PROXY_BIND", f"127.0.0.1:{_free_port()}")
    else:
        monkeypatch.delenv("ARGUS_CREDENTIAL_PROXY_BIND", raising=False)


def test_loop_starts_only_with_proxy_bound_and_interval_above_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = [(True, "60", True), (False, "60", False), (True, "0", False)]
    for i, (bind, interval, expected) in enumerate(cases):
        _env(monkeypatch, tmp_path / str(i), bind=bind, interval=interval)
        with TestClient(app) as client:
            assert ("google_refresh" in client.app.state.supervised) is expected
            assert "google_refresh" not in client.app.state.loops
            assert refresher_for(client.app.state) is client.app.state.google_refresher
