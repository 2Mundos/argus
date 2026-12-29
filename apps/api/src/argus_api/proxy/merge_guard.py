"""What a worker may not do on a repository whose merge queue lands (merge queue spec
3.8, credential-proxy spec 3.3).

The queue is the only merger there, and the forge account the lease carries may be able
to merge. So API writes are an allowlist, and a push is let through only after its ref
updates were read. Those come before the pack, so the pack itself still streams.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Iterable

MERGE_QUEUE_ONLY = "merge_queue_only"
BAD_REQUEST = "bad_request"
PIECE = 64 * 1024
IDLE_TIMEOUT_S = 300.0
MAX_CHUNK_LINE = 8 * 1024
MAX_COMMANDS = 64 * 1024  # bytes of ref updates; a worker pushes one branch
MAX_DISCARD = 1024 * 1024

# The writes argus-task, argus-gitea-api, argus-github-api and the worker's git bridge
# make, relative to the repository. A merge is not one; neither is a commit status,
# which could stand in for a check the queue requires.
_N = r"[1-9][0-9]*"
_API_WRITES = tuple(
    (method, re.compile(path))
    for methods, path in (
        ("POST", "/pulls"),
        ("PATCH", f"/pulls/{_N}"),
        ("POST", f"/pulls/{_N}/(?:reviews|requested_reviewers)"),
        ("POST", "/issues"),
        ("PATCH", f"/issues/{_N}"),
        ("POST PUT", f"/issues/{_N}/labels"),
        ("DELETE", f"/issues/{_N}/labels/[^/]+"),
        ("POST", f"/issues/{_N}/comments"),
        ("PATCH DELETE", f"/issues/comments/{_N}"),
    )
    for method in methods.split()
)
_HEX = re.compile(rb"[0-9a-fA-F]+")
_COMMAND = re.compile(rb"[0-9a-f]{40,64} [0-9a-f]{40,64} refs/heads/([!-~]+)")


class GuardRefused(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


def api_allowed(method: str, suffix: str) -> bool:
    """`suffix` is the normalized path after the repository."""
    return method in ("GET", "HEAD") or any(
        method == m and path.fullmatch(suffix) for m, path in _API_WRITES
    )


class PushBody:
    """A request body whose start is read before the rest is relayed. Framing is
    undone and written again, so what was checked is what the forge receives."""

    def __init__(
        self, reader: asyncio.StreamReader, chunked: bool, length: int | None
    ) -> None:
        self._reader, self._chunked = reader, chunked
        self._left = 0 if chunked else length or 0
        self._done = not chunked and not self._left
        self._seen = b""  # read by `take`, to be relayed first
        self._at = 0

    async def _line(self) -> bytes:
        line = await asyncio.wait_for(self._reader.readuntil(b"\r\n"), IDLE_TIMEOUT_S)
        if len(line) > MAX_CHUNK_LINE:
            raise ConnectionError("chunk line too long")
        return line

    async def _piece(self) -> bytes:
        """The next decoded bytes, at most `PIECE`; empty at the end."""
        if self._done:
            return b""
        if not self._left:  # only when chunked
            size = (await self._line()).split(b";", 1)[0].strip()
            if not _HEX.fullmatch(size):
                raise ConnectionError("bad chunk size")
            self._left = int(size, 16)
            if not self._left:
                while await self._line() != b"\r\n":
                    pass  # trailers
                self._done = True
                return b""
        data = await asyncio.wait_for(
            self._reader.read(min(PIECE, self._left)), IDLE_TIMEOUT_S
        )
        if not data:
            raise ConnectionError("body ended early")
        self._left -= len(data)
        if not self._left:
            if not self._chunked:
                self._done = True
            elif await self._line() != b"\r\n":
                raise ConnectionError("missing chunk CRLF")
        return data

    async def take(self, count: int) -> bytes:
        while len(self._seen) < self._at + count:
            if not (data := await self._piece()):
                raise GuardRefused(400, BAD_REQUEST)
            self._seen += data
        self._at += count
        return self._seen[self._at - count : self._at]

    async def discard(self) -> None:
        """Read what a refused client is still sending, within reason: closing on
        unread data resets the connection, and git never sees the answer."""
        read = 0
        with contextlib.suppress(Exception):
            while read < MAX_DISCARD and (data := await self._piece()):
                read += len(data)

    async def relay(self, writer: asyncio.StreamWriter) -> None:
        data = self._seen or await self._piece()
        self._seen = b""
        while data:
            writer.write(b"%x\r\n%b\r\n" % (len(data), data) if self._chunked else data)
            await writer.drain()
            data = await self._piece()
        if self._chunked:
            writer.write(b"0\r\n\r\n")
            await writer.drain()


async def _check_commands(body: PushBody, bases: frozenset[str]) -> None:
    """Read the ref updates (gitprotocol-pack, "Reference Update Request") and refuse
    any that is not a branch other than a base."""
    total = 0
    while True:
        prefix = await body.take(4)
        if not re.fullmatch(rb"[0-9a-fA-F]{4}", prefix):
            raise GuardRefused(400, BAD_REQUEST)
        size = int(prefix, 16)
        if size == 0:  # flush: the pack follows
            return
        total += size
        if size <= 4 or total > MAX_COMMANDS:
            raise GuardRefused(400, BAD_REQUEST)
        # git reads each line up to its NUL; capabilities follow it.
        line = (await body.take(size - 4)).removesuffix(b"\n").split(b"\0", 1)[0]
        if line.startswith(b"shallow "):
            continue
        # Anything else, a signed push certificate included, is not a plain update.
        command = _COMMAND.fullmatch(line)
        if command is None or command[1].decode("ascii") in bases:
            raise GuardRefused(403, MERGE_QUEUE_ONLY)


async def guard(
    bases: frozenset[str],
    path: str,
    headers: Iterable[tuple[str, str]],
    reader: asyncio.StreamReader,
    chunked: bool,
    length: int | None,
) -> PushBody | None:
    """Check a request `scopes.decide` allowed on a guarded repository. Returns the
    body to relay when it had to be read, or raises `GuardRefused`."""
    named = {k.lower(): v.strip().lower() for k, v in headers}
    # GitHub runs `X-HTTP-Method-Override` instead of the method that was checked.
    if any("method-override" in name for name in named):
        raise GuardRefused(403, MERGE_QUEUE_ONLY)
    if not path.endswith("/git-receive-pack"):
        return None
    body = PushBody(reader, chunked, length)
    try:
        if named.get("content-encoding", "identity") != "identity":
            raise GuardRefused(400, BAD_REQUEST)
        await _check_commands(body, bases)
    except GuardRefused:
        await body.discard()
        raise
    except (OSError, TimeoutError, asyncio.IncompleteReadError) as exc:
        raise GuardRefused(400, BAD_REQUEST) from exc
    except asyncio.LimitOverrunError as exc:
        raise GuardRefused(400, BAD_REQUEST) from exc
    return body
