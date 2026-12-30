"""Validate and apply an export zip (instance-export.spec.md 3.4-3.5)."""

import asyncio  # noqa: I001
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import zipfile
import zlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import aiosqlite

from argus_api import events, model_policy
from argus_api.config import Settings
from argus_api.conversations.attachments import store_key as attachment_key
from argus_api.artifacts import service as artifact_service
from argus_api.db import Database
from argus_api.errors import ConflictError, TooLargeError, ValidationFailedError
from argus_api.knowledge import service as knowledge
from argus_api.portability import crypto, manifest
from argus_api.portability.classification import EXPORTED_TABLES
from argus_api.portability.export import pk_columns, tmp_dir
from argus_api.secrets import (
    SecretStore,
    SecretStoreError,
    SopsSecretStore,
    ref_name,
)
from argus_api.settings import service as settings_svc

_MAX_ENTRIES = 5_000_000
_MAX_MANIFEST = 16 * 1024 * 1024
_EMPTY_CHECKS = ("tasks", "accounts", "integrations")
_READ_ERRORS = (zipfile.BadZipFile, zlib.error, OSError, EOFError)


class _DryRun(Exception):
    """Rolls the import transaction back after every check ran."""


class Package:
    """An opened export zip. Nothing is extracted; entries are read in streams."""

    def __init__(self, path: Path, max_uncompressed: int) -> None:
        try:
            self.zf = zipfile.ZipFile(path)
        except _READ_ERRORS as exc:
            raise manifest.ExportCorruptError("the file is not a zip archive") from exc
        infos = self.zf.infolist()
        if len(infos) > _MAX_ENTRIES:
            raise manifest.ExportUnsafeError("the archive has too many entries")
        seen: set[str] = set()
        total = 0
        for info in infos:
            name = info.filename
            if name in seen:
                raise manifest.ExportUnsafeError("the archive repeats an entry name")
            seen.add(name)
            if (
                info.is_dir()
                or stat.S_ISLNK(info.external_attr >> 16)
                or info.flag_bits & 0x1
                or not manifest.entry_allowed(name)
            ):
                raise manifest.ExportUnsafeError(
                    "the archive has an entry that is not allowed"
                )
            total += info.file_size
        if total > max_uncompressed:
            raise TooLargeError(
                "the archive declares more uncompressed data than the import limit",
                code="export_too_large",
            )
        self.names = seen
        self.manifest = self._manifest()

    def _manifest(self) -> dict[str, Any]:
        if manifest.MANIFEST not in self.names:
            raise manifest.ExportCorruptError("manifest.json is missing")
        if self.zf.getinfo(manifest.MANIFEST).file_size > _MAX_MANIFEST:
            raise manifest.ExportUnsafeError("manifest.json is too large")
        try:
            doc = json.loads(self.zf.read(manifest.MANIFEST))
        except (*_READ_ERRORS, ValueError) as exc:
            raise manifest.ExportCorruptError("manifest.json cannot be read") from exc
        if not isinstance(doc, dict):
            raise manifest.ExportCorruptError("manifest.json is not an object")
        return doc

    def close(self) -> None:
        self.zf.close()

    def check_manifest(self, target_version: int) -> None:
        doc = self.manifest
        if (
            doc.get("format") != manifest.FORMAT
            or doc.get("format_version") != manifest.FORMAT_VERSION
        ):
            raise manifest.FormatUnsupportedError(
                "this export format is not supported by this Argus"
            )
        version = doc.get("schema_version")
        if not isinstance(version, int) or isinstance(version, bool):
            raise manifest.ExportCorruptError("manifest schema_version is invalid")
        if version > target_version:
            raise manifest.NewerThanTargetError(
                f"the export is from schema {version}, this instance is at"
                f" {target_version}; upgrade the target first"
            )
        tables = doc.get("tables")
        if not isinstance(tables, dict):
            raise manifest.ExportCorruptError("manifest tables are invalid")
        for table, info in tables.items():
            if (
                table not in EXPORTED_TABLES
                or not isinstance(info, dict)
                or info.get("file") != manifest.table_entry(table)
                or info["file"] not in self.names
            ):
                raise manifest.ExportCorruptError("manifest lists a bad table entry")
        for name in self.names:
            table = manifest.entry_table(name)
            if table is not None and table not in tables:
                raise manifest.ExportCorruptError("the archive has an unlisted table")
        files = doc.get("files") or {}
        if set(files) != {n for n in self.names if n == manifest.MODEL_POLICY}:
            raise manifest.ExportCorruptError("manifest files do not match the archive")
        has_secrets = doc.get("secrets") is not None
        if has_secrets != (manifest.SECRETS in self.names):
            raise manifest.ExportCorruptError(
                "manifest secrets do not match the archive"
            )

    def _entry_digests(self) -> Iterator[tuple[str, str]]:
        doc = self.manifest
        expected: dict[str, str] = {
            info["file"]: info["sha256"] for info in doc["tables"].values()
        }
        for name, info in (doc.get("files") or {}).items():
            expected[name] = info["sha256"]
        if doc.get("secrets") is not None:
            expected[manifest.SECRETS] = doc["secrets"]["sha256"]
        for name, want in expected.items():
            digest = hashlib.sha256()
            with self.zf.open(name) as f:
                while chunk := f.read(1 << 20):
                    digest.update(chunk)
            yield want, digest.hexdigest()

    def verify(self) -> None:
        try:
            for want, got in self._entry_digests():
                if want != got:
                    raise manifest.ExportCorruptError(
                        "an entry does not match its checksum"
                    )
        except (*_READ_ERRORS, KeyError) as exc:
            raise manifest.ExportCorruptError("an entry cannot be read") from exc

    def read(self, name: str) -> bytes:
        with self.zf.open(name) as f:
            return f.read()

    def iter_batches(self, table: str) -> Iterator[list[dict[str, Any]]]:
        count = 0
        batch: list[dict[str, Any]] = []
        try:
            with self.zf.open(manifest.table_entry(table)) as f:
                for line in f:
                    if not line.strip():
                        continue
                    batch.append(manifest.decode_row(line))
                    if len(batch) >= manifest.BATCH:
                        count += len(batch)
                        yield batch
                        batch = []
        except _READ_ERRORS as exc:
            raise manifest.ExportCorruptError("an entry cannot be read") from exc
        count += len(batch)
        if batch:
            yield batch
        if count != self.manifest["tables"][table]["rows"]:
            raise manifest.ExportCorruptError("a table row count does not match")

    async def batches(self, table: str) -> AsyncIterator[list[dict[str, Any]]]:
        it: Iterator[list[dict[str, Any]]] = self.iter_batches(table)
        while True:
            batch = await asyncio.to_thread(next, it, None)
            if batch is None:
                break
            yield cast(list[dict[str, Any]], batch)


@dataclass
class _Column:
    notnull: bool
    has_default: bool
    pk: bool


async def target_schema(
    conn: aiosqlite.Connection, tables: list[str]
) -> dict[str, dict[str, _Column]]:
    out: dict[str, dict[str, _Column]] = {}
    for table in tables:
        async with conn.execute(f'PRAGMA table_info("{table}")') as cur:
            info = list(await cur.fetchall())
        if not info:
            raise manifest.ColumnUnknownError(f"the target has no table {table}")
        out[table] = {
            r["name"]: _Column(
                bool(r["notnull"]), r["dflt_value"] is not None, bool(r["pk"])
            )
            for r in info
        }
    return out


def check_columns(
    table: str,
    keys: frozenset[str],
    columns: dict[str, _Column],
    seen: set[frozenset[str]],
) -> None:
    if keys in seen:
        return
    unknown = sorted(keys - columns.keys())
    if unknown:
        raise manifest.ColumnUnknownError(
            f"{table} has a column the target lacks: {unknown[0]}"
        )
    for name, col in columns.items():
        if name not in keys and col.notnull and not col.has_default and not col.pk:
            raise ValidationFailedError(
                f"{table}.{name} is required by the target and absent from the export",
                code="export_column_missing",
            )
    seen.add(keys)


async def target_state(conn: aiosqlite.Connection) -> tuple[int, list[str]]:
    """(schema version, tables that make the target non-empty)."""
    async with conn.execute("PRAGMA user_version") as cur:
        row = await cur.fetchone()
    version = row[0] if row else 0
    busy: list[str] = []
    for table in _EMPTY_CHECKS:
        async with conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1') as cur:  # noqa: S608
            if await cur.fetchone():
                busy.append(table)
    async with conn.execute(
        "SELECT 1 FROM projects WHERE slug != 'global' LIMIT 1"
    ) as cur:
        if await cur.fetchone():
            busy.append("projects")
    return version, busy


def check_store_writable(store: SecretStore, *, store_ok: bool) -> None:
    if not store_ok:
        raise SecretStoreError("the secret store failed to load; fix it first")
    if isinstance(store, SopsSecretStore):
        if not store.path.exists() and not os.environ.get("SOPS_AGE_RECIPIENTS"):
            raise SecretStoreError(
                f"{store.path} does not exist yet; set SOPS_AGE_RECIPIENTS to the"
                " age public key(s) to encrypt it to",
                code="secret_store_not_configured",
            )
        if shutil.which(store.sops) is None:
            raise SecretStoreError(f"sops binary not found: {store.sops}")


def validate_setting(scope: str, key: str, text: str) -> None:
    try:
        value = json.loads(text)
        if key == settings_svc.MODELS_KEY:
            model_policy.validate_partial(value)
        else:
            settings_svc._normalize(key, value)
    except (ValueError, ValidationFailedError) as exc:
        raise ValidationFailedError(
            f"setting {key} in scope {scope} is not valid on this instance",
            code="export_setting_invalid",
        ) from exc


@dataclass
class _Plan:
    """What the import changed (or would change); becomes the report."""

    counts: dict[str, int] = field(default_factory=dict)
    requeued: list[dict[str, Any]] = field(default_factory=list)
    pools_zeroed: list[dict[str, Any]] = field(default_factory=list)
    routines_disabled: list[dict[str, Any]] = field(default_factory=list)
    orchestrator_enabled: bool = False
    forge_integrations: int = 0
    account_refs: set[str] = field(default_factory=set)


def _resolve_env(row: dict[str, Any], inline: dict[str, str]) -> None:
    text = row.get("config")
    if not isinstance(text, str) or "$secret" not in text:
        return

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if node.keys() == {"$secret"}:
                return inline.get(node["$secret"])
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    row["config"] = json.dumps(walk(json.loads(text)))


def normalise(
    table: str, row: dict[str, Any], plan: _Plan, inline: dict[str, str]
) -> None:
    """Spec 3.5: the imported instance is inert and claims nothing."""
    if table in ("accounts", "integrations", "pools"):
        _resolve_env(row, inline)
    if table == "tasks" and row["state"] == "claimed":
        plan.requeued.append({"id": row["id"], "from_attempt": row["attempt"]})
        row["state"] = "ready"
        row["assignee_agent_id"] = None
        row["lease_expires_at"] = None
    elif table == "task_attempts":
        row["native_session"] = None
        row["checkpoint_state"] = None
    elif table == "conversations":
        row["session_ref"] = None
    elif table == "pools" and row["desired_replicas"]:
        plan.pools_zeroed.append(
            {"name": row["name"], "desired_replicas": row["desired_replicas"]}
        )
        row["desired_replicas"] = 0
    elif table == "routines" and row["enabled"]:
        plan.routines_disabled.append({"id": row["id"], "slug": row["slug"]})
        row["enabled"] = 0
    elif table == "integrations" and row["kind"] == "forge":
        plan.forge_integrations += 1
    elif table == "accounts":
        for col in ("secret_ref", "admin_secret_ref"):
            if row.get(col) and (name := ref_name(row[col])):
                plan.account_refs.add(name)
    elif table == "settings" and row["key"] == "orchestrator.enabled":
        plan.orchestrator_enabled = json.loads(row["value"]) is True
    elif table == "settings" and row["key"] == settings_svc.MERGE_QUEUE_KEY:
        value = json.loads(row["value"])
        if value.get("mode") == "land":  # its credential is not in the export
            row["value"] = json.dumps({**value, "mode": "shadow"})


def _insert_sql(table: str, columns: list[str], pk: list[str]) -> str:
    cols = ", ".join(f'"{c}"' for c in columns)
    marks = ", ".join("?" for _ in columns)
    rest = [c for c in columns if c not in pk]
    target = ", ".join(f'"{c}"' for c in pk)
    action = (
        "DO UPDATE SET " + ", ".join(f'"{c}" = excluded."{c}"' for c in rest)
        if rest
        else "DO NOTHING"
    )
    return f'INSERT INTO "{table}" ({cols}) VALUES ({marks}) ON CONFLICT ({target}) {action}'  # noqa: S608


async def insert_rows(
    conn: aiosqlite.Connection, sql: str, columns: list[str], rows: list[dict[str, Any]]
) -> None:
    """One batch of at most `manifest.BATCH` rows."""
    await conn.executemany(sql, [tuple(r[c] for c in columns) for r in rows])


async def _rebuild_index(tx: Any) -> None:
    await tx.conn.execute("DELETE FROM knowledge_fts")
    async with tx.conn.execute(
        "SELECT id FROM knowledge_pages WHERE state = 'active'"
    ) as cur:
        ids = [r["id"] for r in await cur.fetchall()]
    for page_id in ids:
        rev = await knowledge._current_revision(tx.conn, page_id)
        await knowledge._index(tx, page_id, knowledge._content(rev))


@dataclass
class _Undo:
    """What the import created outside the database, to remove on failure."""

    secrets: list[str] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    dirs: list[Path] = field(default_factory=list)
    policy_path: Path | None = None
    policy_before: bytes | None = None
    policy_written: bool = False
    stage: Path | None = None

    async def run(self, store: SecretStore) -> None:
        for name in reversed(self.secrets):
            with contextlib.suppress(Exception):  # report the original failure
                await store.delete(name)
        for path in reversed(self.files):
            path.unlink(missing_ok=True)
        for path in reversed(self.dirs):
            with contextlib.suppress(OSError):
                path.rmdir()
        if self.policy_written and self.policy_path is not None:
            if self.policy_before is None:
                self.policy_path.unlink(missing_ok=True)
            else:
                self.policy_path.write_bytes(self.policy_before)
        self.cleanup()

    def cleanup(self) -> None:
        if self.stage is not None:
            shutil.rmtree(self.stage, ignore_errors=True)


def _stage_bytes(
    pkg: Package, expected: dict[str, tuple[str, int]], stage: Path | None
) -> int:
    """Check each bytes entry against its row's sha256 and size; copy it into
    `stage` unless this is a dry run."""
    total = 0
    for name in sorted(n for n in pkg.names if n.startswith("bytes/")):
        key = name.removeprefix("bytes/")
        want = expected.get(key)
        if want is None:
            raise manifest.ExportCorruptError("a file has no row in the archive")
        digest, size = hashlib.sha256(), 0
        out = None
        if stage is not None:
            dest = stage / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            out = dest.open("wb")
        try:
            with pkg.zf.open(name) as f:
                while chunk := f.read(1 << 20):
                    digest.update(chunk)
                    size += len(chunk)
                    if out is not None:
                        out.write(chunk)
        except _READ_ERRORS as exc:
            raise manifest.ExportCorruptError("a file cannot be read") from exc
        finally:
            if out is not None:
                out.close()
        if (digest.hexdigest(), size) != want:
            raise manifest.ExportCorruptError("a file does not match its row")
        total += size
    return total


def _promote(stage: Path, root: Path, undo: _Undo) -> int:
    moved = 0
    for path in sorted(p for p in stage.rglob("*") if p.is_file()):
        rel = path.relative_to(stage)
        final = root / rel
        if final.exists():
            continue  # never overwrite a file the target already has
        missing = [p for p in reversed(final.parents) if p != root and not p.exists()]
        final.parent.mkdir(parents=True, exist_ok=True)
        undo.dirs.extend(missing)
        shutil.move(path, final)
        undo.files.append(final)
        moved += 1
    return moved


async def _artifact_keys(pkg: Package, tables: list[str]) -> dict[str, tuple[str, int]]:
    expected: dict[str, tuple[str, int]] = {}
    if "artifacts" in tables:
        async for batch in pkg.batches("artifacts"):
            for r in batch:
                key = artifact_service.key(r["task_id"], r["attempt"], r["name"])
                expected[key] = (r["sha256"], r["size"])
    if "message_attachments" in tables:
        async for batch in pkg.batches("message_attachments"):
            for r in batch:
                expected[attachment_key(r["conversation_id"], r["id"])] = (
                    r["sha256"],
                    r["size"],
                )
    return expected


async def run_import(
    db: Database,
    settings: Settings,
    store: SecretStore,
    *,
    upload: Path,
    passphrase: str | None,
    dry_run: bool,
    actor: str,
    store_ok: bool = True,
    proxy_on: bool = False,
    reload_secrets: Any = None,
) -> dict[str, Any]:
    pkg = await asyncio.to_thread(Package, upload, settings.import_max_bytes)
    undo = _Undo()
    try:
        return await _run(
            pkg, undo, db, settings, store, passphrase, dry_run, actor,
            store_ok, proxy_on, reload_secrets,
        )  # fmt: skip
    except BaseException:
        await undo.run(store)
        raise
    finally:
        undo.cleanup()
        pkg.close()


async def _run(
    pkg: Package,
    undo: _Undo,
    db: Database,
    settings: Settings,
    store: SecretStore,
    passphrase: str | None,
    dry_run: bool,
    actor: str,
    store_ok: bool,
    proxy_on: bool,
    reload_secrets: Any,
) -> dict[str, Any]:
    # (1) the zip, the manifest, the checksums and the passphrase
    async with db.read() as conn:
        version, busy = await target_state(conn)
    await asyncio.to_thread(pkg.check_manifest, version)
    if busy:
        raise manifest.TargetNotEmptyError(
            "the target already has data; import into a fresh data dir",
            details=busy,
        )
    await asyncio.to_thread(pkg.verify)
    doc = pkg.manifest
    store_docs: dict[str, dict[str, Any]] = {}
    inline: dict[str, str] = {}
    if doc.get("secrets") is not None:
        if not passphrase:
            raise crypto.BadPassphraseError(
                "this export is encrypted; a passphrase is needed"
            )
        blob = await asyncio.to_thread(pkg.read, manifest.SECRETS)
        payload = await asyncio.to_thread(crypto.open_envelope, passphrase, blob)
        store_docs = payload.get("store") or {}
        inline = payload.get("inline") or {}
    tables = [t for t in EXPORTED_TABLES if t in doc["tables"]]

    # (2) the target: schema, secret store, name conflicts, every row's columns
    if store_docs:
        check_store_writable(store, store_ok=store_ok)
        clashes = [
            n
            for n, d in store_docs.items()
            if (cur := store.get(n)) is not None and cur != d
        ]
        if clashes:
            raise manifest.SecretConflictError(
                f"{len(clashes)} secret names already exist with different values"
            )
    async with db.read() as conn:
        schema = await target_schema(conn, tables)
        pks = {t: (await pk_columns(conn, t))[0] for t in tables}
    for table in tables:
        seen: set[frozenset[str]] = set()
        async for batch in pkg.batches(table):
            for row in batch:
                check_columns(table, frozenset(row), schema[table], seen)
                if table == "settings":
                    validate_setting(row["scope"], row["key"], row["value"])
    policy_state = "absent"
    policy: Any = None
    if manifest.MODEL_POLICY in pkg.names:
        policy = model_policy.validate(
            json.loads(await asyncio.to_thread(pkg.read, manifest.MODEL_POLICY))
        )
        policy_state = (
            "skipped_env_locked" if model_policy._env() is not None else "applied"
        )
    expected = await _artifact_keys(pkg, tables)
    undo.stage = tmp_dir(settings) / f"import-{uuid4().hex}"

    # (3)-(4) credentials and files, both reversible
    await asyncio.to_thread(
        _stage_bytes, pkg, expected, None if dry_run else undo.stage
    )
    if not dry_run:
        for name, value in store_docs.items():
            if store.get(name) is None:
                await store.put(name, value)
                undo.secrets.append(name)

    # (5)-(7) one write transaction; the target is empty, so it may be long
    plan = _Plan(counts={})
    try:
        async with db.write() as tx:
            await tx.conn.execute("PRAGMA defer_foreign_keys = ON")
            for table in tables:
                columns = list(schema[table])
                sql = None
                async for batch in pkg.batches(table):
                    cols = [c for c in columns if c in batch[0]]
                    sql = _insert_sql(table, cols, pks[table])
                    for row in batch:
                        normalise(table, row, plan, inline)
                    try:
                        await insert_rows(tx.conn, sql, cols, batch)
                    except sqlite3.IntegrityError as exc:
                        raise ConflictError(
                            f"{table} conflicts with data already in the target",
                            code="import_conflict",
                        ) from exc
                plan.counts[table] = doc["tables"][table]["rows"]
            await _rebuild_index(tx)
            async with tx.conn.execute("PRAGMA foreign_key_check") as cur:
                bad = list(await cur.fetchall())
            if bad:
                raise manifest.IntegrityFailedError(
                    "the export has rows that reference missing rows",
                    details=sorted({r[0] for r in bad}),
                )
            for item in plan.requeued:
                await events.record(
                    tx, actor, "task", item["id"], "task.import_requeued",
                    {"from_attempt": item["from_attempt"]},
                )  # fmt: skip
            if not dry_run:
                await _reconcile(tx, store)
                _promote_files(undo, settings)
                if policy_state == "applied":
                    _apply_policy(settings, policy, undo)
            await events.record(
                tx, actor, "instance", "local", "instance.imported",
                {
                    "tables": len(plan.counts),
                    "rows": sum(plan.counts.values()),
                    "secret_entries": len(store_docs) + len(inline),
                    "requeued": len(plan.requeued),
                },
            )  # fmt: skip
            if dry_run:
                raise _DryRun
    except _DryRun:
        pass
    # (8) the same reload /api/admin/secrets/reload runs
    warnings = list(doc.get("warnings") or [])
    if not dry_run and reload_secrets is not None:
        try:
            await reload_secrets()
        except Exception:
            warnings.append("the secret reload failed after import; run it by hand")
    missing = len(plan.account_refs - set(store_docs) - store.names())
    if missing:
        warnings.append(
            f"{missing} accounts stay disabled until their credentials are set"
        )
    if plan.requeued:
        warnings.append(f"{len(plan.requeued)} claimed tasks were requeued as ready")
    activate: list[dict[str, Any]] = [
        {
            "kind": "pool",
            "id": p["name"],
            "detail": f"desired_replicas {p['desired_replicas']}",
        }
        for p in plan.pools_zeroed
    ] + [
        {"kind": "routine", "id": r["id"], "detail": r["slug"]}
        for r in plan.routines_disabled
    ]
    if plan.orchestrator_enabled:
        activate.append(
            {
                "kind": "orchestrator",
                "id": "orchestrator.enabled",
                "detail": "enabled as exported",
            }
        )
    return {
        "dry_run": dry_run,
        "source": {
            "argus_version": doc.get("argus_version"),
            "schema_version": doc["schema_version"],
            "created_at": doc.get("created_at"),
        },
        "counts": plan.counts,
        "secret_entries": len(store_docs) + len(inline),
        "warnings": warnings,
        "requeued_tasks": [i["id"] for i in plan.requeued],
        "activate": activate,
        "model_policy": policy_state,
        "restart_required": plan.forge_integrations > 0 and proxy_on,
    }


async def _reconcile(tx: Any, store: SecretStore) -> None:
    from argus_api.accounts import service as accounts

    await accounts.reconcile_secrets(tx, store)


def _promote_files(undo: _Undo, settings: Settings) -> None:
    if undo.stage is not None and undo.stage.exists():
        _promote(undo.stage, settings.artifacts_dir, undo)


def _apply_policy(settings: Settings, policy: Any, undo: _Undo) -> None:
    path = settings.model_policy_path
    undo.policy_path = path
    undo.policy_before = path.read_bytes() if path.exists() else None
    undo.policy_written = True
    model_policy._write(path, policy)
