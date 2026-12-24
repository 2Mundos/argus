"""Port of `integrations/nanoclaw/argus-inputs.test.ts`."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from argus_worker.workspace.checkpoint import parse_checkpoint_ref
from argus_worker.workspace.inputs import (
    INPUT_CONSUMED,
    INPUT_MANIFEST,
    INPUT_VERIFIER,
    TASK_INPUTS_DIR,
    VERIFY_INPUTS_SOURCE,
    InputLimits,
    InputReceipt,
    InputResponse,
    InputsOk,
    InputsResult,
    RequiredInput,
    consumed_receipts,
    input_limits_from_env,
    materialize_task_inputs,
    parse_input_ref,
    task_input_lines,
    task_inputs_container_path,
    task_inputs_path,
    unsafe_input_name,
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def patch_fixture(min_bytes: int = 62_300) -> bytes:
    """A synthetic unified diff of at least `min_bytes` with multi-byte UTF-8."""
    parts = [
        "diff --git a/notes.txt b/notes.txt\n",
        "--- a/notes.txt\n",
        "+++ b/notes.txt\n",
    ]
    n = 0
    while len("".join(parts).encode("utf-8")) < min_bytes:
        parts.append(f"@@ -{n + 1},0 +{n + 1},2 @@\n")
        parts.append(f"+line {n} café — naïve ✓ 漢字 🚀\n")
        parts.append("+\n")
        n += 1
    return "".join(parts).encode("utf-8")


@dataclass
class Behaviour:
    drop_after: int | None = None
    drops: int = 1
    ignore_range: bool = False
    corrupt: float = 0
    extra: int = 0
    status: int | None = None
    bad_content_range: bool = False
    refuse_range: int = 0


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        headers: dict[str, str],
        body: bytes,
        drop_after: int | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers
        self._body = body
        self._drop_after = drop_after

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        if self._drop_after is not None:
            if self._drop_after > 0:
                yield self._body[: self._drop_after]
            raise ConnectionResetError("connection dropped mid-body")
        for off in range(0, max(1, len(self._body)), 16_384):
            chunk = self._body[off : off + 16_384]
            if chunk:
                yield chunk


class _ListError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class FakeInputsArgus:
    """In-memory Argus inputs/content stand-in honoring HTTP Range."""

    def __init__(self) -> None:
        self.artifacts: dict[str, tuple[bytes, Behaviour]] = {}
        self.items: list[dict[str, Any]] | None = []
        self.list_status = 200
        self.requests: list[tuple[str, str | None]] = []
        self.base = "http://argus.test"

    def add(
        self,
        task_id: str,
        name: str,
        data: bytes,
        behaviour: Behaviour | None = None,
    ) -> dict[str, Any]:
        aid = str(uuid.uuid4())
        self.artifacts[aid] = (data, behaviour or Behaviour())
        item: dict[str, Any] = {
            "id": aid,
            "task_id": task_id,
            "name": name,
            "media_type": "text/x-diff",
            "size": len(data),
            "sha256": sha(data),
            "attached_by": "orchestrator:o1",
            "created_at": "2026-10-30T00:00:00Z",
            "receipts": [],
        }
        assert self.items is not None
        self.items.append(item)
        return item

    def content_requests(self) -> list[tuple[str, str | None]]:
        return [r for r in self.requests if r[0].endswith("/content")]

    def source(self) -> "FakeSource":
        return FakeSource(self)


class FakeSource:
    def __init__(self, server: FakeInputsArgus) -> None:
        self._s = server

    async def list(self, task_id: str) -> object:
        self._s.requests.append((f"/api/tasks/{task_id}/inputs", None))
        if self._s.list_status >= 400:
            raise _ListError(self._s.list_status)
        return {"inputs": self._s.items}

    @asynccontextmanager
    async def content(
        self, artifact_id: str, range_header: str | None
    ) -> AsyncIterator[InputResponse]:
        url = f"/api/artifacts/{artifact_id}/content"
        self._s.requests.append((url, range_header))
        entry = self._s.artifacts.get(artifact_id)
        if entry is None:
            yield _FakeResponse(404, {}, b"")
            return
        orig, b = entry
        if b.status:
            yield _FakeResponse(b.status, {}, b"")
            return
        body = orig
        if b.corrupt > 0:
            b.corrupt -= 1
            buf = bytearray(body)
            if buf:
                buf[len(buf) // 2] ^= 0xFF
            body = bytes(buf)
        if b.extra:
            body = body + (b"A" * b.extra)
        m = re.fullmatch(r"bytes=(\d+)-", range_header or "")
        start = 0
        if m and not b.ignore_range:
            start = int(m.group(1))
            if start >= len(orig) or b.refuse_range > 0:
                if b.refuse_range > 0:
                    b.refuse_range -= 1
                yield _FakeResponse(416, {}, b"")
                return
            end = len(orig) - 1
            cr = (
                f"bytes 0-{end}/{len(orig)}"
                if b.bad_content_range
                else f"bytes {start}-{end}/{len(orig)}"
            )
            headers = {
                "content-range": cr,
                "content-length": str(len(body) - start),
            }
            status = 206
        else:
            headers = {"content-length": str(len(body))}
            status = 200
        out = body[start:]
        drop_after: int | None = None
        if b.drop_after is not None and b.drops > 0:
            b.drops -= 1
            drop_after = b.drop_after
        yield _FakeResponse(status, headers, out, drop_after=drop_after)


@pytest.fixture
def fake() -> FakeInputsArgus:
    return FakeInputsArgus()


def make_group(tmp_path: Path, name: str = "group") -> str:
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


async def run_inputs(
    fake: FakeInputsArgus,
    group_dir: str | Callable[[], Awaitable[str]],
    task_id: str,
    **over: Any,
) -> tuple[InputsResult, list[InputReceipt]]:
    receipts: list[InputReceipt] = []

    async def on_receipt(r: InputReceipt) -> None:
        receipts.append(r)

    kw: dict[str, Any] = {
        "group_dir": group_dir,
        "task_id": task_id,
        "attempt": 1,
        "source": fake.source(),
        "backoff_ms": 0,
        "on_receipt": on_receipt,
    }
    kw.update(over)
    result = await materialize_task_inputs(**kw)
    return result, receipts


def snapshot(directory: str | Path) -> dict[str, str]:
    root = Path(directory)
    out: dict[str, str] = {}

    def walk(d: Path) -> None:
        for name in sorted(os.listdir(d)):
            p = d / name
            st = p.lstat()
            rel = os.path.relpath(p, root)
            if stat.S_ISDIR(st.st_mode):
                out[rel] = f"dir {st.st_mode & 0o777}"
                walk(p)
            elif stat.S_ISLNK(st.st_mode):
                out[rel] = f"link {os.readlink(p)}"
            else:
                out[rel] = f"file {st.st_mode & 0o777} {st.st_nlink} {p.read_bytes()!r}"

    walk(root)
    return out


class TestPathsAndReferences:
    def test_keys_directory_by_canonical_task_id(self) -> None:
        tid = str(uuid.uuid4())
        assert task_inputs_path("/g", tid) == f"/g/{TASK_INPUTS_DIR}/{tid}"
        assert task_inputs_container_path(tid) == f"/workspace/agent/task-inputs/{tid}"
        for bad in ("../x", tid.upper(), "t1", f"{tid}/.."):
            with pytest.raises(ValueError):
                task_inputs_path("/g", bad)

    def test_parses_only_attachment_ref_and_checkpoints_ignore_it(self) -> None:
        aid = str(uuid.uuid4())
        h = "a" * 64
        assert parse_input_ref(f"attachment:{aid}:{h}") == RequiredInput(aid, h)
        for bad in (
            None,
            "",
            f"attachment:{aid}:{'A' * 64}",
            f"attachment:{aid}",
            f"checkpoint:20261030000000-abcdefabcdef:{h}",
            f"attachment:{aid}:{h}:x",
        ):
            assert parse_input_ref(bad) is None
        assert parse_checkpoint_ref(f"attachment:{aid}:{h}") is None

    def test_rechecks_artifact_name_rule_on_host(self) -> None:
        for ok in ("patch.diff", "a", "A-1_b.txt", "x" * 200):
            assert unsafe_input_name(ok) is None
        for bad in (
            "../etc/passwd",
            "a/b",
            "a\\b",
            ".hidden",
            "..",
            "-x",
            "_x",
            "x" * 201,
            "CON",
            "nul.txt",
            "com1.diff",
            "LPT9",
            "manifest.json",
            "Verify-Inputs.mjs",
            "consumed.json",
            "",
            "naïve.txt",
        ):
            assert unsafe_input_name(bad) is not None, bad

    def test_reads_limits_from_env_with_spec_defaults(self) -> None:
        assert input_limits_from_env({}) == InputLimits(
            100 * 1024 * 1024, 256 * 1024 * 1024, 20
        )
        assert input_limits_from_env({"ARGUS_ARTIFACT_MAX_BYTES": "5"}).max_bytes == 5
        assert input_limits_from_env(
            {
                "ARGUS_ARTIFACT_MAX_BYTES": "5",
                "ARGUS_TASK_INPUT_MAX_BYTES": "7",
                "ARGUS_TASK_INPUT_MAX_TOTAL_BYTES": "9",
                "ARGUS_TASK_INPUT_MAX_FILES": "2",
            }
        ) == InputLimits(7, 9, 2)
        assert (
            input_limits_from_env({"ARGUS_TASK_INPUT_MAX_FILES": "-1"}).max_files == 20
        )


class TestMaterializeTaskInputs:
    async def test_materializes_multibyte_patch_private_with_manifest(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        assert len(data) >= 62_300
        assert "漢字" in data.decode("utf-8")
        item = fake.add(tid, "recovered.patch", data)
        result, receipts = await run_inputs(
            fake,
            g,
            tid,
            required=RequiredInput(item["id"], item["sha256"]),
        )
        assert isinstance(result, InputsOk)
        d = Path(task_inputs_path(g, tid))
        f = d / "recovered.patch"
        assert f.read_bytes() == data
        assert sha(f.read_bytes()) == item["sha256"]
        assert (d.stat().st_mode & 0o777) == 0o700
        assert (f.stat().st_mode & 0o777) == 0o400
        assert (Path(g, TASK_INPUTS_DIR).stat().st_mode & 0o077) == 0
        assert f.stat().st_uid == os.getuid()
        assert len(result.inputs) == 1
        inp = result.inputs[0]
        assert inp.artifact_id == item["id"]
        assert inp.name == "recovered.patch"
        assert inp.size == len(data)
        assert inp.sha256 == item["sha256"]
        assert inp.state == "verified"
        assert inp.required is True
        assert inp.reused is False
        assert (
            inp.container_path == f"/workspace/agent/task-inputs/{tid}/recovered.patch"
        )

        manifest_raw = (d / INPUT_MANIFEST).read_text(encoding="utf-8")
        manifest = json.loads(manifest_raw)
        assert manifest == result.manifest
        assert manifest["inputs"][0] == {
            "artifact_id": item["id"],
            "name": "recovered.patch",
            "size": len(data),
            "sha256": item["sha256"],
            "state": "verified",
            "attempt": 1,
            "required": True,
        }
        assert "café" not in manifest_raw
        assert receipts == [
            InputReceipt(
                item["id"], "materialized", sha256=item["sha256"], size=len(data)
            ),
            InputReceipt(item["id"], "verified", sha256=item["sha256"], size=len(data)),
        ]
        assert os.listdir(d / ".partial") == []
        assert sorted(os.listdir(d)) == sorted(
            [".partial", INPUT_MANIFEST, "recovered.patch", INPUT_VERIFIER]
        )

    @pytest.mark.parametrize("size", [0, 1, 65_535, 65_536, 65_537, 1024 * 1024])
    async def test_handles_chunk_boundaries(
        self, tmp_path: Path, fake: FakeInputsArgus, size: int
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = bytes((i * 31) & 0xFF for i in range(size))
        fake.add(tid, "f.bin", data)
        result, _ = await run_inputs(fake, g, tid)
        assert isinstance(result, InputsOk)
        assert result.inputs[0].state == "verified"
        assert Path(task_inputs_path(g, tid), "f.bin").read_bytes() == data

    async def test_resumes_interrupted_connection_with_range(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        item = fake.add(tid, "p.diff", data, Behaviour(drop_after=20_000, drops=1))
        result, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert result.ok
        reqs = fake.content_requests()
        assert len(reqs) == 2
        assert reqs[0][1] is None
        assert reqs[1][1] is not None and re.fullmatch(r"bytes=\d+-", reqs[1][1])
        assert int(reqs[1][1].split("=")[1].rstrip("-")) > 0
        assert Path(task_inputs_path(g, tid), "p.diff").read_bytes() == data

    async def test_restarts_when_server_ignores_range(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        fake.add(
            tid,
            "p.diff",
            data,
            Behaviour(drop_after=10_000, drops=1, ignore_range=True),
        )
        result, _ = await run_inputs(fake, g, tid)
        assert isinstance(result, InputsOk) and result.inputs[0].state == "verified"
        assert fake.content_requests()[1][1] is not None
        assert Path(task_inputs_path(g, tid), "p.diff").read_bytes() == data

    async def test_discards_partial_on_416_and_retries_from_byte_0(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        item = fake.add(
            tid, "p.diff", data, Behaviour(drop_after=20_000, drops=1, refuse_range=1)
        )
        result, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert isinstance(result, InputsOk) and result.inputs[0].state == "verified"
        assert [r[1] for r in fake.content_requests()] == [None, "bytes=20000-", None]
        d = Path(task_inputs_path(g, tid))
        assert sha((d / "p.diff").read_bytes()) == item["sha256"]
        assert os.listdir(d / ".partial") == []

    async def test_restarts_when_206_names_wrong_range(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        fake.add(
            tid,
            "p.diff",
            data,
            Behaviour(drop_after=10_000, drops=1, bad_content_range=True),
        )
        result, _ = await run_inputs(fake, g, tid)
        assert isinstance(result, InputsOk) and result.inputs[0].state == "verified"
        reqs = fake.content_requests()
        assert len(reqs) == 3
        assert reqs[2][1] is None

    async def test_retries_hash_mismatch_once_from_byte_0(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        item = fake.add(tid, "p.diff", data, Behaviour(corrupt=1))
        result, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert result.ok
        assert [r[1] for r in fake.content_requests()] == [None, None]

    async def test_invalid_after_second_mismatch_never_publishes(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", patch_fixture(), Behaviour(corrupt=float("inf")))
        result, receipts = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert not result.ok
        assert result.reason == "env_input_invalid"
        assert result.artifact_id == item["id"]
        assert (
            result.error
            == f"input {item['id']}: the downloaded bytes do not match the hash"
        )
        assert len(fake.content_requests()) == 2
        d = Path(task_inputs_path(g, tid))
        assert not (d / "p.diff").exists()
        assert os.listdir(d / ".partial") == []
        assert receipts == [InputReceipt(item["id"], "failed", reason="corrupt")]

    async def test_treats_extra_bytes_as_corrupt(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", b"abc", Behaviour(extra=5))
        result, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert not result.ok
        assert result.reason == "env_input_invalid"
        assert "longer than its size" in result.error
        d = Path(task_inputs_path(g, tid))
        assert not (d / "p.diff").exists()
        assert os.listdir(d / ".partial") == []

    @pytest.mark.parametrize(
        ("status", "tries"), [(403, 1), (404, 1), (500, 3), (503, 3)]
    )
    async def test_http_error_from_content_is_unavailable(
        self, tmp_path: Path, fake: FakeInputsArgus, status: int, tries: int
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", b"x", Behaviour(status=status))
        result, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert not result.ok
        assert result.reason == "env_input_unavailable"
        assert len(fake.content_requests()) == tries

    async def test_unavailable_when_argus_unreachable(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        req = RequiredInput(str(uuid.uuid4()), "b" * 64)

        class DeadSource:
            async def list(self, task_id: str) -> object:
                raise ConnectionError("connection refused")

            @asynccontextmanager
            async def content(
                self, artifact_id: str, range_header: str | None
            ) -> AsyncIterator[InputResponse]:
                raise ConnectionError("connection refused")
                yield _FakeResponse(500, {}, b"")  # pragma: no cover

        res, _ = await run_inputs(fake, g, tid, source=DeadSource(), required=req)
        assert not res.ok and res.reason == "env_input_unavailable"

        opt, _ = await run_inputs(fake, g, tid, source=DeadSource())
        assert isinstance(opt, InputsOk)
        assert opt.inputs == []
        assert opt.skipped == "Argus is unreachable"

        item = fake.add(tid, "p.diff", b"xyz")

        class HalfSource:
            async def list(self, task_id: str) -> object:
                return await fake.source().list(task_id)

            content = DeadSource.content

        third, _ = await run_inputs(
            fake,
            g,
            tid,
            source=HalfSource(),
            required=RequiredInput(item["id"], item["sha256"]),
        )
        assert not third.ok and third.reason == "env_input_unavailable"

    async def test_skips_old_server_404_unless_required(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        fake.list_status = 404
        res, _ = await run_inputs(fake, g, tid)
        assert res == InputsOk(
            [], manifest=None, skipped="the inputs list answered 404"
        )
        assert not Path(g, TASK_INPUTS_DIR).exists()
        req = RequiredInput(str(uuid.uuid4()), "c" * 64)
        blocked, _ = await run_inputs(fake, g, tid, required=req)
        assert not blocked.ok and blocked.reason == "env_input_unavailable"

    async def test_accepts_bare_array_listing(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        item = fake.add(tid, "a.txt", b"hi")
        raw_items = list(fake.items or [])

        class BareSource:
            async def list(self, task_id: str) -> object:
                return raw_items

            content = fake.source().content

        res, _ = await run_inputs(fake, g, tid, source=BareSource())
        assert isinstance(res, InputsOk)
        assert res.inputs[0].artifact_id == item["id"]

    async def test_checks_required_ref_against_authoritative_list(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", b"data")
        differs, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], "d" * 64)
        )
        assert not differs.ok and differs.reason == "env_input_invalid"
        missing, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(str(uuid.uuid4()), item["sha256"])
        )
        assert not missing.ok and missing.reason == "env_input_unavailable"
        assert fake.content_requests() == []

    async def test_ignores_entries_of_another_task_or_unshared(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        other = fake.add(str(uuid.uuid4()), "o.txt", b"other")
        unshared = fake.add(tid, "u.txt", b"u")
        unshared["worker_readable"] = False
        res, _ = await run_inputs(fake, g, tid)
        assert res == InputsOk([], manifest=None)
        req, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(other["id"], other["sha256"])
        )
        assert not req.ok and req.reason == "env_input_invalid"

    @pytest.mark.parametrize(
        "name", ["../escape.txt", "a/b.txt", "..", ".hidden", "CON", "manifest.json"]
    )
    async def test_rejects_unsafe_name_and_never_shows_it(
        self, tmp_path: Path, fake: FakeInputsArgus, name: str
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        bad = fake.add(tid, name, b"x")
        good = fake.add(tid, "ok.txt", b"ok")
        res, receipts = await run_inputs(fake, g, tid)
        assert isinstance(res, InputsOk)
        bad_entry = next(i for i in res.inputs if i.artifact_id == bad["id"])
        assert bad_entry.state == "failed"
        assert bad_entry.reason == "env_input_invalid"
        assert bad_entry.name is None
        good_entry = next(i for i in res.inputs if i.artifact_id == good["id"])
        assert good_entry.state == "verified"
        assert InputReceipt(bad["id"], "failed", reason="invalid") in receipts
        assert not Path(g, "escape.txt").exists()
        prompt = "\n".join(task_input_lines(tid, res.inputs))
        if name != "manifest.json":
            assert name not in prompt
        assert (
            f"input {bad['id']} could not be materialized (env_input_invalid)" in prompt
        )
        req, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(bad["id"], bad["sha256"])
        )
        assert not req.ok and req.reason == "env_input_invalid"

    async def test_rejects_duplicate_names_after_case_folding(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        a = fake.add(tid, "Patch.diff", b"a")
        b = fake.add(tid, "patch.DIFF", b"b")
        res, _ = await run_inputs(fake, g, tid)
        assert isinstance(res, InputsOk)
        assert [i.state for i in res.inputs] == ["failed", "failed"]
        assert not Path(task_inputs_path(g, tid), "Patch.diff").exists()
        req, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(b["id"], b["sha256"])
        )
        assert not req.ok and req.reason == "env_input_invalid"
        assert a["id"] != b["id"]

    async def test_enforces_per_input_total_and_file_count_limits(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        big = fake.add(tid, "big.bin", b"\x01" * 11)
        fake.add(tid, "small.bin", b"\x02" * 10)
        limits = InputLimits(max_bytes=10, max_total_bytes=100, max_files=5)
        per, _ = await run_inputs(fake, g, tid, limits=limits)
        assert isinstance(per, InputsOk)
        assert [(i.state, i.reason) for i in per.inputs] == [
            ("failed", "env_input_limit"),
            ("verified", None),
        ]
        blocked, _ = await run_inputs(
            fake,
            g,
            tid,
            limits=limits,
            required=RequiredInput(big["id"], big["sha256"]),
        )
        assert not blocked.ok and blocked.reason == "env_input_limit"

        at, _ = await run_inputs(
            fake,
            g,
            tid,
            limits=InputLimits(max_bytes=11, max_total_bytes=21, max_files=2),
        )
        assert isinstance(at, InputsOk)
        assert all(i.state == "verified" for i in at.inputs)

        total, _ = await run_inputs(
            fake,
            g,
            tid,
            limits=InputLimits(max_bytes=11, max_total_bytes=20, max_files=2),
        )
        assert isinstance(total, InputsOk)
        assert [i.reason for i in total.inputs] == [
            "env_input_limit",
            "env_input_limit",
        ]

        files, _ = await run_inputs(
            fake,
            g,
            tid,
            limits=InputLimits(max_bytes=11, max_total_bytes=21, max_files=1),
            required=RequiredInput(big["id"], big["sha256"]),
        )
        assert not files.ok and files.reason == "env_input_limit"
        assert "ARGUS_TASK_INPUT_MAX_FILES" in files.error

    async def test_refuses_symlinked_root_or_task_directory(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        outside = make_group(tmp_path, "outside")
        tid = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", b"payload")
        req = RequiredInput(item["id"], item["sha256"])

        g1 = make_group(tmp_path, "g1")
        os.symlink(outside, Path(g1, TASK_INPUTS_DIR))
        res1, _ = await run_inputs(fake, g1, tid, required=req)
        assert not res1.ok and res1.reason == "env_input_invalid"

        g2 = make_group(tmp_path, "g2")
        os.mkdir(Path(g2, TASK_INPUTS_DIR), 0o700)
        os.symlink(outside, Path(g2, TASK_INPUTS_DIR, tid))
        res2, _ = await run_inputs(fake, g2, tid, required=req)
        assert not res2.ok and res2.reason == "env_input_invalid"
        assert os.listdir(outside) == []
        assert fake.content_requests() == []

    @pytest.mark.parametrize(
        "plant",
        [
            pytest.param(lambda d, _p, o: os.symlink(o, d), id="symlink-final"),
            pytest.param(lambda _d, p, o: os.symlink(o, p), id="symlink-partial"),
            pytest.param(lambda d, _p, o: os.link(o, d), id="hardlink-final"),
            pytest.param(lambda _d, p, o: os.link(o, p), id="hardlink-partial"),
        ],
    )
    async def test_recovers_from_planted_links_without_touching_target(
        self,
        tmp_path: Path,
        fake: FakeInputsArgus,
        plant: Callable[[str, str, str], None],
    ) -> None:
        g = make_group(tmp_path, "g")
        outside = make_group(tmp_path, "outside")
        tid = str(uuid.uuid4())
        data = b"payload"
        item = fake.add(tid, "p.diff", data)
        d = task_inputs_path(g, tid)
        os.makedirs(os.path.join(d, ".partial"), mode=0o700, exist_ok=True)
        os.chmod(os.path.join(g, TASK_INPUTS_DIR), 0o700)
        os.chmod(d, 0o700)
        target = os.path.join(outside, "target")
        Path(target).write_text("victim")
        os.chmod(target, 0o644)
        before = snapshot(outside)
        plant(
            os.path.join(d, "p.diff"),
            os.path.join(d, ".partial", f"{item['id']}.part"),
            target,
        )
        res, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert isinstance(res, InputsOk) and res.inputs[0].state == "verified"
        assert snapshot(outside) == before
        st = os.lstat(os.path.join(d, "p.diff"))
        assert stat.S_ISREG(st.st_mode) and st.st_nlink == 1
        assert Path(d, "p.diff").read_bytes() == data
        res2, _ = await run_inputs(fake, g, tid, attempt=2)
        assert res2.ok

    async def test_moves_planted_directory_at_final_name_aside(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", b"payload")
        d = task_inputs_path(g, tid)
        os.makedirs(os.path.join(d, "p.diff"), mode=0o700, exist_ok=True)
        os.chmod(os.path.join(g, TASK_INPUTS_DIR), 0o700)
        os.chmod(d, 0o700)
        Path(d, "p.diff", "kept").write_text("kept")
        res, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert isinstance(res, InputsOk) and res.inputs[0].state == "verified"
        assert Path(d, "p.diff").read_text() == "payload"
        aside = os.listdir(os.path.join(d, ".partial"))
        assert len(aside) == 1
        assert aside[0].startswith("p.diff.displaced.")
        assert Path(d, ".partial", aside[0], "kept").read_text() == "kept"

    async def test_verifies_complete_partial_without_request(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        item = fake.add(tid, "p.diff", data)
        d = task_inputs_path(g, tid)
        partial = Path(d, ".partial", f"{item['id']}.part")
        partial.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(Path(g, TASK_INPUTS_DIR), 0o700)
        os.chmod(d, 0o700)
        os.chmod(partial.parent, 0o700)
        partial.write_bytes(data)
        res, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert res.ok
        assert fake.content_requests() == []

    async def test_restarts_from_byte_0_when_complete_partial_has_wrong_bytes(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        item = fake.add(tid, "p.diff", data)
        d = task_inputs_path(g, tid)
        partial = Path(d, ".partial", f"{item['id']}.part")
        partial.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(Path(g, TASK_INPUTS_DIR), 0o700)
        os.chmod(d, 0o700)
        os.chmod(partial.parent, 0o700)
        wrong = bytearray(data)
        wrong[0] ^= 1
        partial.write_bytes(bytes(wrong))
        res, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert res.ok
        assert [r[1] for r in fake.content_requests()] == [None]
        assert Path(d, "p.diff").read_bytes() == data

    async def test_sends_only_api_receipt_reason_codes(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        gone = fake.add(tid, "gone.bin", b"x", Behaviour(status=404))
        big = fake.add(tid, "big.bin", b"\x01" * 11)
        bad = fake.add(tid, "bad.bin", b"abc", Behaviour(corrupt=float("inf")))
        odd = fake.add(tid, ".odd", b"y")
        _, receipts = await run_inputs(
            fake,
            g,
            tid,
            limits=InputLimits(max_bytes=10, max_total_bytes=100, max_files=5),
        )
        reasons = {r.artifact_id: r.reason for r in receipts if r.state == "failed"}
        assert reasons == {
            gone["id"]: "unavailable",
            big["id"]: "limit",
            bad["id"]: "corrupt",
            odd["id"]: "invalid",
        }

    @pytest.mark.parametrize(
        "which",
        ["root", "task", "group"],
    )
    async def test_never_writes_outside_when_directory_swapped_for_link(
        self, tmp_path: Path, fake: FakeInputsArgus, which: str
    ) -> None:
        g = make_group(tmp_path, "g")
        outside = make_group(tmp_path, "outside")
        tid = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", patch_fixture())
        root = Path(outside, TASK_INPUTS_DIR)
        look_alike = root / tid
        (look_alike / ".partial").mkdir(parents=True, exist_ok=True)
        root.chmod(0o700)
        for name in ("p.diff", INPUT_CONSUMED, f".{INPUT_MANIFEST}.{os.getpid()}.tmp"):
            (look_alike / name).write_text("victim")
        (look_alike / ".partial" / f"{item['id']}.part").write_text("victim")
        before = snapshot(outside)

        if which == "root":
            target = os.path.join(g, TASK_INPUTS_DIR)
            look_alike_of = str(root)
        elif which == "task":
            target = task_inputs_path(g, tid)
            look_alike_of = str(look_alike)
        else:
            target = g
            look_alike_of = outside

        async def swap() -> None:
            os.rename(target, f"{target}.moved")
            os.symlink(look_alike_of, target)

        res, _ = await run_inputs(
            fake,
            g,
            tid,
            required=RequiredInput(item["id"], item["sha256"]),
            after_dirs_checked=swap,
        )
        assert snapshot(outside) == before
        assert not res.ok
        assert res.reason == "env_input_invalid"
        assert res.artifact_id == item["id"]

    async def test_refuses_non_private_task_directory(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", b"payload")
        d = Path(task_inputs_path(g, tid))
        d.mkdir(parents=True, exist_ok=True)
        Path(g, TASK_INPUTS_DIR).chmod(0o700)
        d.chmod(0o755)
        res, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert not res.ok and res.reason == "env_input_invalid"
        assert g not in res.error

    async def test_reuses_verified_and_replaces_tampered(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        item = fake.add(tid, "p.diff", data)
        await run_inputs(fake, g, tid)
        assert len(fake.content_requests()) == 1

        again, receipts2 = await run_inputs(fake, g, tid, attempt=2)
        assert len(fake.content_requests()) == 1
        assert isinstance(again, InputsOk)
        assert again.inputs[0].reused is True
        assert again.inputs[0].attempt == 2
        assert receipts2 == [
            InputReceipt(item["id"], "verified", sha256=item["sha256"], size=len(data))
        ]

        f = Path(task_inputs_path(g, tid), "p.diff")
        f.chmod(0o600)
        f.write_text("tampered")
        third, _ = await run_inputs(fake, g, tid, attempt=3)
        assert len(fake.content_requests()) == 2
        assert isinstance(third, InputsOk) and third.inputs[0].reused is False
        assert f.read_bytes() == data
        assert (f.stat().st_mode & 0o777) == 0o400

    async def test_removes_unlisted_file_on_next_run(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        fake.add(tid, "old.txt", b"old")
        fake.add(tid, "keep.txt", b"keep")
        await run_inputs(fake, g, tid)
        fake.items = [i for i in (fake.items or []) if i["name"] == "keep.txt"]
        await run_inputs(fake, g, tid, attempt=2)
        d = Path(task_inputs_path(g, tid))
        assert not (d / "old.txt").exists()
        assert (d / "keep.txt").exists()

    async def test_never_reads_partial_of_another_task(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        other = str(uuid.uuid4())
        item = fake.add(tid, "p.diff", b"payload")
        od = task_inputs_path(g, other)
        os.makedirs(os.path.join(od, ".partial"), mode=0o700, exist_ok=True)
        os.chmod(os.path.join(g, TASK_INPUTS_DIR), 0o700)
        os.chmod(od, 0o700)
        Path(od, ".partial", f"{item['id']}.part").write_text("pay")
        res, _ = await run_inputs(fake, g, tid)
        assert res.ok
        assert fake.content_requests()[0][1] is None

    async def test_reports_nothing_without_shared_inputs(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        res, receipts = await run_inputs(fake, g, str(uuid.uuid4()))
        assert res == InputsOk([], manifest=None)
        assert receipts == []
        assert not Path(g, TASK_INPUTS_DIR).exists()
        assert task_input_lines(str(uuid.uuid4()), []) == []

    async def test_keeps_content_host_paths_and_tokens_out_of_errors_and_receipts(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        secret = b"SECRET-CONTENT-argus_agent_tok"
        item = fake.add(tid, "p.diff", secret, Behaviour(corrupt=float("inf")))
        res, receipts = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        text = repr((res, receipts))
        assert "SECRET" not in text
        assert g not in text
        assert fake.base not in text


class TestPromptBlock:
    async def test_holds_trusted_metadata_and_rules_never_content(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        g = make_group(tmp_path)
        tid = str(uuid.uuid4())
        data = patch_fixture()
        item = fake.add(tid, "recovered.patch", data)
        failed = fake.add(tid, "gone.txt", b"x", Behaviour(status=404))
        res, _ = await run_inputs(
            fake, g, tid, required=RequiredInput(item["id"], item["sha256"])
        )
        assert isinstance(res, InputsOk)
        text = "\n".join(task_input_lines(tid, res.inputs))
        assert (
            f"- /workspace/agent/task-inputs/{tid}/recovered.patch · "
            f"{len(data)} bytes · sha256 {item['sha256']} · required"
        ) in text
        assert f"node /workspace/agent/task-inputs/{tid}/verify-inputs.mjs" in text
        assert "Read these files in place" in text
        assert "Do not re-download" in text
        assert "git apply --check" in text
        assert "ask for assistance" in text
        assert (
            f"input {failed['id']} could not be materialized (env_input_unavailable)"
            in text
        )
        assert "café" not in text
        assert "diff --git" not in text
        assert fake.base not in text
        assert g not in text


class TestVerifierAndConsumedRelay:
    async def _materialized(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> tuple[str, str, dict[str, Any], bytes, str]:
        g = make_group(tmp_path, "g")
        tid = str(uuid.uuid4())
        data = patch_fixture()
        item = fake.add(tid, "recovered.patch", data)
        res, _ = await run_inputs(fake, g, tid, attempt=2)
        assert res.ok
        return g, tid, item, data, task_inputs_path(g, tid)

    async def test_verifier_uses_only_node_fs_and_crypto(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        _, _, _, _, d = await self._materialized(tmp_path, fake)
        verifier = Path(d, INPUT_VERIFIER)
        src = verifier.read_text(encoding="utf-8")
        imports = sorted(re.findall(r'from "([^"]+)"', src))
        assert imports == ["node:crypto", "node:fs"]
        assert (verifier.lstat().st_mode & 0o777) == 0o400

    async def test_verifier_passes_and_consumed_receipts_match(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        node = shutil.which("node")
        assert node is not None
        _, _, item, data, d = await self._materialized(tmp_path, fake)
        assert await consumed_receipts(d) == []
        out = subprocess.run(
            [node, os.path.join(d, INPUT_VERIFIER)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0
        assert out.stdout.strip() == f"recovered.patch {len(data)} {item['sha256']} ok"
        consumed = json.loads(Path(d, INPUT_CONSUMED).read_text())
        assert consumed["attempt"] == 2
        assert await consumed_receipts(d) == [
            InputReceipt(item["id"], "consumed", sha256=item["sha256"], size=len(data))
        ]

    async def test_verifier_fails_on_corrupted_file_and_writes_no_consumed(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        node = shutil.which("node")
        assert node is not None
        _, _, _, _, d = await self._materialized(tmp_path, fake)
        f = Path(d, "recovered.patch")
        f.chmod(0o600)
        buf = bytearray(f.read_bytes())
        buf[100] ^= 1
        f.write_bytes(bytes(buf))
        out = subprocess.run(
            [node, os.path.join(d, INPUT_VERIFIER)],
            capture_output=True,
            text=True,
        )
        assert out.returncode != 0
        assert re.search(r"recovered\.patch \d+ [0-9a-f]{64} FAIL", out.stdout)
        assert not Path(d, INPUT_CONSUMED).exists()
        assert await consumed_receipts(d) == []

    async def test_verifier_fails_on_symlink_in_place_of_input(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        node = shutil.which("node")
        assert node is not None
        _, _, _, _, d = await self._materialized(tmp_path, fake)
        f = Path(d, "recovered.patch")
        copy = tmp_path / "copy"
        copy.write_bytes(f.read_bytes())
        f.unlink()
        os.symlink(copy, f)
        out = subprocess.run(
            [node, os.path.join(d, INPUT_VERIFIER)],
            capture_output=True,
            text=True,
        )
        assert out.returncode != 0

    async def test_relays_only_entries_verified_for_same_attempt(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        _, tid, item, data, d = await self._materialized(tmp_path, fake)

        def forge(body: object) -> None:
            p = Path(d, INPUT_CONSUMED)
            p.unlink(missing_ok=True)
            p.write_text(body if isinstance(body, str) else json.dumps(body))

        entry = {"artifact_id": item["id"], "size": len(data), "sha256": item["sha256"]}
        forge({"task_id": tid, "attempt": 1, "inputs": [entry]})
        assert await consumed_receipts(d) == []
        forge({"task_id": str(uuid.uuid4()), "attempt": 2, "inputs": [entry]})
        assert await consumed_receipts(d) == []
        forge({"task_id": tid, "attempt": 2, "inputs": [{**entry, "sha256": "e" * 64}]})
        assert await consumed_receipts(d) == []
        forge(
            {
                "task_id": tid,
                "attempt": 2,
                "inputs": [{**entry, "artifact_id": str(uuid.uuid4())}],
            }
        )
        assert await consumed_receipts(d) == []
        forge({"task_id": tid, "attempt": 2, "inputs": [entry, entry]})
        assert len(await consumed_receipts(d)) == 1
        forge("not json at all {")
        assert await consumed_receipts(d) == []

    async def test_ignores_oversized_fifo_or_symlink_consumed_or_manifest(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        _, tid, item, data, d = await self._materialized(tmp_path, fake)
        entry = {"artifact_id": item["id"], "size": len(data), "sha256": item["sha256"]}
        good = json.dumps({"task_id": tid, "attempt": 2, "inputs": [entry]})
        cfile = Path(d, INPUT_CONSUMED)

        cfile.write_text(good + (" " * (1024 * 1024)))
        assert await consumed_receipts(d) == []

        cfile.unlink()
        os.mkfifo(cfile)
        assert await consumed_receipts(d) == []

        cfile.unlink()
        elsewhere = tmp_path / "consumed.json"
        elsewhere.write_text(good)
        os.symlink(elsewhere, cfile)
        assert await consumed_receipts(d) == []

        cfile.unlink()
        cfile.write_text(good)
        assert len(await consumed_receipts(d)) == 1

        manifest = Path(d, INPUT_MANIFEST)
        manifest.unlink()
        os.mkfifo(manifest)
        assert await consumed_receipts(d) == []

    def test_generated_verifier_rejects_symlink_fifo_oversized_manifest(
        self, tmp_path: Path
    ) -> None:
        node = shutil.which("node")
        assert node is not None

        def verifier_dir(name: str) -> tuple[Path, str, Path]:
            d = tmp_path / name
            d.mkdir(parents=True, exist_ok=True)
            payload = b"payload"
            (d / INPUT_VERIFIER).write_text(VERIFY_INPUTS_SOURCE)
            (d / "in.txt").write_bytes(payload)
            manifest = json.dumps(
                {
                    "task_id": str(uuid.uuid4()),
                    "attempt": 1,
                    "inputs": [
                        {
                            "artifact_id": str(uuid.uuid4()),
                            "name": "in.txt",
                            "size": len(payload),
                            "sha256": sha(payload),
                            "state": "verified",
                        }
                    ],
                }
            )
            return d, manifest, d / INPUT_MANIFEST

        def run_verify(d: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [node, str(d / INPUT_VERIFIER)],
                capture_output=True,
                text=True,
                timeout=5,
            )

        d_ok, manifest, mfile = verifier_dir("ok")
        mfile.write_text(manifest)
        ok_out = run_verify(d_ok)
        assert ok_out.returncode == 0
        assert re.search(r"^in\.txt 7 [0-9a-f]{64} ok$", ok_out.stdout, re.MULTILINE)
        assert (d_ok / INPUT_CONSUMED).exists()

        for kind in ("symlink", "fifo", "oversized"):
            d, manifest, mfile = verifier_dir(f"bad-{kind}")
            if kind == "symlink":
                elsewhere = tmp_path / "manifest-elsewhere.json"
                elsewhere.write_text(manifest)
                os.symlink(elsewhere, mfile)
            elif kind == "fifo":
                os.mkfifo(mfile)
            else:
                mfile.write_text(manifest + (" " * (1024 * 1024)))
            out = run_verify(d)
            assert out.returncode == 1
            assert out.stdout.strip() == "manifest.json - - FAIL"
            assert not (d / INPUT_CONSUMED).exists()

    async def test_relays_nothing_when_task_dir_is_link(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        _, tid, item, data, d = await self._materialized(tmp_path, fake)
        entry = {"artifact_id": item["id"], "size": len(data), "sha256": item["sha256"]}
        Path(d, INPUT_CONSUMED).write_text(
            json.dumps({"task_id": tid, "attempt": 2, "inputs": [entry]})
        )
        os.rename(d, f"{d}.moved")
        os.symlink(f"{d}.moved", d)
        assert await consumed_receipts(d) == []

    async def test_drops_stale_consumed_on_rematerialization(
        self, tmp_path: Path, fake: FakeInputsArgus
    ) -> None:
        node = shutil.which("node")
        assert node is not None
        g, tid, _, _, d = await self._materialized(tmp_path, fake)
        subprocess.run([node, os.path.join(d, INPUT_VERIFIER)], check=True)
        assert Path(d, INPUT_CONSUMED).exists()
        with contextlib.suppress(OSError):
            await run_inputs(fake, g, tid, attempt=3)
        assert not Path(d, INPUT_CONSUMED).exists()
