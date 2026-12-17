"""The attach host bridge: ownership, validation, spool integrity, receipts."""

import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from argus_worker.relays._common import reset_relay_file
from argus_worker.relays.attach import (
    ATTACH_RECEIPTS_FILE,
    ATTACH_REQUESTS_FILE,
    ATTACH_ROLES,
    ATTACH_SPOOL_DIR,
    ATTACH_STATUS_FILE,
    AttachRelay,
    api_store,
    parse_attach_request,
    reset_attach_spool,
)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def request(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "v": 1,
        "type": "attach",
        "request_id": "a" * 32,
        "nonce": "b" * 32,
        "task_id": "t1",
        "attempt": 2,
        "name": "r.md",
        "role": "report",
        "bytes": 3,
        "sha256": sha("abc"),
    }
    return {**base, **over}


def stored_ok(req: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "artifact_id": "art1",
        "name": req["name"],
        "role": req["role"],
        "bytes": req["bytes"],
        "sha256": req["sha256"],
        "duplicate": False,
        "renamed": False,
    }


class Bridge:
    def __init__(self, tmp_path: Path, active: Any = None, store: Any = None) -> None:
        self.dir = tmp_path
        self.calls: list[dict[str, Any]] = []
        self.active = active or (lambda: True)
        self.custom = store
        reset_attach_spool(tmp_path)
        self.relay = AttachRelay(
            tmp_path, "t1", 2, lambda: self.active(), self._store, now=lambda: 0.0
        )

    async def _store(self, req: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(req)
        return await self.custom(req) if self.custom else stored_ok(req)

    def receipts(self) -> list[dict[str, Any]]:
        path = self.dir / ATTACH_RECEIPTS_FILE
        return [json.loads(x) for x in path.read_text().splitlines()]

    async def send(
        self, rec: dict[str, Any], spooled: str | None = "abc"
    ) -> dict[str, Any]:
        if spooled is not None:
            (self.dir / ATTACH_SPOOL_DIR / rec.get("nonce", "b" * 32)).write_text(
                spooled
            )
        with (self.dir / ATTACH_REQUESTS_FILE).open("a") as f:
            f.write(f"{json.dumps(rec)}\n")
        await self.relay.poll()
        return self.receipts()[-1]


async def test_stores_the_active_attempts_request_and_rebuilds_the_receipt(
    tmp_path: Path,
) -> None:
    b = Bridge(tmp_path)
    r = await b.send(request(extra="ignored", artifact_id="forged"))
    assert r["ok"] is True
    assert r["artifact_id"] == "art1"
    assert "extra" not in r
    assert sorted(r) == [
        "artifact_id",
        "at",
        "attempt",
        "bytes",
        "duplicate",
        "name",
        "nonce",
        "ok",
        "renamed",
        "request_id",
        "role",
        "sha256",
        "task_id",
        "type",
        "v",
    ]


async def test_stale_cross_task_late_and_malformed_requests_store_nothing(
    tmp_path: Path,
) -> None:
    closed = {"on": False}
    b = Bridge(tmp_path, active=lambda: not closed["on"])
    refused = [
        (request(attempt=1), "stale_attempt"),
        (request(attempt=3), "stale_attempt"),
        (request(task_id="t2"), "wrong_task"),
        (request(role="summary"), "invalid_request"),
        (request(sha256="xyz"), "invalid_request"),
        (request(bytes=0), "invalid_request"),
        (request(v=2), "unsupported_protocol"),
    ]
    for rec, code in refused:
        r = await b.send(rec)
        assert r["ok"] is False, code
        assert r["error"]["code"] == code
    closed["on"] = True
    late = await b.send(request())
    assert late["error"]["code"] == "no_active_attempt"
    assert b.calls == []


async def test_checks_the_spooled_bytes_and_never_follows_a_link(
    tmp_path: Path,
) -> None:
    b = Bridge(tmp_path)
    assert (await b.send(request(), "abd"))["error"]["code"] == "integrity_mismatch"
    missing = await b.send(request(nonce="c" * 32), None)
    assert missing["error"]["code"] == "spool_missing"
    secret = tmp_path / "secret.txt"
    secret.write_text("abc")
    (tmp_path / ATTACH_SPOOL_DIR / ("d" * 32)).symlink_to(secret)
    linked = await b.send(request(nonce="d" * 32), None)
    assert linked["error"]["code"] == "unsafe_spool"
    assert b.calls == []


async def test_a_retryable_failure_does_not_use_up_the_allowance(
    tmp_path: Path,
) -> None:
    state = {"fail": True}

    async def store(req: dict[str, Any]) -> dict[str, Any]:
        if state["fail"]:
            return {
                "ok": False,
                "code": "upload_failed",
                "message": "retry",
                "retryable": True,
            }
        return {**stored_ok(req), "role": None, "artifact_id": "a1"}

    b = Bridge(tmp_path, store=store)
    first = await b.send(request())
    assert first["error"]["retryable"] is True
    state["fail"] = False
    retry = await b.send(request(nonce="e" * 32), "abc")
    assert retry["ok"] is True


async def test_receipts_hold_no_bytes(tmp_path: Path) -> None:
    b = Bridge(tmp_path)
    await b.send(request(), "abc")
    text = (tmp_path / ATTACH_RECEIPTS_FILE).read_text()
    assert "YWJj" not in text
    assert '"data"' not in text


async def test_the_offer_is_written_on_open_and_withdrawn_on_stop(
    tmp_path: Path,
) -> None:
    b = Bridge(tmp_path)
    b.relay.open()
    status = json.loads((tmp_path / ATTACH_STATUS_FILE).read_text())
    assert (status["task_id"], status["attempt"]) == ("t1", 2)
    assert status["roles"] == list(ATTACH_ROLES)
    await b.relay.stop()
    assert not (tmp_path / ATTACH_STATUS_FILE).exists()


@pytest.mark.parametrize("role", ATTACH_ROLES)
def test_parses_requests_with_every_role_the_cli_accepts(role: str) -> None:
    parsed = parse_attach_request(json.dumps(request(role=role)), "t1", 2)
    assert parsed is not None
    assert parsed.request is not None


def test_a_line_that_is_not_json_parses_to_none() -> None:
    assert parse_attach_request("not json", "t1", 2) is None


ARGUS_TASK_MJS = (
    Path(__file__).resolve().parents[3] / "packages/worker-tools/argus-task.mjs"
)


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    ).stdout


async def test_a_worker_without_push_rights_attaches_its_diff_and_gets_a_receipt(
    tmp_path: Path,
) -> None:
    """The real `argus-task attach --diff` against the real relay: the stored bytes are
    `git diff --binary <base>` and the receipt carries id, name, bytes and sha256."""
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("one\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "a.txt").write_text("one\ntwo\n")
    want = _git(repo, "diff", "--binary", "HEAD").encode()

    stored: list[bytes] = []

    async def store(req: dict[str, Any]) -> dict[str, Any]:
        stored.append(bytes(req["data"]))
        return stored_ok(req) | {"artifact_id": "art-diff"}

    reset_attach_spool(bridge)
    for name in (ATTACH_REQUESTS_FILE, ATTACH_RECEIPTS_FILE):
        reset_relay_file(bridge / name)
    relay = AttachRelay(bridge, "t1", 2, lambda: True, store)
    relay.open()
    relay.start(0.02)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["ARGUS_TASK_BRIDGE_DIR"] = str(bridge)

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["node", str(ARGUS_TASK_MJS), "attach", *args],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    try:
        ok = await asyncio.to_thread(run, "--diff", "HEAD", "--name", "fix.patch")
        flag = await asyncio.to_thread(run, "--diff", "--output=/tmp/x")
        both = await asyncio.to_thread(run, "--diff", "HEAD", "--file", "/x")
        _git(repo, "checkout", "-q", "a.txt")
        empty = await asyncio.to_thread(run, "--diff", "HEAD")
    finally:
        await relay.stop()

    assert ok.returncode == 0, ok.stdout + ok.stderr
    receipt = json.loads(ok.stdout)
    assert stored == [want]
    assert receipt["stored"] is True
    assert receipt["artifact_id"] == "art-diff"
    assert receipt["name"] == "fix.patch"
    assert receipt["bytes"] == len(want)
    assert receipt["sha256"] == hashlib.sha256(want).hexdigest()
    assert flag.returncode == 2  # a flag is never read as a ref
    assert both.returncode == 2
    assert empty.returncode == 12  # nothing to hand back is refused, not stored
    assert len(stored) == 1
    assert list((bridge / ATTACH_SPOOL_DIR).glob(".diff-*")) == []


class FakeClient:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    async def attach(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"args": args, "role": kwargs["role"]})
        return self.answer


@pytest.mark.parametrize(("role", "api_role"), [(None, None), ("report", "report")])
async def test_api_store_passes_the_role_through_and_receipts_what_the_api_recorded(
    tmp_path: Path, role: str | None, api_role: str | None
) -> None:
    client = FakeClient({"id": "art1", "name": "r.md", "role": api_role})
    bridge = Bridge(tmp_path, store=None)
    bridge.relay = AttachRelay(
        tmp_path, "t1", 2, lambda: True, api_store(client, "t1", 2), now=lambda: 0.0
    )
    receipt = await bridge.send(request(role=role))
    assert client.calls[0]["role"] == role  # never the string "None"
    assert receipt["ok"] is True
    assert receipt["role"] == api_role
