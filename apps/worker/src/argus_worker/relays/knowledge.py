"""Host side of `argus-task knowledge write` (task helpers spec 3.12): the file bridge in
`spool.py` with the knowledge API's page create as its `store`.

The page is written with the worker's own credentials, so Argus records `agent:<id>` as
its author, which is what the `knowledge` deliverable gate looks for. The page body is the
spooled file; the other fields ride in the request line, bounded here.
"""

import re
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
from .spool import Stored as KnowledgeStored

# Bridge files in the group directory; keep in step with argus-task.mjs.
KNOWLEDGE_REQUESTS_FILE = "argus-task-knowledge.jsonl"
KNOWLEDGE_RECEIPTS_FILE = "argus-task-knowledge-receipts.jsonl"
KNOWLEDGE_STATUS_FILE = "argus-task-knowledge-status.json"
KNOWLEDGE_SPOOL_DIR = "argus-task-knowledge-spool"
KNOWLEDGE_PROTOCOL = 1
KNOWLEDGE_CAPABILITY = "knowledge-write"
# The API's page body limit (PageContent.body, 200 000 characters): bytes bound characters.
KNOWLEDGE_MAX_BYTES = 200_000
KNOWLEDGE_MAX_TAGS = 20
KNOWLEDGE_MAX_TAG_LENGTH = 64
PROJECT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

KNOWLEDGE_BRIDGE = Bridge(
    label="Knowledge",
    request_type="knowledge",
    capability=KNOWLEDGE_CAPABILITY,
    requests_file=KNOWLEDGE_REQUESTS_FILE,
    receipts_file=KNOWLEDGE_RECEIPTS_FILE,
    status_file=KNOWLEDGE_STATUS_FILE,
    spool_dir=KNOWLEDGE_SPOOL_DIR,
    protocol=KNOWLEDGE_PROTOCOL,
    max_requests=20,
    line_max=16 * 1024,  # title, summary, tags and reason can fill several KiB
    empty_message="bytes must be a positive integer (an empty body is not published)",
)


@dataclass(frozen=True)
class KnowledgeRequest(SpoolRequest):
    title: str
    summary: str
    tags: tuple[str, ...]
    reason: str
    project: str | None


def _text(rec: dict[str, Any], key: str, limit: int) -> str | Refusal:
    value = rec.get(key)
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit:
        return Refusal(
            "invalid_request", f"{key} must be a string of at most {limit} characters"
        )
    return value


def _build(rec: dict[str, Any], base: SpoolRequest) -> KnowledgeRequest | Refusal:
    title = rec.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        return Refusal(
            "invalid_request", "title must be a string of 1 to 200 characters"
        )
    summary = _text(rec, "summary", 500)
    if isinstance(summary, Refusal):
        return summary
    reason = _text(rec, "reason", 2000)
    if isinstance(reason, Refusal):
        return reason
    tags = rec.get("tags", [])
    if (
        not isinstance(tags, list)
        or len(tags) > KNOWLEDGE_MAX_TAGS
        or not all(
            isinstance(t, str) and 0 < len(t) <= KNOWLEDGE_MAX_TAG_LENGTH for t in tags
        )
    ):
        return Refusal(
            "invalid_request",
            f"tags must be at most {KNOWLEDGE_MAX_TAGS} strings of 1 to"
            f" {KNOWLEDGE_MAX_TAG_LENGTH} characters",
        )
    project = rec.get("project")
    if project is not None and (
        not isinstance(project, str) or not PROJECT.match(project)
    ):
        return Refusal("invalid_request", "project must be a project slug")
    return KnowledgeRequest(
        base.request_id,
        base.nonce,
        base.bytes,
        base.sha256,
        title,
        summary,
        tuple(tags),
        reason,
        project,
    )


def parse_knowledge_request(
    raw: str, task_id: str, attempt: int, max_bytes: int = KNOWLEDGE_MAX_BYTES
) -> Parsed | None:
    """The request a line carries, or the reason it cannot be served."""
    return parse_request(raw, KNOWLEDGE_BRIDGE, task_id, attempt, max_bytes, _build)


def reset_knowledge_spool(directory: Path | str) -> Path:
    return reset_spool(directory, KNOWLEDGE_SPOOL_DIR)


class KnowledgeRelay(SpoolRelay):
    """Serves knowledge write requests for the claimed task and attempt. `store` gets the
    request fields plus `body` (the spooled text) and returns what the API recorded:
    `{"ok": True, status, page_id, proposal_id, revision, project, slug, title}` or a
    refusal."""

    name = "knowledge"
    bridge = KNOWLEDGE_BRIDGE

    def __init__(
        self,
        directory: Path | str,
        task_id: str,
        attempt: int,
        active: Any,
        store: Store,
        max_bytes: int = KNOWLEDGE_MAX_BYTES,
        now: Clock | None = None,
    ) -> None:
        async def decoded(req: dict[str, Any]) -> KnowledgeStored:
            data = bytes(req.pop("data"))
            try:
                req["body"] = data.decode("utf-8")
            except UnicodeDecodeError:
                return {
                    "ok": False,
                    "code": "invalid_request",
                    "message": "the body must be UTF-8 text",
                    "retryable": False,
                }
            return await store(req)

        super().__init__(directory, task_id, attempt, active, decoded, max_bytes, now)

    def _build(self, rec: dict[str, Any], base: SpoolRequest) -> Any:
        return _build(rec, base)

    def _receipt_fields(self, stored: KnowledgeStored) -> dict[str, Any]:
        return {
            "status": stored["status"],
            "page_id": stored["page_id"],
            "proposal_id": stored["proposal_id"],
            "revision": stored["revision"],
            "project": stored["project"],
            "slug": stored["slug"],
            "title": stored["title"],
            "bytes": stored["bytes"],
            "sha256": stored["sha256"],
        }

    def _offer(self) -> dict[str, Any]:
        return {
            "max_tags": KNOWLEDGE_MAX_TAGS,
            "max_tag_length": KNOWLEDGE_MAX_TAG_LENGTH,
        }


__all__ = [
    "KNOWLEDGE_CAPABILITY",
    "KNOWLEDGE_MAX_BYTES",
    "KNOWLEDGE_PROTOCOL",
    "KNOWLEDGE_RECEIPTS_FILE",
    "KNOWLEDGE_REQUESTS_FILE",
    "KNOWLEDGE_SPOOL_DIR",
    "KNOWLEDGE_STATUS_FILE",
    "KnowledgeRelay",
    "KnowledgeRequest",
    "KnowledgeStored",
    "parse_knowledge_request",
    "reset_knowledge_spool",
]
