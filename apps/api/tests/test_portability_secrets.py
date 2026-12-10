"""Secrets never leak, `none` mode, and the admin REST surface."""

import io
import json
import logging
import zipfile
from collections.abc import Generator
from pathlib import Path

import pytest
from argus_api.accounts import service as accounts
from argus_api.db import Database
from argus_api.main import app
from argus_api.portability import manifest
from argus_api.portability.export import build_export
from argus_api.portability.import_ import run_import
from argus_api.secrets import MemorySecretStore
from fastapi.testclient import TestClient
from test_portability_roundtrip import (
    ENV_SENTINEL,
    KEY_SENTINEL,
    PASS,
    seed,
    settings_for,
)

pytest_plugins = ["test_portability_roundtrip"]

TOKEN = "preset-admin-token-" + "z" * 32
ADMIN = {"Authorization": f"Bearer {TOKEN}"}


async def test_no_leak_and_none_mode(
    db: Database, target: Database, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    store = MemorySecretStore()
    await seed(db, store)
    result = await build_export(
        db, settings_for(tmp_path / "src"), store, actor="admin:test",
        secrets_mode="none",
    )  # fmt: skip
    with zipfile.ZipFile(result.path) as zf:
        assert "secrets.enc" not in zf.namelist()
        for name in zf.namelist():
            blob = zf.read(name)
            assert KEY_SENTINEL.encode() not in blob
            assert ENV_SENTINEL.encode() not in blob
    dst = MemorySecretStore()
    report = await run_import(
        target, settings_for(tmp_path / "dst"), dst, upload=result.path,
        passphrase=None, dry_run=False, actor="admin:test",
    )  # fmt: skip
    assert KEY_SENTINEL not in json.dumps(report)
    assert dst.names() == set()
    async with target.read() as conn:
        async with conn.execute("SELECT state, disabled_reason FROM accounts") as cur:
            row = await cur.fetchone()
        assert (
            row["state"] == "disabled" and "secret not found" in row["disabled_reason"]
        )
        async with conn.execute("SELECT data FROM events") as cur:
            assert all(KEY_SENTINEL not in (r[0] or "") for r in await cur.fetchall())
    await dst.put("acct", {"api_key": "new-value"})
    async with target.write() as tx:
        await accounts.reconcile_secrets(tx, dst)
    async with target.read() as conn, conn.execute("SELECT state FROM accounts") as cur:
        assert (await cur.fetchone())["state"] == "available"
    assert KEY_SENTINEL not in caplog.text and PASS not in caplog.text


async def test_passphrase_mode_hides_values_from_the_report(
    db: Database, target: Database, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    store = MemorySecretStore()
    await seed(db, store)
    result = await build_export(
        db, settings_for(tmp_path / "src"), store, actor="admin:test",
        secrets_mode="passphrase", passphrase=PASS,
    )  # fmt: skip
    report = await run_import(
        target, settings_for(tmp_path / "dst"), MemorySecretStore(), upload=result.path,
        passphrase=PASS, dry_run=False, actor="admin:test",
    )  # fmt: skip
    text = json.dumps(report)
    assert KEY_SENTINEL not in text and ENV_SENTINEL not in text and PASS not in text
    assert KEY_SENTINEL not in caplog.text and PASS not in caplog.text


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", TOKEN)
    with TestClient(app) as c:
        app.state.secrets = MemorySecretStore()
        yield c


def worker(client: TestClient) -> dict[str, str]:
    boot = client.post("/api/agents/bootstrap-tokens", json={}, headers=ADMIN).json()
    reg = client.post("/api/agents/register", json={"bootstrap_token": boot["token"]})
    return {"Authorization": f"Bearer {reg.json()['token']}"}


def test_auth(client: TestClient) -> None:
    body = {"secrets": {"mode": "none"}}
    assert client.post("/api/admin/export", json=body).status_code == 401
    assert client.post("/api/admin/import").status_code == 401
    agent = worker(client)
    assert client.post("/api/admin/export", json=body, headers=agent).status_code == 403
    assert client.post("/api/admin/import", headers=agent).status_code == 403
    boot = client.post("/api/agents/bootstrap-tokens", json={}, headers=ADMIN).json()
    bootstrap = {"Authorization": f"Bearer {boot['token']}"}
    assert client.post(
        "/api/admin/export", json=body, headers=bootstrap
    ).status_code in (
        401,
        403,
    )


def test_export_then_import_over_http(client: TestClient) -> None:
    short = client.post(
        "/api/admin/export",
        json={"secrets": {"mode": "passphrase", "passphrase": "short"}},
        headers=ADMIN,
    )
    assert (
        short.status_code == 422
        and short.json()["detail"]["code"] == "passphrase_too_short"
    )
    res = client.post(
        "/api/admin/export",
        json={"secrets": {"mode": "passphrase", "passphrase": PASS}},
        headers=ADMIN,
    )
    assert res.status_code == 200 and res.headers["content-type"] == "application/zip"
    assert "argus-export-" in res.headers["content-disposition"]
    assert PASS not in res.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
        assert "manifest.json" in zf.namelist()
    files = {"file": ("x.zip", res.content, "application/zip")}
    refused = client.post(
        "/api/admin/import", files=files, data={"passphrase": PASS}, headers=ADMIN
    )
    assert (
        refused.status_code == 409
        and refused.json()["detail"]["code"] == "target_not_empty"
    )
    assert client.post("/api/admin/import", headers=ADMIN).status_code == 422

    # Clear the demo project the test template seeds; the import is then allowed.
    async def clear() -> None:
        async with app.state.db.write() as tx:
            await tx.conn.execute("DELETE FROM projects WHERE slug != 'global'")

    client.portal.call(clear)
    dry = client.post(
        "/api/admin/import?dry_run=true",
        files=files,
        data={"passphrase": PASS},
        headers=ADMIN,
    )
    assert dry.status_code == 200 and dry.json()["dry_run"] is True
    wrong = client.post(
        "/api/admin/import",
        files=files,
        data={"passphrase": "wrong wrong wrong"},
        headers=ADMIN,
    )
    assert (
        wrong.status_code == 422
        and wrong.json()["detail"]["code"] == "export_bad_passphrase"
    )
    done = client.post(
        "/api/admin/import", files=files, data={"passphrase": PASS}, headers=ADMIN
    )
    assert done.status_code == 200 and PASS not in done.text


def test_busy_returns_409(client: TestClient) -> None:
    with manifest.exclusive():
        res = client.post(
            "/api/admin/export", json={"secrets": {"mode": "none"}}, headers=ADMIN
        )
    assert res.status_code == 409 and res.json()["detail"]["code"] == "portability_busy"
    again = client.post(
        "/api/admin/export", json={"secrets": {"mode": "none"}}, headers=ADMIN
    )
    assert again.status_code == 200
