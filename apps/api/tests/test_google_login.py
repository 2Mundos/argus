"""The dedicated Google login: `agy login --no-browser` on a pty, driven by a fake
client that prints a sign-in link, reads the code and writes a token file."""

import asyncio
import json
import stat
import sys
from collections.abc import Generator
from pathlib import Path

import pytest
from argus_api.accounts import service
from argus_api.accounts.google_login import (
    GoogleLoginManager,
    LoginUnavailableError,
    url_allowed,
)
from argus_api.config import Settings
from argus_api.db import Database
from argus_api.errors import NotFoundError
from argus_api.main import app
from argus_api.secrets import MemorySecretStore
from argus_core.accounts import AccountCreate
from fastapi.testclient import TestClient

ADMIN_TOKEN = "t" * 40
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
CODE = "4/0AFAKE-code"
TOKEN = {
    "token": {
        "access_token": "ya29.FAKE_LOGIN_ACCESS_000000000000",
        "refresh_token": "1//FAKE_LOGIN_REFRESH_00000000000",
        "expiry": "2099-01-01T00:00:00Z",
    },
    "auth_method": "consumer",
    "unified": True,
}
OLD = {
    "token": {
        "access_token": "ya29.FAKE_OLD_ACCESS_00000000000000",
        "refresh_token": "1//FAKE_OLD_REFRESH_000000000000",
        "expiry": "2099-01-01T00:00:00Z",
    },
    "auth_method": "consumer",
}

FAKE = """#!{python}
import json, os, sys
mode = {mode!r}
report = {report!r}
if report:
    open(report, "w").write(json.dumps(sorted(os.environ)))
print("Open this URL in a browser to sign in with Google:\\n")
print("  https://accounts.google.com/o/oauth2/auth?state=S\\n")
print("Paste the authorization code (or full callback URL) and press Enter:")
sys.stdout.flush()
line = sys.stdin.readline().strip()
if mode == "reject" or line != {code!r}:
    print("Error: login failed")
    sys.exit(1)
if mode == "bad_token":
    d = os.path.join(os.environ["HOME"], ".gemini", "antigravity-cli")
    open(os.path.join(d, "antigravity-oauth-token-unified"), "w").write("{{}}")
    sys.exit(0)
if mode != "no_file":
    d = os.path.join(os.environ["HOME"], ".gemini", "antigravity-cli")
    name = "antigravity-oauth-token" if mode == "legacy" else "antigravity-oauth-token-unified"
    open(os.path.join(d, name), "w").write(json.dumps({token!r}))
"""


@pytest.fixture
def secrets() -> MemorySecretStore:
    return MemorySecretStore()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app) as c:
        app.state.secrets = MemorySecretStore()
        yield c


def _script(tmp_path: Path, mode: str = "ok", report: Path | None = None) -> Path:
    script = tmp_path / "agy"
    script.write_text(
        FAKE.format(
            python=sys.executable,
            mode=mode,
            code=CODE,
            token=TOKEN,
            report=str(report) if report else "",
        )
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def manager(
    db: Database,
    secrets: MemorySecretStore,
    tmp_path: Path,
    mode: str = "ok",
    report: Path | None = None,
) -> GoogleLoginManager:
    return GoogleLoginManager(
        db,
        secrets,
        Settings(data_dir=tmp_path, agy_bin=str(_script(tmp_path, mode, report))),
    )


async def settle(mgr: GoogleLoginManager, login_id: str) -> dict:
    task = mgr._sessions[login_id].task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), 10)
    return mgr.get(login_id, "tok-1")


async def account_row(db: Database, account_id: str):
    async with (
        db.read() as conn,
        conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)) as cur,
    ):
        return await cur.fetchone()


async def seed(db: Database, secrets: MemorySecretStore) -> str:
    await secrets.put("seed-g", OLD)
    body = AccountCreate(
        name="g",
        provider="google",
        kind="subscription",
        secret_ref="sops:seed-g",
        priority=7,
        max_leases=2,
    )
    async with db.write() as tx:
        await service.create_account(tx, "acc-g", body, "sops:seed-g", "admin", secrets)
    return "acc-g"


async def test_login_creates_an_account(db: Database, secrets, tmp_path: Path) -> None:
    mgr = manager(db, secrets, tmp_path)
    started = await mgr.start("tok-1", "admin", "Google main")
    assert started["state"] == "pending" and url_allowed(started["url"])
    await mgr.submit_code(started["login_id"], "tok-1", CODE)
    view = await settle(mgr, started["login_id"])
    assert view["state"] == "completed" and view["url"] is None
    assert secrets.get(f"account-{view['account_id']}") == TOKEN
    assert not list((tmp_path / "tmp").glob("argus-google-login-*"))  # home removed


async def test_login_reads_the_legacy_token_file(
    db: Database, secrets, tmp_path: Path
) -> None:
    mgr = manager(db, secrets, tmp_path, mode="legacy")
    started = await mgr.start("tok-1", "admin", None)
    await mgr.submit_code(started["login_id"], "tok-1", CODE)
    view = await settle(mgr, started["login_id"])
    assert view["state"] == "completed"
    assert secrets.get(f"account-{view['account_id']}") == TOKEN


async def test_renewal_replaces_only_the_credential(
    db: Database, secrets, tmp_path: Path
) -> None:
    account_id = await seed(db, secrets)
    before = await account_row(db, account_id)
    mgr = manager(db, secrets, tmp_path)
    started = await mgr.start("tok-1", "admin", None, renew_id=account_id)
    await mgr.submit_code(started["login_id"], "tok-1", CODE)
    view = await settle(mgr, started["login_id"])
    assert view["state"] == "completed" and view["account_id"] == account_id
    after = await account_row(db, account_id)
    for column in ("name", "priority", "max_leases", "state", "secret_ref"):
        assert after[column] == before[column], column
    assert after["kind"] == "subscription"
    assert secrets.get("seed-g") == TOKEN
    with pytest.raises(NotFoundError):
        await mgr.start("tok-1", "admin", None, renew_id="missing")


@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("reject", "login_rejected"),
        ("no_file", "token_not_found"),
        ("bad_token", "token_format"),
    ],
)
async def test_failed_login_stores_nothing(
    db: Database, secrets, tmp_path: Path, mode: str, error: str
) -> None:
    mgr = manager(db, secrets, tmp_path, mode=mode)
    started = await mgr.start("tok-1", "admin", None)
    await mgr.submit_code(started["login_id"], "tok-1", CODE)
    view = await settle(mgr, started["login_id"])
    assert view["state"] == "failed" and view["error"] == error
    assert view["account_id"] is None


async def test_login_env_is_an_allowlist(
    db: Database, secrets, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "env.json"
    monkeypatch.setenv("ARGUS_PLANTED_SECRET", "should-not-leak")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyPLANTED")
    mgr = manager(db, secrets, tmp_path, report=report)
    started = await mgr.start("tok-1", "admin", None)
    keys = set(json.loads(report.read_text()))
    assert "ARGUS_PLANTED_SECRET" not in keys
    assert "GEMINI_API_KEY" not in keys
    assert {"HOME", "PATH", "NO_BROWSER"} <= keys
    await mgr.cancel(started["login_id"], "tok-1")


async def test_unavailable_without_a_client(
    db: Database, secrets, tmp_path: Path
) -> None:
    mgr = GoogleLoginManager(db, secrets, Settings(data_dir=tmp_path))
    assert not mgr.configured()
    with pytest.raises(LoginUnavailableError, match="agy login"):
        await mgr.start("tok-1", "admin", None)


def test_only_google_sign_in_links_are_shown() -> None:
    assert url_allowed("https://accounts.google.com/o/oauth2/auth?x=1")
    assert not url_allowed("http://accounts.google.com/")
    assert not url_allowed("https://accounts.google.com.evil.test/")
    assert not url_allowed("https://evil.example/?next=accounts.google.com")
    assert not url_allowed("https://user:pass@accounts.google.com/o/oauth2/auth")


def test_login_routes_need_admin_and_never_echo_the_code(
    client: TestClient, tmp_path: Path
) -> None:
    boot = client.post("/api/agents/bootstrap-tokens", json={}, headers=ADMIN).json()
    reg = client.post("/api/agents/register", json={"bootstrap_token": boot["token"]})
    worker = {"Authorization": f"Bearer {reg.json()['token']}"}
    for method, path in [
        ("post", "/api/accounts/google-login"),
        ("get", "/api/accounts/google-login/x"),
        ("post", "/api/accounts/google-login/x/code"),
        ("delete", "/api/accounts/google-login/x"),
    ]:
        kwargs = {"json": {"code": "x"}} if method == "post" else {}
        assert (
            getattr(client, method)(path, headers=worker, **kwargs).status_code == 403
        ), path
    res = client.post("/api/accounts/google-login", json={}, headers=ADMIN)
    assert (
        res.status_code == 409
        and res.json()["detail"]["code"] == "google_login_unavailable"
    )
    secret = "4/0A" + "LEAK" * 12
    for body in ({"code": {"nested": secret}}, {"code": [secret]}, {"other": secret}):
        bad = client.post("/api/accounts/google-login/x/code", json=body, headers=ADMIN)
        assert (
            bad.status_code == 422 and secret not in bad.text and "LEAK" not in bad.text
        )
    missing = client.post(
        "/api/accounts/google-login/nope/code", json={"code": "abc"}, headers=ADMIN
    )
    assert missing.status_code == 404
