"""Admin REST for instance export and import (instance-export.spec.md 3.1)."""

import asyncio
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, SecretStr
from python_multipart.multipart import MultipartParser, parse_options_header

from argus_api.admin.routes import reload_secret_store
from argus_api.deps import AdminDep, DbDep, SecretsDep, SettingsDep
from argus_api.errors import DomainError, TooLargeError, ValidationFailedError
from argus_api.portability import manifest
from argus_api.portability.export import build_export, tmp_dir
from argus_api.portability.import_ import run_import

router = APIRouter(prefix="/admin", tags=["admin"])

_MAX_PASSPHRASE = 4096


class ExportSecrets(BaseModel):
    mode: str = Field(default="passphrase", pattern="^(passphrase|none)$")
    passphrase: SecretStr | None = None


class ExportRequest(BaseModel):
    history: bool = True
    bytes: bool = False
    secrets: ExportSecrets = ExportSecrets()


class ActivateItem(BaseModel):
    kind: str
    id: str
    detail: str


class ImportSource(BaseModel):
    argus_version: str | None
    schema_version: int
    created_at: str | None


class ImportReport(BaseModel):
    dry_run: bool
    source: ImportSource
    counts: dict[str, int]
    secret_entries: int
    warnings: list[str]
    requeued_tasks: list[str]
    activate: list[ActivateItem]
    model_policy: str
    restart_required: bool


@router.post(
    "/export",
    response_class=FileResponse,
    responses={200: {"content": {"application/zip": {}}}},
)
async def export_instance(
    body: ExportRequest,
    db: DbDep,
    settings: SettingsDep,
    secrets: SecretsDep,
    caller: AdminDep,
    background: BackgroundTasks,
) -> FileResponse:
    """One versioned zip of this instance's state, for `POST /admin/import` on
    another instance. Secrets are encrypted with the passphrase; the file is
    streamed from a 0600 spool that is deleted after the response."""
    with manifest.exclusive():
        result = await build_export(
            db,
            settings,
            secrets,
            actor=caller.actor,
            history=body.history,
            include_bytes=body.bytes,
            secrets_mode=body.secrets.mode,
            passphrase=body.secrets.passphrase.get_secret_value()
            if body.secrets.passphrase
            else None,
        )
    background.add_task(result.path.unlink, missing_ok=True)
    return FileResponse(
        result.path,
        media_type="application/zip",
        filename=result.filename,
        background=background,
    )


async def _receive(request: Request, dest: Path, limit: int) -> str | None:
    """Stream the multipart body: `file` to `dest`, `passphrase` into memory."""
    ctype, params = parse_options_header(request.headers.get("content-type", ""))
    boundary = params.get(b"boundary")
    if ctype != b"multipart/form-data" or not boundary:
        raise ValidationFailedError(
            "send multipart/form-data with a file part", code="import_bad_upload"
        )
    state: dict[str, Any] = {"name": None, "size": 0, "file": False, "pass": b""}
    out = dest.open("wb")
    headers: dict[bytes, bytes] = {}
    field = b""

    def on_header_field(data: bytes, start: int, end: int) -> None:
        nonlocal field
        field += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        headers[field.lower()] = headers.get(field.lower(), b"") + data[start:end]

    def on_header_end() -> None:
        nonlocal field
        field = b""

    def on_headers_finished() -> None:
        _, opts = parse_options_header(headers.get(b"content-disposition", b""))
        state["name"] = opts.get(b"name", b"").decode()
        if state["name"] == "file":
            state["file"] = True

    def on_part_data(data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if state["name"] == "file":
            state["size"] += len(chunk)
            if state["size"] > limit:
                raise TooLargeError(
                    "the upload is larger than ARGUS_IMPORT_MAX_BYTES",
                    code="export_too_large",
                )
            out.write(chunk)
        elif state["name"] == "passphrase":
            state["pass"] += chunk
            if len(state["pass"]) > _MAX_PASSPHRASE:
                raise ValidationFailedError(
                    "the passphrase is too long", code="import_bad_upload"
                )

    def on_part_end() -> None:
        headers.clear()
        state["name"] = None

    parser = MultipartParser(
        boundary,
        {
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
            "on_headers_finished": on_headers_finished,
            "on_part_data": on_part_data,
            "on_part_end": on_part_end,
        },
    )
    try:
        async for chunk in request.stream():
            await asyncio.to_thread(parser.write, chunk)
        parser.finalize()
    except DomainError:
        raise
    except Exception as exc:
        raise ValidationFailedError(
            "the upload is not valid multipart", code="import_bad_upload"
        ) from exc
    finally:
        out.close()
    if not state["file"]:
        raise ValidationFailedError(
            "the file part is missing", code="import_bad_upload"
        )
    return state["pass"].decode() if state["pass"] else None


@router.post("/import")
async def import_instance(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    secrets: SecretsDep,
    caller: AdminDep,
    dry_run: bool = False,
) -> ImportReport:
    """Load an export zip into this empty instance (multipart `file`, optional
    `passphrase`). `dry_run=true` runs every check and writes nothing."""
    upload = tmp_dir(settings) / f"upload-{uuid4().hex}.zip"
    os.close(os.open(upload, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        with manifest.exclusive():
            passphrase = await _receive(request, upload, settings.import_max_bytes)
            report = await run_import(
                db,
                settings,
                secrets,
                upload=upload,
                passphrase=passphrase,
                dry_run=dry_run,
                actor=caller.actor,
                store_ok=getattr(request.app.state, "secrets_ok", True),
                proxy_on=bool(settings.credential_proxy_bind),
                reload_secrets=lambda: reload_secret_store(request.app, db, secrets),
            )
    finally:
        upload.unlink(missing_ok=True)
    return ImportReport(**report)
