"""Build the export zip (instance-export.spec.md 3.2, 3.8)."""

import asyncio
import hashlib
import json
import os
import re
import zipfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

from argus_api import events, model_policy, ops
from argus_api.artifacts import service as artifact_service
from argus_api.config import Settings
from argus_api.conversations.attachments import store_key as attachment_key
from argus_api.db import Database, ts
from argus_api.errors import ValidationFailedError
from argus_api.portability import crypto, manifest
from argus_api.portability.classification import (
    EXPORTED_TABLES,
    NEVER_FILES,
    NEVER_TABLES,
    SYSTEM_POOL,
    tables_for,
)
from argus_api.secrets import SecretStore, ref_name

_SECRET_KEY = re.compile(r"(?i)(token|secret|key|password|credential)")
_ENV_OWNERS = {"accounts": "id", "integrations": "id", "pools": "name"}


@dataclass
class ExportResult:
    path: Path
    filename: str
    tables: dict[str, int]
    secret_entries: int
    warnings: list[str] = field(default_factory=list)


def tmp_dir(settings: Settings) -> Path:
    path = settings.data_dir / "tmp"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


async def pk_columns(
    conn: aiosqlite.Connection, table: str
) -> tuple[list[str], list[str]]:
    """(primary key columns in key order, all columns)."""
    async with conn.execute(f'PRAGMA table_info("{table}")') as cur:
        info = await cur.fetchall()
    pk = [
        r["name"] for r in sorted((r for r in info if r["pk"]), key=lambda r: r["pk"])
    ]
    return pk, [r["name"] for r in info]


async def table_batches(
    conn: aiosqlite.Connection, table: str, where: str | None = None
) -> AsyncIterator[list[dict[str, Any]]]:
    """Rows of one table in primary-key order, `BATCH` at a time (keyset paging,
    so no table is ever held in memory)."""
    pk, _ = await pk_columns(conn, table)
    order = ", ".join(f'"{c}"' for c in pk)
    marks = ", ".join("?" for _ in pk)
    after: list[Any] | None = None
    while True:
        conds = [f"({where})"] if where else []
        if after is not None:
            conds.append(f"({order}) > ({marks})")
        sql = f'SELECT * FROM "{table}"'  # noqa: S608
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += f" ORDER BY {order} LIMIT {manifest.BATCH}"
        async with conn.execute(sql, after or ()) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        if not rows:
            return
        yield rows
        after = [rows[-1][c] for c in pk]
        if len(rows) < manifest.BATCH:
            return


def _walk_env(
    node: Any, path: str, found: dict[str, str], mode: str, nulled: list[str]
) -> None:
    """Replace secret-looking values under any `env` object, in place."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "env" and isinstance(value, dict):
                for name, v in value.items():
                    if isinstance(v, str) and v and _SECRET_KEY.search(name):
                        if mode == "passphrase":
                            ref = f"{path}/env/{name}"
                            found[ref] = v
                            value[name] = {"$secret": ref}
                        else:
                            value[name] = None
                            nulled.append(f"{path}/env/{name}")
            else:
                _walk_env(value, f"{path}/{key}", found, mode, nulled)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            _walk_env(item, f"{path}/{i}", found, mode, nulled)


def extract_env_secrets(
    table: str, row: dict[str, Any], mode: str, found: dict[str, str], nulled: list[str]
) -> None:
    owner = row[_ENV_OWNERS[table]]
    for col in ("config",):
        text = row.get(col)
        if not isinstance(text, str):
            continue
        try:
            doc = json.loads(text)
        except ValueError:
            continue
        before = len(found) + len(nulled)
        _walk_env(doc, f"{table}/{owner}/{col}", found, mode, nulled)
        if len(found) + len(nulled) != before:
            row[col] = json.dumps(doc)


class _Zip:
    """Sequential zip writer; blocking work runs in a thread."""

    def __init__(self, path: Path) -> None:
        self.zf = zipfile.ZipFile(
            path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=3,
            allowZip64=True,
        )

    async def write_entry(
        self, name: str, chunks: AsyncIterator[bytes]
    ) -> tuple[str, int]:
        """Stream chunks into one entry; returns (sha256, size)."""
        digest, size = hashlib.sha256(), 0
        w = await asyncio.to_thread(self.zf.open, name, "w", force_zip64=True)
        try:
            async for chunk in chunks:
                digest.update(chunk)
                size += len(chunk)
                await asyncio.to_thread(w.write, chunk)
        finally:
            await asyncio.to_thread(w.close)
        return digest.hexdigest(), size

    async def write_bytes(self, name: str, data: bytes) -> str:
        async def one() -> AsyncIterator[bytes]:
            yield data

        sha, _ = await self.write_entry(name, one())
        return sha

    async def write_file(self, path: Path, name: str) -> None:
        await asyncio.to_thread(self.zf.write, path, name)

    async def close(self) -> None:
        await asyncio.to_thread(self.zf.close)


def _mode_name(mode: str) -> str:
    return "passphrase" if mode == "passphrase" else "none"


async def build_export(
    db: Database,
    settings: Settings,
    secrets: SecretStore,
    *,
    actor: str,
    history: bool = True,
    include_bytes: bool = False,
    secrets_mode: str = "passphrase",
    passphrase: str | None = None,
) -> ExportResult:
    if secrets_mode not in ("passphrase", "none"):
        raise ValidationFailedError("secrets.mode is passphrase or none")
    if include_bytes and not history:
        raise ValidationFailedError("bytes needs history: the files belong to history")
    if secrets_mode == "passphrase":
        crypto.check_passphrase(passphrase)
    tables = tables_for(history=history, include_bytes=include_bytes)
    spool = tmp_dir(settings) / f"export-{uuid4().hex}.zip"
    os.close(os.open(spool, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        return await _build(
            db, settings, secrets, spool, tables, actor, history, include_bytes,
            secrets_mode, passphrase,
        )  # fmt: skip
    except BaseException:
        spool.unlink(missing_ok=True)
        raise


async def _build(
    db: Database,
    settings: Settings,
    secrets: SecretStore,
    spool: Path,
    tables: tuple[str, ...],
    actor: str,
    history: bool,
    include_bytes: bool,
    secrets_mode: str,
    passphrase: str | None,
) -> ExportResult:
    zw = _Zip(spool)
    warnings: list[str] = []
    table_info: dict[str, dict[str, Any]] = {}
    refs: set[str] = set()
    inline: dict[str, str] = {}
    nulled: list[str] = []
    byte_keys: list[tuple[str, str, int]] = []  # key, sha256, size
    claimed = 0
    try:
        async with db.snapshot() as snap:
            created_at = ts(snap.now)
            for table in tables:
                where = None
                if table == "pools":
                    where = f"system IS NULL OR system != '{SYSTEM_POOL}'"

                async def chunks(table=table, where=where) -> AsyncIterator[bytes]:
                    nonlocal claimed
                    async for batch in table_batches(snap.conn, table, where):
                        out = bytearray()
                        for row in batch:
                            if table in _ENV_OWNERS:
                                extract_env_secrets(
                                    table, row, secrets_mode, inline, nulled
                                )
                            if table in ("accounts", "integrations"):
                                for col in ("secret_ref", "admin_secret_ref"):
                                    ref = row.get(col)
                                    if ref and (name := ref_name(ref)):
                                        refs.add(name)
                            if not history and table == "routines":
                                row["last_task_id"] = None
                            if not history and table == "task_drafts":
                                row["published_task_id"] = None
                            if table == "tasks" and row["state"] == "claimed":
                                claimed += 1
                            if table == "artifacts":
                                byte_keys.append(
                                    (
                                        artifact_service.key(
                                            row["task_id"], row["attempt"], row["name"]
                                        ),
                                        row["sha256"],
                                        row["size"],
                                    )
                                )
                            if table == "message_attachments":
                                byte_keys.append(
                                    (
                                        attachment_key(
                                            row["conversation_id"], row["id"]
                                        ),
                                        row["sha256"],
                                        row["size"],
                                    )
                                )
                            out += manifest.encode_row(row)
                        yield bytes(out)

                sha, _ = await zw.write_entry(manifest.table_entry(table), chunks())
                count = await _count(snap.conn, table, where)
                table_info[table] = {
                    "rows": count,
                    "sha256": sha,
                    "file": manifest.table_entry(table),
                }
            user_version = await _user_version(snap.conn)

        files: dict[str, dict[str, str]] = {}
        policy = _policy_file(settings, warnings)
        if policy is not None:
            files[manifest.MODEL_POLICY] = {
                "sha256": await zw.write_bytes(manifest.MODEL_POLICY, policy)
            }

        secret_info: dict[str, Any] | None = None
        entries = 0
        if secrets_mode == "passphrase":
            store_docs: dict[str, Any] = {}
            for name in sorted(refs):
                doc = secrets.get(name)
                if doc is None:
                    warnings.append("a referenced credential was missing in the source")
                else:
                    store_docs[name] = doc
            payload = {"store": store_docs, "inline": inline}
            blob = crypto.seal(passphrase or "", payload)
            entries = len(store_docs) + len(inline)
            secret_info = {
                "entries": entries,
                "kdf": "scrypt",
                "sha256": await zw.write_bytes(manifest.SECRETS, blob),
            }
        else:
            excluded = len(refs) + len(nulled)
            if excluded:
                warnings.append(
                    f"{excluded} credentials were left out; re-enter them after import"
                )

        total_size = 0
        files_added = 0
        if include_bytes:
            store_root = settings.artifacts_dir
            for key, _sha, size in byte_keys:
                path = store_root / key
                if path.is_symlink() or not path.is_file():
                    warnings.append("an artifact or attachment file was missing")
                    continue
                await zw.write_file(path, manifest.bytes_entry(key))
                total_size += size
                files_added += 1
        elif byte_keys:
            warnings.append(
                f"{len(byte_keys)} artifact and attachment files are not in this export"
            )
        if claimed:
            warnings.append(f"{claimed} tasks were claimed at export time")
        if not history:
            warnings.append("history was left out: tasks, events, usage and chat")

        doc = {
            "format": manifest.FORMAT,
            "format_version": manifest.FORMAT_VERSION,
            "argus_version": ops.VERSION,
            "schema_version": user_version,
            "created_at": created_at,
            "created_by": actor,
            "options": {
                "history": history,
                "bytes": include_bytes,
                "secrets": _mode_name(secrets_mode),
            },
            "tables": table_info,
            "files": files,
            "secrets": secret_info,
            "bytes": {"files": files_added, "total_size": total_size},
            "excluded": sorted(
                {*NEVER_TABLES, *NEVER_FILES, *(set(EXPORTED_TABLES) - set(tables))}
            ),
            "warnings": warnings,
        }
        await zw.write_bytes(
            manifest.MANIFEST, json.dumps(doc, indent=2, sort_keys=True).encode()
        )
    finally:
        await zw.close()

    filename = (
        f"argus-export-{created_at[:19].replace('-', '').replace(':', '')}Z"
        f"-v{ops.VERSION}.zip"
    )
    async with db.write() as tx:
        await events.record(
            tx,
            actor,
            "instance",
            "local",
            "instance.exported",
            {
                "history": history,
                "bytes": include_bytes,
                "secrets": _mode_name(secrets_mode),
                "tables": len(table_info),
                "rows": sum(t["rows"] for t in table_info.values()),
                "secret_entries": entries,
            },
        )
    return ExportResult(
        spool,
        filename,
        {t: i["rows"] for t, i in table_info.items()},
        entries,
        warnings,
    )


async def _count(conn: aiosqlite.Connection, table: str, where: str | None) -> int:
    sql = f'SELECT count(*) FROM "{table}"' + (f" WHERE {where}" if where else "")  # noqa: S608
    async with conn.execute(sql) as cur:
        row = await cur.fetchone()
    return row[0] if row else 0


async def _user_version(conn: aiosqlite.Connection) -> int:
    async with conn.execute("PRAGMA user_version") as cur:
        row = await cur.fetchone()
    return row[0] if row else 0


def _policy_file(settings: Settings, warnings: list[str]) -> bytes | None:
    """The global `models` setting lives in model-policy.json, not in `settings`."""
    path = settings.model_policy_path
    if not path.exists():
        return None
    try:
        current = model_policy._read(path)
    except ValidationFailedError:
        warnings.append("model-policy.json is not valid and was left out")
        return None
    if current.source == "env":
        warnings.append("ARGUS_MODEL_POLICY overrides model-policy.json; file left out")
        return None
    policy = {
        s: getattr(current, s)
        for s in (*model_policy.SCOPES, *model_policy.OPTIONAL_SCOPES)
        if getattr(current, s) is not None
    }
    return (json.dumps(policy, indent=2) + "\n").encode()
