"""The knowledge-write host bridge: validation, spool integrity, receipts, and its wiring
into the native worker's attempt hooks."""

import hashlib
import json
from pathlib import Path
from typing import Any

from argus_core.tasks import ClaimedTask
from argus_worker.api_client import ArgusClient, ArgusError
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.relays.knowledge import (
    KNOWLEDGE_RECEIPTS_FILE,
    KNOWLEDGE_REQUESTS_FILE,
    KNOWLEDGE_SPOOL_DIR,
    KNOWLEDGE_STATUS_FILE,
    KnowledgeRelay,
    parse_knowledge_request,
    reset_knowledge_spool,
)
from worker_support import task_json

BODY = "# Retries\nbackoff is capped\n"
TASK_ID = "3f2a9c1e-5b7d-4e8a-9c3b-1d2e4f6a8b0c"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def request(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "v": 1,
        "type": "knowledge",
        "request_id": "a" * 32,
        "nonce": "b" * 32,
        "task_id": "t1",
        "attempt": 2,
        "title": "Retry policy",
        "summary": "How retries work",
        "tags": ["ops"],
        "bytes": len(BODY.encode()),
        "sha256": sha(BODY),
    }
    return {**base, **over}


def stored_ok(req: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "status": "published",
        "page_id": "p1",
        "proposal_id": None,
        "revision": 1,
        "project": "global",
        "slug": "retry-policy",
        "title": req["title"],
        "bytes": req["bytes"],
        "sha256": req["sha256"],
    }


class Bridge:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        self.calls: list[dict[str, Any]] = []
        reset_knowledge_spool(tmp_path)
        self.relay = KnowledgeRelay(
            tmp_path, "t1", 2, lambda: True, self._store, now=lambda: 0.0
        )

    async def _store(self, req: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(req)
        return stored_ok(req)

    async def send(
        self, rec: dict[str, Any], spooled: bytes | None = BODY.encode()
    ) -> dict[str, Any]:
        if spooled is not None:
            (self.dir / KNOWLEDGE_SPOOL_DIR / rec["nonce"]).write_bytes(spooled)
        with (self.dir / KNOWLEDGE_REQUESTS_FILE).open("a") as f:
            f.write(f"{json.dumps(rec)}\n")
        await self.relay.poll()
        lines = (self.dir / KNOWLEDGE_RECEIPTS_FILE).read_text().splitlines()
        return json.loads(lines[-1])


async def test_stores_the_body_as_text_and_rebuilds_the_receipt(tmp_path: Path) -> None:
    b = Bridge(tmp_path)
    r = await b.send(request(forged="x", page_id="forged"))
    assert r["ok"] is True
    assert (r["page_id"], r["status"], r["revision"]) == ("p1", "published", 1)
    assert "forged" not in r
    [call] = b.calls
    assert call["body"] == BODY
    assert call["tags"] == ("ops",)
    assert "data" not in call
    assert BODY not in (tmp_path / KNOWLEDGE_RECEIPTS_FILE).read_text()


async def test_invalid_fields_and_bodies_write_nothing(tmp_path: Path) -> None:
    b = Bridge(tmp_path)
    refused = [
        (request(title=""), "invalid_request"),
        (request(title="x" * 201), "invalid_request"),
        (request(tags=["a"] * 21), "invalid_request"),
        (request(tags="ops"), "invalid_request"),
        (request(project="Bad Slug"), "invalid_request"),
        (request(attempt=1), "stale_attempt"),
        (request(task_id="t2"), "wrong_task"),
        (request(bytes=0), "invalid_request"),
    ]
    for rec, code in refused:
        r = await b.send(rec)
        assert r["ok"] is False, code
        assert r["error"]["code"] == code
    bad = await b.send(request(nonce="c" * 32, sha256=sha("x")), b"\xff")
    assert bad["error"]["code"] == "integrity_mismatch"
    assert b.calls == []


async def test_a_body_that_is_not_utf8_is_refused_without_a_page(
    tmp_path: Path,
) -> None:
    b = Bridge(tmp_path)
    raw = b"\xff\xfe"
    r = await b.send(
        request(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()), raw
    )
    assert r["error"]["code"] == "invalid_request"
    assert r["error"]["retryable"] is False
    assert b.calls == []


async def test_the_offer_is_written_on_open_and_withdrawn_on_stop(
    tmp_path: Path,
) -> None:
    b = Bridge(tmp_path)
    b.relay.open()
    status = json.loads((tmp_path / KNOWLEDGE_STATUS_FILE).read_text())
    assert (status["capability"], status["task_id"], status["attempt"]) == (
        "knowledge-write",
        "t1",
        2,
    )
    await b.relay.stop()
    assert not (tmp_path / KNOWLEDGE_STATUS_FILE).exists()


def test_a_line_that_is_not_json_parses_to_none() -> None:
    assert parse_knowledge_request("not json", "t1", 2) is None


# -- the native worker's hooks serve the bridge ----------------------------------------


class PagesClient(ArgusClient):
    def __init__(self, fail: ArgusError | None = None) -> None:
        self.pages: list[dict[str, Any]] = []
        self.fail = fail

    async def write_knowledge(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            raise self.fail
        self.pages.append(body)
        page = {
            "id": "page-1",
            "revision_number": 1,
            "project": body["project"],
            "slug": "retry-policy",
            "title": body["title"],
        }
        return {"status": "published", "page": page, "proposal": None}


async def serve(hooks: NativeAttemptHooks, task: ClaimedTask, root: Path) -> dict:
    status = json.loads((root / KNOWLEDGE_STATUS_FILE).read_text())
    assert status["capability"] == "knowledge-write"
    nonce = "d" * 32
    (root / KNOWLEDGE_SPOOL_DIR / nonce).write_text(BODY)
    rec = request(nonce=nonce, task_id=task.id, attempt=task.attempt)
    with (root / KNOWLEDGE_REQUESTS_FILE).open("a") as f:
        f.write(f"{json.dumps(rec)}\n")
    [relay] = [r for r in hooks._relays if isinstance(r, KnowledgeRelay)]
    await relay.poll()
    lines = (root / KNOWLEDGE_RECEIPTS_FILE).read_text().splitlines()
    return json.loads(lines[-1])


async def test_native_hooks_write_the_page_as_the_worker_and_withdraw_the_offer(
    tmp_path: Path,
) -> None:
    client = PagesClient()
    hooks = NativeAttemptHooks(client, group_dir=str(tmp_path))
    task = ClaimedTask.model_validate(task_json(TASK_ID))
    reset_knowledge_spool(tmp_path)  # what before_start does
    await hooks.on_started(task, "c1", {})
    receipt = await serve(hooks, task, tmp_path)
    assert receipt["ok"] is True
    assert receipt["page_id"] == "page-1"
    [page] = client.pages
    assert page["body"] == BODY
    assert page["sources"] == [{"type": "task", "ref": TASK_ID}]
    assert page["project"] == task.project
    assert page["reason"] == f"Written by task {TASK_ID}"
    await hooks.after_attempt(task, completed=True)
    assert not (tmp_path / KNOWLEDGE_STATUS_FILE).exists()
