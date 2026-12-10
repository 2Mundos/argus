"""Host side of `argus-task attach` (task helpers spec 3.10): the file bridge in
`spool.py` with the artifact upload as its `store`. The receipt names the artifact the
host recorded."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._common import Clock
from .spool import (
    Bridge,
    Parsed,
    Refusal,
    SpoolRelay,
    SpoolRequest,
    Store,
    parse_request,
    reset_spool,
)
from .spool import Stored as AttachStored

# Bridge files in the group directory; keep in step with argus-task.mjs.
ATTACH_REQUESTS_FILE = "argus-task-attach.jsonl"
ATTACH_RECEIPTS_FILE = "argus-task-attach-receipts.jsonl"
ATTACH_STATUS_FILE = "argus-task-attach-status.json"
ATTACH_SPOOL_DIR = "argus-task-attach-spool"
ATTACH_PROTOCOL = 1
ATTACH_CAPABILITY = "artifact-attach"
# Below the API's artifact_max_bytes (100 MiB): the host holds the bytes to upload.
ATTACH_MAX_BYTES = 25 * 1024 * 1024
# The roles the API accepts (ArtifactRole in artifacts/service.py).
ATTACH_ROLES = ("report", "delegate_report", "policy_snapshot", "qa_receipt", "other")

ATTACH_BRIDGE = Bridge(
    label="Attach",
    request_type="attach",
    capability=ATTACH_CAPABILITY,
    requests_file=ATTACH_REQUESTS_FILE,
    receipts_file=ATTACH_RECEIPTS_FILE,
    status_file=ATTACH_STATUS_FILE,
    spool_dir=ATTACH_SPOOL_DIR,
    protocol=ATTACH_PROTOCOL,
    empty_message="bytes must be a positive integer (an empty file is not attached)",
)


@dataclass(frozen=True)
class AttachRequest(SpoolRequest):
    name: str
    role: str | None


def _build(rec: dict[str, Any], base: SpoolRequest) -> AttachRequest | Refusal:
    name = rec.get("name")
    if not isinstance(name, str) or not name or len(name) > 255:
        return Refusal(
            "invalid_request", "name must be a string of 1 to 255 characters"
        )
    role = rec.get("role")
    if role is not None and (not isinstance(role, str) or role not in ATTACH_ROLES):
        return Refusal(
            "invalid_request", f"role must be one of {', '.join(ATTACH_ROLES)}"
        )
    return AttachRequest(
        base.request_id, base.nonce, base.bytes, base.sha256, name, role
    )


def parse_attach_request(
    raw: str, task_id: str, attempt: int, max_bytes: int = ATTACH_MAX_BYTES
) -> Parsed | None:
    """The request a line carries, or the reason it cannot be served."""
    return parse_request(raw, ATTACH_BRIDGE, task_id, attempt, max_bytes, _build)


def reset_attach_spool(directory: Path | str) -> Path:
    return reset_spool(directory, ATTACH_SPOOL_DIR)


class AttachRelay(SpoolRelay):
    """Serves attach requests for the claimed task and attempt. `store` records the
    artifact (and maps the API's errors to a refusal)."""

    name = "attach"
    bridge = ATTACH_BRIDGE

    def __init__(
        self,
        directory: Path | str,
        task_id: str,
        attempt: int,
        active: Any,
        store: Store,
        max_bytes: int = ATTACH_MAX_BYTES,
        now: Clock | None = None,
    ) -> None:
        super().__init__(directory, task_id, attempt, active, store, max_bytes, now)

    def _build(self, rec: dict[str, Any], base: SpoolRequest) -> Any:
        return _build(rec, base)

    def _receipt_fields(self, stored: AttachStored) -> dict[str, Any]:
        return {
            "artifact_id": stored["artifact_id"],
            "name": stored["name"],
            "role": stored["role"],
            "bytes": stored["bytes"],
            "sha256": stored["sha256"],
            "duplicate": stored["duplicate"],
            "renamed": stored["renamed"],
        }

    def _offer(self) -> dict[str, Any]:
        return {"roles": list(ATTACH_ROLES)}


__all__ = [
    "ATTACH_CAPABILITY",
    "ATTACH_MAX_BYTES",
    "ATTACH_PROTOCOL",
    "ATTACH_RECEIPTS_FILE",
    "ATTACH_REQUESTS_FILE",
    "ATTACH_ROLES",
    "ATTACH_SPOOL_DIR",
    "ATTACH_STATUS_FILE",
    "AttachRelay",
    "AttachRequest",
    "AttachStored",
    "Refusal",
    "parse_attach_request",
    "reset_attach_spool",
]
