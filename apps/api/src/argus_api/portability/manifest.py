"""The zip layout: entry names, row encoding, errors (instance-export.spec.md 3.2)."""

import base64
import contextlib
import json
import re
from collections.abc import Generator
from typing import Any

from argus_api.errors import ConflictError, DomainError, ValidationFailedError

FORMAT = "argus-export"
FORMAT_VERSION = 1
MANIFEST = "manifest.json"
SECRETS = "secrets.enc"
MODEL_POLICY = "files/model-policy.json"
BATCH = 1000  # rows per read on export and per insert on import

_TABLE_ENTRY = re.compile(r"^data/([a-z_]+)\.ndjson$")


class ExportCorruptError(ValidationFailedError):
    code = "export_corrupt"


class ExportUnsafeError(ValidationFailedError):
    code = "export_unsafe_entry"


class FormatUnsupportedError(ValidationFailedError):
    code = "export_format_unsupported"


class ColumnUnknownError(ValidationFailedError):
    code = "export_column_unknown"


class NewerThanTargetError(ConflictError):
    code = "export_newer_than_target"


class TargetNotEmptyError(ConflictError):
    code = "target_not_empty"


class SecretConflictError(ConflictError):
    code = "secret_name_conflict"


class BusyError(ConflictError):
    code = "portability_busy"


class IntegrityFailedError(DomainError):
    status = 422
    code = "export_integrity_failed"


def table_entry(table: str) -> str:
    return f"data/{table}.ndjson"


def entry_table(name: str) -> str | None:
    m = _TABLE_ENTRY.match(name)
    return m.group(1) if m else None


def bytes_entry(key: str) -> str:
    return f"bytes/{key}"


def safe_key(key: str) -> bool:
    """A store-relative key: no absolute path, no `..`, no empty or backslash part."""
    if not key or key.startswith("/") or "\\" in key or "\x00" in key:
        return False
    return all(part not in ("", ".", "..") for part in key.split("/"))


def entry_allowed(name: str) -> bool:
    if name in (MANIFEST, SECRETS, MODEL_POLICY):
        return True
    if entry_table(name) is not None:
        return True
    return name.startswith("bytes/") and safe_key(name.removeprefix("bytes/"))


def _default(value: Any) -> Any:
    if isinstance(value, bytes | bytearray | memoryview):
        return {"$b64": base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError(f"not serialisable: {type(value).__name__}")


def encode_row(row: dict[str, Any]) -> bytes:
    return (
        json.dumps(row, sort_keys=True, default=_default, separators=(",", ":")) + "\n"
    ).encode()


def _revive(value: Any) -> Any:
    if isinstance(value, dict) and value.keys() == {"$b64"}:
        return base64.b64decode(value["$b64"])
    return value


def decode_row(line: bytes) -> dict[str, Any]:
    try:
        row = json.loads(line)
    except ValueError as exc:
        raise ExportCorruptError("a data row is not valid JSON") from exc
    if not isinstance(row, dict):
        raise ExportCorruptError("a data row is not an object")
    return {k: _revive(v) for k, v in row.items()}


_busy = False


@contextlib.contextmanager
def exclusive() -> Generator[None, None, None]:
    """One export or import at a time per process (single-node: one process)."""
    global _busy
    if _busy:
        raise BusyError("another export or import is running; try again when it ends")
    _busy = True
    try:
        yield
    finally:
        _busy = False
