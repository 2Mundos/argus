"""What a worker cannot do on a repository whose merge queue lands (merge queue spec 3.8)."""

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from argus_api.proxy.merge_guard import GuardRefused, guard
from argus_api.proxy.resolver import LeaseGrant, UpstreamCredential
from argus_api.proxy.reverse import ReverseProxy
from argus_api.proxy.scopes import Allow, Deny, ForgeTarget, ScopeSpec, decide
from argus_api.proxy.server import ProxyServer
from argus_api.proxy.tokens import TokenMinter

BASES = frozenset({"main"})
SHA, NEW = b"0" * 40, b"a" * 40
CAPS = b"\0 report-status side-band-64k"

GITHUB = ForgeTarget("github", "github.com", "acme", "app", guarded=BASES)
GITEA = ForgeTarget("gitea", "git.example.org", "acme", "app", guarded=BASES)


@pytest.mark.parametrize(
    ("method", "suffix", "allowed"),
    [
        ("GET", "/branches/main", True),
        ("GET", "", True),
        ("POST", "/pulls", True),
        ("PATCH", "/pulls/7", True),
        ("POST", "/pulls/7/reviews", True),
        ("POST", "/pulls/7/requested_reviewers", True),
        ("POST", "/issues", True),
        ("PATCH", "/issues/7", True),
        ("PUT", "/issues/7/labels", True),
        ("DELETE", "/issues/7/labels/3", True),
        ("POST", "/issues/7/comments", True),
        ("DELETE", "/issues/comments/9", True),
        ("PUT", "/pulls/7/merge", False),
        ("POST", "/pulls/7/merge", False),
        ("POST", "/pulls/7/merge/", False),
        ("POST", "/pulls/7/update", False),
        ("PUT", "/pulls/7/update-branch", False),
        ("POST", "/merges", False),
        ("PUT", "/contents/a.py", False),
        ("PATCH", "/git/refs/heads/main", False),
        ("PATCH", "/branch_protections/main", False),
        ("PUT", "/branches/main/protection", False),
        ("POST", "/statuses/" + "a" * 40, False),
        ("PATCH", "", False),
        ("DELETE", "", False),
    ],
)
def test_api_writes_are_an_allowlist(method: str, suffix: str, allowed: bool) -> None:
    for target, host, prefix in (
        (GITHUB, "api.github.com", ""),
        (GITEA, "git.example.org", "/api/v1"),
    ):
        path = f"{prefix}/repos/acme/app{suffix}"
        spec = ScopeSpec("repository", target.provider, forge=target)
        want = Allow(host, path, BASES) if allowed else Deny(403, "merge_queue_only")
        assert decide(spec, host, method, path) == want
        # Without a landing queue, nothing changes.
        free = replace(spec, forge=replace(target, guarded=frozenset()))
        assert decide(free, host, method, path) == Allow(host, path)


def pkt(line: bytes) -> bytes:
    return b"%04x%b" % (len(line) + 4, line)


def update(ref: bytes, new: bytes = NEW, caps: bytes = CAPS) -> bytes:
    return pkt(SHA + b" " + new + b" " + ref + caps + b"\n")


class Sink:
    """The upstream side of a relay."""

    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None: ...


def chunks(body: bytes, size: int) -> bytes:
    parts = [body[i : i + size] for i in range(0, len(body), size)]
    return b"".join(b"%x\r\n%b\r\n" % (len(p), p) for p in parts) + b"0\r\n\r\n"


async def run_guard(body: bytes, *headers: tuple[str, str], chunk: int = 0) -> bytes:
    """The body the forge would receive, unframed."""
    reader = asyncio.StreamReader()
    reader.feed_data(chunks(body, chunk) if chunk else body)
    reader.feed_eof()
    push = await guard(
        BASES,
        "/acme/app.git/git-receive-pack",
        headers,
        reader,
        bool(chunk),
        None if chunk else len(body),
    )
    assert push is not None
    sink = Sink()
    await push.relay(sink)  # type: ignore[arg-type]  # a writer that only collects
    if not chunk:
        return sink.data
    out, rest = b"", sink.data
    while (size := int((head := rest.split(b"\r\n", 1))[0], 16)) != 0:
        out, rest = out + head[1][:size], head[1][size + 2 :]
    assert head[1] == b"\r\n"
    return out


PACK = b"PACK" + bytes(range(256)) * 700  # more than one relayed piece


@pytest.mark.parametrize("chunk", [0, 100, 100_000])
@pytest.mark.parametrize(
    "commands",
    [
        b"",  # the empty request git sends to try its credentials
        update(b"refs/heads/feat/x"),
        update(b"refs/heads/main2") + update(b"refs/heads/old", SHA, b""),
        pkt(b"shallow " + NEW) + update(b"refs/heads/feat/x"),
    ],
)
async def test_a_push_to_other_branches_arrives_unchanged(
    commands: bytes, chunk: int
) -> None:
    body = commands + b"0000" + (PACK if commands else b"")
    assert await run_guard(body, chunk=chunk) == body


@pytest.mark.parametrize("chunk", [0, 7])
@pytest.mark.parametrize(
    ("body", "status"),
    [
        (update(b"refs/heads/main") + b"0000" + PACK, 403),
        (update(b"refs/heads/main", SHA) + b"0000", 403),  # a delete
        (update(b"refs/heads/x") + update(b"refs/heads/main", caps=b"") + b"0000", 403),
        (update(b"refs/tags/v1") + b"0000", 403),
        (update(b"refs/for/main") + b"0000", 403),
        (update(b"HEAD") + b"0000", 403),
        (pkt(b"push-cert\0caps\n") + b"0000", 403),
        (b"0004" + update(b"refs/heads/main") + b"0000", 400),
        (b"zzzz", 400),
        (update(b"refs/heads/x"), 400),  # no flush
        (update(b"refs/heads/x") * 700 + b"0000", 400),
        (b"", 400),
    ],
)
async def test_a_push_that_moves_a_base_or_cannot_be_read_is_refused(
    body: bytes, status: int, chunk: int
) -> None:
    with pytest.raises(GuardRefused) as err:
        await run_guard(body, chunk=chunk)
    assert err.value.status == status


async def test_a_request_the_check_would_misread_is_refused() -> None:
    body = update(b"refs/heads/x") + b"0000"
    with pytest.raises(GuardRefused):
        await run_guard(body, ("Content-Encoding", "gzip"))
    with pytest.raises(GuardRefused) as err:
        await guard(
            BASES,
            "/repos/acme/app/pulls",
            [("X-HTTP-Method-Override", "PUT")],
            asyncio.StreamReader(),
            False,
            None,
        )
    assert err.value.code == "merge_queue_only"


# ---------------------------------------------------------------- with real git


async def git(cwd: Path, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.org")
    proc = await asyncio.create_subprocess_exec(
        "git", *identity, *args,
        cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )  # fmt: skip
    out, _ = await proc.communicate(stdin or b"")
    assert proc.returncode is not None
    return proc.returncode, out


@dataclass
class Remote:
    bare: Path
    work: Path
    url: str
    chunked: list[bool]

    async def push(self, *args: str) -> tuple[int, str]:
        code, out = await git(self.work, *args)
        return code, out.decode()

    async def tip(self, branch: str) -> str:
        code, out = await git(self.bare, "rev-parse", f"refs/heads/{branch}")
        return out.decode().strip() if code == 0 else ""


@pytest.fixture
async def remote(tmp_path: Path) -> AsyncIterator[Remote]:
    """A bare repository served over smart HTTP, behind the proxy, with `main` guarded."""
    bare, work = tmp_path / "app.git", tmp_path / "work"
    work.mkdir()
    await git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    await git(work, "init", "-q", "-b", "main")
    (work / "a").write_text("a")
    await git(work, "add", "a")
    await git(work, "commit", "-qm", "one")
    await git(work, "push", "-q", str(bare), "main")
    chunked: list[bool] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        service = "receive-pack" if "receive-pack" in head else "upload-pack"
        if head.startswith("GET"):
            kind = "advertisement"
            _, out = await git(
                bare, service, "--stateless-rpc", "--advertise-refs", str(bare)
            )
            out = pkt(b"# service=git-%b\n" % service.encode()) + b"0000" + out
        else:
            kind = "result"
            chunked.append("transfer-encoding: chunked" in head.lower())
            body = b""
            if chunked[-1]:
                while size := int((await reader.readuntil(b"\r\n")).strip(), 16):
                    body += (await reader.readexactly(size + 2))[:-2]
            else:
                length = head.lower().split("content-length:")[1].split("\r\n")[0]
                body = await reader.readexactly(int(length))
            _, out = await git(bare, service, "--stateless-rpc", str(bare), stdin=body)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/x-git-%b-%b\r\n"
            b"Content-Length: %d\r\n\r\n%b"
            % (service.encode(), kind.encode(), len(out), out)
        )
        await writer.drain()
        writer.close()

    forge = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = forge.sockets[0].getsockname()[1]

    class Leases:
        async def resolve(self, lease_id: str) -> LeaseGrant:
            target = replace(GITEA, host=f"127.0.0.1:{port}")
            return LeaseGrant(
                "agent", None, lease_id, "acct", "repository", "gitea",
                ScopeSpec("repository", "gitea", forge=target),
                UpstreamCredential("bearer", "forge-secret"),
            )  # fmt: skip

    async def dial(
        scheme: str, host: str, port_: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_connection("127.0.0.1", port)

    minter = TokenMinter(tmp_path / "ca")
    proxy = ReverseProxy(minter, Leases(), connector=dial)  # type: ignore[arg-type]  # a stub resolver
    server = ProxyServer("127.0.0.1", 0, reverse=proxy.handle)
    await server.start()
    url = (
        f"http://x:{minter.mint('lease-1')}@127.0.0.1:{server.bound_port}"
        "/proxy/forge/lease-1/acme/app.git"
    )
    yield Remote(bare, work, url, chunked)
    await server.stop()
    forge.close()
    await forge.wait_closed()


async def test_git_pushes_branches_but_never_the_base(remote: Remote) -> None:
    before = await remote.tip("main")
    (remote.work / "big").write_bytes(os.urandom(3 * 1024 * 1024))
    await git(remote.work, "add", "big")
    await git(remote.work, "commit", "-qm", "two")
    # Larger than http.postBuffer: git tries its credentials, then sends chunks.
    code, out = await remote.push("push", remote.url, "HEAD:refs/heads/feat/x")
    assert code == 0, out
    assert remote.chunked[-1]
    assert await remote.tip("feat/x") != before
    code, out = await remote.push("push", remote.url, "HEAD:main")
    assert code != 0 and "403" in out, out
    for args in (("--force", "HEAD~0:main"), ("--delete", "main")):
        flag, ref = args
        code, out = await remote.push("push", flag, remote.url, ref)
        assert code != 0 and "403" in out, out
    assert await remote.tip("main") == before
    code, out = await remote.push("push", "--delete", remote.url, "feat/x")
    assert code == 0, out
    assert await remote.tip("feat/x") == ""
