"""Import refusals leave the target untouched; zip safety; dry run; scale."""

import hashlib
import json
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest
from argus_api.db import Database
from argus_api.errors import DomainError
from argus_api.portability import import_ as importer
from argus_api.portability import manifest
from argus_api.portability.classification import (
    CLASSIFIED,
    EXPORTED_TABLES,
    NEVER_TABLES,
)
from argus_api.portability.export import build_export
from argus_api.portability.import_ import run_import
from argus_api.secrets import MemorySecretStore, SecretStoreError
from test_portability_roundtrip import PASS, seed, settings_for

pytest_plugins = ["test_portability_roundtrip"]

ROW_TABLES = ("tasks", "accounts", "pools", "events", "task_attempts")


@pytest.fixture
async def package(db: Database, tmp_path: Path) -> Path:
    store = MemorySecretStore()
    await seed(db, store)
    result = await build_export(
        db, settings_for(tmp_path / "src"), store, actor="admin:test",
        secrets_mode="passphrase", passphrase=PASS,
    )  # fmt: skip
    return result.path


def rewrite(
    src: Path,
    dst: Path,
    edit: Callable[[str, bytes], bytes | None],
    *,
    fix: bool = True,
) -> Path:
    """Copy `src` to `dst`, passing each entry through `edit`; refresh checksums."""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        doc = json.loads(zin.read("manifest.json"))
        for name in zin.namelist():
            if name == "manifest.json":
                continue
            data = edit(name, zin.read(name))
            if data is None:
                continue
            zout.writestr(name, data)
            if fix:
                for info in doc["tables"].values():
                    if info["file"] == name:
                        info["sha256"] = hashlib.sha256(data).hexdigest()
        zout.writestr("manifest.json", edit("manifest.json", json.dumps(doc).encode()))
    return dst


async def counts(db: Database) -> dict[str, int]:
    out = {}
    async with db.read() as conn:
        for table in ROW_TABLES:
            async with conn.execute(f"SELECT count(*) FROM {table}") as cur:
                out[table] = (await cur.fetchone())[0]
    return out


async def attempt(
    target: Database, tmp_path: Path, path: Path, store=None, **kw
) -> MemorySecretStore:
    store = store or MemorySecretStore()
    args = {"passphrase": PASS, "dry_run": False, "actor": "admin:test"} | kw
    before = await counts(target)
    with pytest.raises(DomainError) as exc:
        await run_import(
            target, settings_for(tmp_path / "dst"), store, upload=path, **args
        )
    attempt.code = exc.value.code
    assert await counts(target) == before
    assert store.names() == set()
    return store


def row_edit(table: str, fn: Callable[[dict], None]):
    def edit(name: str, data: bytes) -> bytes:
        if name != f"data/{table}.ndjson":
            return data
        rows = [json.loads(line) for line in data.splitlines()]
        for row in rows:
            fn(row)
        return b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows)

    return edit


async def test_wrong_passphrase(
    target: Database, tmp_path: Path, package: Path
) -> None:
    await attempt(target, tmp_path, package, passphrase="not the passphrase")
    assert attempt.code == "export_bad_passphrase"


async def test_tampered_entry(target: Database, tmp_path: Path, package: Path) -> None:
    bad = rewrite(
        package, tmp_path / "bad.zip", row_edit("tasks", lambda r: r.update(title="x")),
        fix=False,
    )  # fmt: skip
    await attempt(target, tmp_path, bad)
    assert attempt.code == "export_corrupt"


async def test_non_empty_target(db: Database, tmp_path: Path, package: Path) -> None:
    await attempt(db, tmp_path, package)  # the source still holds its data
    assert attempt.code == "target_not_empty"


def set_manifest(**changes):
    def edit(name: str, data: bytes) -> bytes:
        if name != "manifest.json":
            return data
        return json.dumps(json.loads(data) | changes).encode()

    return edit


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"schema_version": 9999}, "export_newer_than_target"),
        ({"format_version": 2}, "export_format_unsupported"),
    ],
)
async def test_version_refusals(
    target: Database, tmp_path: Path, package: Path, changes: dict, code: str
) -> None:
    await attempt(
        target, tmp_path, rewrite(package, tmp_path / "v.zip", set_manifest(**changes))
    )
    assert attempt.code == code


async def test_unknown_column(target: Database, tmp_path: Path, package: Path) -> None:
    bad = rewrite(
        package, tmp_path / "c.zip", row_edit("tasks", lambda r: r.update(zzz=1))
    )
    await attempt(target, tmp_path, bad)
    assert attempt.code == "export_column_unknown"


async def test_missing_required_column(
    target: Database, tmp_path: Path, package: Path
) -> None:
    def drop_title(row: dict) -> None:
        row.pop("title", None)

    bad = rewrite(package, tmp_path / "miss.zip", row_edit("tasks", drop_title))
    await attempt(target, tmp_path, bad)
    assert attempt.code == "export_column_missing"


async def test_dangling_reference_rolls_everything_back(
    target: Database, tmp_path: Path, package: Path
) -> None:
    bad = rewrite(
        package, tmp_path / "fk.zip", row_edit("task_attempts", lambda r: r.update(task_id="nope"))
    )  # fmt: skip
    await attempt(target, tmp_path, bad)
    assert attempt.code == "export_integrity_failed"


async def test_secret_put_failure_leaves_store_unchanged(
    target: Database, tmp_path: Path, package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MemorySecretStore()
    await store.put("other", {"api_key": "existing"})

    async def fail_put(name: str, value: dict) -> None:
        raise SecretStoreError("injected put failure")

    monkeypatch.setattr(store, "put", fail_put)
    before = await counts(target)
    with pytest.raises(SecretStoreError) as exc:
        await run_import(
            target, settings_for(tmp_path / "dst"), store, upload=package,
            passphrase=PASS, dry_run=False, actor="admin:test",
        )  # fmt: skip
    assert exc.value.code == "secret_store_unavailable"
    assert await counts(target) == before
    assert store.names() == {"other"}


async def test_failure_mid_transaction_removes_secrets_and_files(
    target: Database, tmp_path: Path, package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(tx) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(importer, "_rebuild_index", boom)
    store = MemorySecretStore()
    before = await counts(target)
    with pytest.raises(RuntimeError):
        await run_import(
            target, settings_for(tmp_path / "dst"), store, upload=package,
            passphrase=PASS, dry_run=False, actor="admin:test",
        )  # fmt: skip
    assert await counts(target) == before
    assert store.names() == set()


async def test_store_unavailable(
    target: Database, tmp_path: Path, package: Path
) -> None:
    await attempt(target, tmp_path, package, store_ok=False)
    assert attempt.code == "secret_store_unavailable"


async def test_secret_name_conflict_never_overwrites(
    target: Database, tmp_path: Path, package: Path
) -> None:
    store = MemorySecretStore()
    await store.put("acct", {"api_key": "other"})
    with pytest.raises(DomainError) as exc:
        await run_import(
            target, settings_for(tmp_path / "dst"), store, upload=package,
            passphrase=PASS, dry_run=False, actor="admin:test",
        )  # fmt: skip
    assert exc.value.code == "secret_name_conflict"
    assert store.get("acct") == {"api_key": "other"}


async def test_dry_run_writes_nothing_and_matches(
    target: Database, tmp_path: Path, package: Path
) -> None:
    store = MemorySecretStore()
    args = {"upload": package, "passphrase": PASS, "actor": "admin:test"}
    before = await counts(target)
    dry = await run_import(
        target, settings_for(tmp_path / "dst"), store, dry_run=True, **args
    )
    assert await counts(target) == before
    assert store.names() == set()
    real = await run_import(
        target, settings_for(tmp_path / "dst"), store, dry_run=False, **args
    )
    assert dry["counts"] == real["counts"]
    assert dry["warnings"] == real["warnings"]
    assert dry["dry_run"] and not real["dry_run"]


@pytest.mark.parametrize("name", ["/etc/x", "data/../../x", "bytes/../x", "extra.txt"])
async def test_unsafe_entry_names(
    target: Database, tmp_path: Path, package: Path, name: str
) -> None:
    bad = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(package) as zin, zipfile.ZipFile(bad, "w") as zout:
        for n in zin.namelist():
            zout.writestr(n, zin.read(n))
        zout.writestr(name, b"x")
    await attempt(target, tmp_path, bad)
    assert attempt.code == "export_unsafe_entry"


async def test_symlink_and_bomb(
    target: Database, tmp_path: Path, package: Path
) -> None:
    link = tmp_path / "link.zip"
    with zipfile.ZipFile(package) as zin, zipfile.ZipFile(link, "w") as zout:
        for n in zin.namelist():
            zout.writestr(n, zin.read(n))
        info = zipfile.ZipInfo("bytes/a")
        info.external_attr = 0o120777 << 16
        zout.writestr(info, "/etc/passwd")
    await attempt(target, tmp_path, link)
    assert attempt.code == "export_unsafe_entry"
    import dataclasses

    settings = dataclasses.replace(settings_for(tmp_path / "dst"), import_max_bytes=10)
    with pytest.raises(DomainError) as exc:
        await run_import(
            target, settings, MemorySecretStore(), upload=package,
            passphrase=PASS, dry_run=False, actor="admin:test",
        )  # fmt: skip
    assert exc.value.code == "export_too_large"


async def test_corrupt_non_zip(target: Database, tmp_path: Path) -> None:
    junk = tmp_path / "junk.zip"
    junk.write_bytes(b"not a zip")
    await attempt(target, tmp_path, junk)
    assert attempt.code == "export_corrupt"


async def test_classification_covers_every_table(db: Database) -> None:
    async with (
        db.read() as conn,
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ) as cur,
    ):
        tables = {r[0] for r in await cur.fetchall()}
    unclassified = {
        t for t in tables - CLASSIFIED
        if not any(t.startswith(p) for p in NEVER_TABLES if p.endswith("*"))
    }  # fmt: skip
    assert not unclassified, (
        f"classify in portability/classification.py: {unclassified}"
    )
    assert CLASSIFIED - tables - {t for t in CLASSIFIED if t.endswith("*")} == set()
    assert set(EXPORTED_TABLES).isdisjoint(NEVER_TABLES)


async def clone(
    db: Database, table: str, n: int, col: str | None, expr: str | None
) -> None:
    """Fill `table` with `n` copies of its first row (an existing row as template)."""
    async with db.write() as tx:
        async with tx.conn.execute(f"PRAGMA table_info({table})") as cur:
            info = await cur.fetchall()
        cols = [r["name"] for r in info if not (r["pk"] and col is None)]
        sel = ", ".join(expr if c == col else f"t.{c}" for c in cols)
        await tx.conn.execute(
            f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {n})"
            f" INSERT INTO {table} ({', '.join(cols)})"
            f" SELECT {sel} FROM n, (SELECT * FROM {table} LIMIT 1) t"
        )


async def test_scale_batches(
    db: Database, target: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(db, MemorySecretStore())
    await clone(db, "tasks", 2 * manifest.BATCH, "id", "'bulk-' || i")
    await clone(db, "events", 5 * manifest.BATCH, None, None)
    store = MemorySecretStore()
    result = await build_export(
        db, settings_for(tmp_path / "src"), store, actor="admin:test",
        secrets_mode="none",
    )  # fmt: skip
    sizes: list[int] = []
    real = importer.insert_rows

    async def spy(conn, sql, columns, rows):
        sizes.append(len(rows))
        await real(conn, sql, columns, rows)

    monkeypatch.setattr(importer, "insert_rows", spy)
    report = await run_import(
        target, settings_for(tmp_path / "dst"), store, upload=result.path,
        passphrase=None, dry_run=False, actor="admin:test",
    )  # fmt: skip
    assert report["counts"]["tasks"] >= 2 * manifest.BATCH
    assert report["counts"]["events"] >= 5 * manifest.BATCH
    assert max(sizes) <= manifest.BATCH
