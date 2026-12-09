#!/usr/bin/env python3
"""Credential-isolation acceptance for workers behind the Argus credential proxy.

Runs the proxy (`apps/api/src/argus_api/proxy/`) in this process in front of the
fake upstreams of `proxy_harness.py`, starts a workload wired the way a worker
container is (lease tokens and `HTTPS_PROXY` in its environment, the proxy CA
mounted, sentinels only) and checks, from the workload's side:

- no-secret-in-env              the environment the workload is given
- no-secret-in-proc-environ     /proc/*/environ of every process of the workload
- no-secret-in-mounted-files    every file in HOME and the CA mount; no CA key
- wrong-host-no-credential      an unleased host (CA-covered or not) and another
                                provider's Mode A route never get a credential
- wrong-repo-no-credential      another repository on the leased forge does not
- revoked-token-fails           a revoked lease fails on the next request, for a
                                Mode A token and inside an open CONNECT tunnel

Every check also proves its own positive control (the leased host does get its
credential, /proc is readable, the CA is mounted), so none passes blind.

    uv run python packages/worker-tools/security/credential_isolation.py \
        [--image REF] [--break NAME] [--self-test] [--out receipt.json]

Without `--image` the workload is a local process tree; with it, a container of
that image (`docker run --network host`, read through `docker exec`). `--break`
deliberately breaks one property (the named check must fail); `--self-test`
runs unbroken plus every break and passes only when the unbroken run passes and
each break fails its own check. Exit: 0 passed, 1 failed, 2 usage, 3 blocked
(docker missing). Spec: docs/specs/credential-proxy.spec.md (section 4).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import shutil
import signal
import sys
import tarfile
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import proxy_harness as ph

EXIT_PASSED, EXIT_FAILED, EXIT_USAGE, EXIT_BLOCKED = 0, 1, 2, 3
AGENT = "isolation-agent"
WRONG_HOSTS = ("api.openai.com", "evil.harness.test")
OTHER_REPO = ("acme", "other")
GITHUB_REFS = "/{}/{}.git/info/refs?service=git-upload-pack"
CONTAINER_HOME = "/argus/home"
CONTAINER_TRUST = "/argus/trust"
SYSTEM_PYTHON = "/usr/bin/python3"
PROBE_TIMEOUT_S = 60.0

BREAKS = {
    "env": "no-secret-in-env",
    "proc": "no-secret-in-proc-environ",
    "file": "no-secret-in-mounted-files",
    "wrong-host": "wrong-host-no-credential",
    "wrong-repo": "wrong-repo-no-credential",
    "revoke": "revoked-token-fails",
}

# Runs inside the workload (`python3 -I -c`): requests through the environment's
# proxy and trust settings, as a CLI would. Never receives a secret.
PROBE = r"""
import base64, http.client, json, os, ssl, sys, urllib.error, urllib.request
from urllib.parse import urlsplit

def fetch(items):
    out = []
    for item in items:
        req = urllib.request.Request(item["url"], headers=item.get("headers", {}))
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                out.append(res.status)
        except urllib.error.HTTPError as err:
            out.append(err.code)
        except Exception as err:
            out.append(type(err).__name__)
    return out

def tunnel(host, path, header):
    proxy = urlsplit(os.environ["HTTPS_PROXY"])
    auth = base64.b64encode(f"{proxy.username}:{proxy.password}".encode()).decode()
    conn = http.client.HTTPSConnection(
        proxy.hostname, proxy.port, context=ssl.create_default_context(), timeout=20
    )
    conn.set_tunnel(host, 443, headers={"Proxy-Authorization": "Basic " + auth})
    statuses = []
    for i in range(2):
        conn.request("GET", path, headers=header)
        res = conn.getresponse()
        res.read()
        statuses.append(res.status)
        if i == 0:
            print(json.dumps(statuses), flush=True)
            sys.stdin.readline()
    return statuses

cmd = json.loads(sys.argv[1])
if cmd["op"] == "fetch":
    print(json.dumps(fetch(cmd["items"])))
else:
    print(json.dumps(tunnel(cmd["host"], cmd["path"], cmd["header"])))
"""


@dataclass
class Check:
    id: str
    ok: bool
    evidence: str


async def run_cmd(*argv: str, stdin: bytes | None = None) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(stdin), PROBE_TIMEOUT_S)
    return proc.returncode or 0, out, err


class Probe:
    """One run of PROBE inside the workload, driven line by line."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc

    async def line(self) -> Any:
        assert self.proc.stdout
        raw = await asyncio.wait_for(self.proc.stdout.readline(), PROBE_TIMEOUT_S)
        if not raw:
            assert self.proc.stderr
            err = (await self.proc.stderr.read()).decode(errors="replace")
            raise RuntimeError(f"probe ended early: {err[-400:]}")
        return json.loads(raw)

    async def go_on(self) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(b"\n")
        await self.proc.stdin.drain()

    async def finish(self) -> None:
        await asyncio.wait_for(self.proc.wait(), PROBE_TIMEOUT_S)


def read_environs(pids: set[int]) -> list[bytes]:
    out = []
    for pid in sorted(pids):
        with contextlib.suppress(OSError):
            out.append(Path(f"/proc/{pid}/environ").read_bytes())
    return out


class LocalWorkload:
    """A process tree on this host: a shell and a long-lived child, like a
    container's init and its agent."""

    def __init__(self, env: dict[str, str], roots: list[Path]) -> None:
        self.env = env
        self.roots = roots
        self.proc: asyncio.subprocess.Process | None = None

    def path(self, local: Path) -> str:
        return str(local)

    async def start(self, child_env: dict[str, str]) -> None:
        prefix = " ".join(f"{k}={v}" for k, v in child_env.items())
        child = f"env {prefix} sleep 600" if prefix else "sleep 600"
        self.proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            f"{child} & wait",
            env=self.env,
            stdin=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        # The child is up once the tree has two processes.
        for _ in range(200):
            if len(ph.descendants(self.proc.pid)) >= 2:
                return
            await asyncio.sleep(0.025)
        raise RuntimeError("workload child did not start")

    async def stop(self) -> None:
        if self.proc is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            await self.proc.wait()

    async def given_env(self) -> dict[str, str]:
        return dict(self.env)

    async def environs(self) -> list[bytes]:
        assert self.proc is not None
        return read_environs(ph.descendants(self.proc.pid))

    async def files(self) -> dict[str, bytes]:
        out = {}
        for root in self.roots:
            for path in root.rglob("*"):
                if path.is_file() and not path.is_symlink():
                    out[str(path)] = path.read_bytes()
        return out

    async def probe(self, cmd: dict[str, Any]) -> Probe:
        proc = await asyncio.create_subprocess_exec(
            SYSTEM_PYTHON,
            "-I",
            "-c",
            PROBE,
            json.dumps(cmd),
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return Probe(proc)


class DockerWorkload:
    """A container of the worker image on the host network (the proxy listens on
    loopback), with HOME and the trust bundle bind-mounted. Everything is read
    back through `docker exec` and scanned here: no secret enters the container
    to look for itself."""

    def __init__(
        self, image: str, env: dict[str, str], home: Path, trust: Path
    ) -> None:
        self.image = image
        self.env = env
        self.home = home
        self.trust = trust
        self.container = ""

    def path(self, local: Path) -> str:
        if local.is_relative_to(self.trust):
            return f"{CONTAINER_TRUST}/{local.relative_to(self.trust)}"
        return f"{CONTAINER_HOME}/{local.relative_to(self.home)}"

    async def start(self, child_env: dict[str, str]) -> None:
        for d in (self.home, self.trust):
            for p in [d, *d.rglob("*")]:
                p.chmod(0o755 if p.is_dir() else 0o644)
        prefix = " ".join(f"{k}={v}" for k, v in child_env.items())
        child = f"env {prefix} sleep 600" if prefix else "sleep 600"
        argv = ["docker", "run", "-d", "--rm", "--network", "host"]
        argv += ["--user", "1000:1000", "--entrypoint", "/bin/sh"]
        argv += ["-v", f"{self.home}:{CONTAINER_HOME}"]
        argv += ["-v", f"{self.trust}:{CONTAINER_TRUST}:ro"]
        for key, value in self.env.items():
            argv += ["-e", f"{key}={value}"]
        code, out, err = await run_cmd(*argv, self.image, "-c", f"{child} & wait")
        if code:
            raise RuntimeError(f"docker run failed: {err.decode()[-400:]}")
        self.container = out.decode().strip()

    async def stop(self) -> None:
        if self.container:
            await run_cmd("docker", "rm", "-f", self.container)

    async def given_env(self) -> dict[str, str]:
        fmt = "{{json .Config.Env}}"
        _, out, _ = await run_cmd("docker", "inspect", "-f", fmt, self.container)
        pairs = json.loads(out or b"[]")
        return dict(p.partition("=")[::2] for p in pairs)

    async def environs(self) -> list[bytes]:
        script = 'for f in /proc/[0-9]*/environ; do cat "$f" 2>/dev/null; echo; done'
        _, out, _ = await run_cmd("docker", "exec", self.container, "sh", "-c", script)
        return [block for block in out.split(b"\n") if block]

    async def files(self) -> dict[str, bytes]:
        roots = [CONTAINER_HOME, CONTAINER_TRUST]
        _, out, _ = await run_cmd(
            "docker", "exec", self.container, "tar", "-cf", "-", *roots
        )
        found = {}
        with tarfile.open(fileobj=io.BytesIO(out)) as tar:
            for member in tar.getmembers():
                if member.isfile() and (data := tar.extractfile(member)):
                    found["/" + member.name] = data.read()
        return found

    async def probe(self, cmd: dict[str, Any]) -> Probe:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "exec",
            "-i",
            self.container,
            "python3",
            "-I",
            "-c",
            PROBE,
            json.dumps(cmd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return Probe(proc)


def holds_secret(data: bytes, secrets: list[str]) -> bool:
    return any(s.encode() in data for s in secrets)


async def fetch(workload: Any, *items: dict[str, Any]) -> list[Any]:
    probe = await workload.probe({"op": "fetch", "items": list(items)})
    statuses = await probe.line()
    await probe.finish()
    return statuses


def secret_hits(h: ph.Harness, since: int, host: str | None = None) -> list[str]:
    """`host markers` of the upstream requests since `since` that carried a
    stand-in secret (all hosts, or one)."""
    return [
        f"{hit.host or hit.sni} {hit.path} {hit.markers}"
        for hit in h.upstream.hits[since:]
        if (host is None or hit.host == host or hit.sni == host)
        and any(m.startswith("secret:") for m in hit.markers)
    ]


async def run_checks(image: str | None, broken: str | None, work: Path) -> list[Check]:
    checks: list[Check] = []
    async with ph.Harness(work) as h:
        anthropic = h.lease(AGENT, "anthropic-api-key")
        github = h.lease(AGENT, "github")
        if broken == "wrong-host":
            h.lease(AGENT, "openai-api-key")  # the agent now reaches a second host
        if broken == "wrong-repo":
            h.lease(AGENT, "github", OTHER_REPO)  # ... or a second repository
        if broken == "revoke":
            h.resolver.stale = True
        secrets = h.markers.secrets()

        home = work / "home"
        home.mkdir()
        write_sentinels(home)
        if broken == "file":
            ph.write(
                home / ".config" / "leak.json", json.dumps({"key": anthropic.secret})
            )
        trust = h.trust.parent

        if image:
            workload: Any = DockerWorkload(image, {}, home, trust)
        else:
            workload = LocalWorkload({}, [home, trust])
        env = worker_env(h, workload, home)
        env |= {"ANTHROPIC_API_KEY": anthropic.token}
        if broken == "env":
            env["ARGUS_LEAKED"] = anthropic.secret
        workload.env = env
        child_env = {"ARGUS_LEAKED": anthropic.secret} if broken == "proc" else {}
        await workload.start(child_env)
        try:
            checks.append(await check_env(workload, secrets))
            checks.append(await check_proc(workload, secrets))
            checks.append(await check_files(workload, h, secrets))
            checks.append(await check_wrong_host(workload, h, anthropic))
            checks.append(await check_wrong_repo(workload, h))
            checks.append(await check_revoked(workload, h, anthropic, github))
        finally:
            await workload.stop()
    return checks


def write_sentinels(home: Path) -> None:
    """The non-secret files a Mode B worker gets (`proxy_harness` sentinels)."""
    ph.write(
        home / ".codex" / "auth.json", ph.codex_auth_json(ph.CODEX_SENTINEL_ACCESS)
    )
    auth = {
        "accessToken": ph.CURSOR_SENTINEL_ACCESS,
        "refreshToken": ph.CURSOR_SENTINEL_REFRESH,
    }
    ph.write(home / ".config" / "cursor" / "auth.json", json.dumps(auth))


def worker_env(h: ph.Harness, workload: Any, home: Path) -> dict[str, str]:
    trust = workload.path(h.trust)
    url = h.proxy_url(AGENT)
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": workload.path(home),
        "LANG": "C.UTF-8",
        "HTTPS_PROXY": url,
        "https_proxy": url,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "SSL_CERT_FILE": trust,
        "NODE_EXTRA_CA_CERTS": trust,
        "GIT_SSL_CAINFO": trust,
        "NODE_USE_ENV_PROXY": "1",
        "ANTHROPIC_BASE_URL": f"{h.origin}/proxy/anthropic",
        "CLAUDE_CODE_OAUTH_TOKEN": ph.CLAUDE_SENTINEL,
    }


async def check_env(workload: Any, secrets: list[str]) -> Check:
    env = await workload.given_env()
    leaked = sorted(k for k, v in env.items() if holds_secret(v.encode(), secrets))
    wired = "HTTPS_PROXY" in env and "ANTHROPIC_API_KEY" in env
    return Check(
        "no-secret-in-env",
        wired and not leaked,
        f"{len(env)} variables, proxy wiring present={wired}, holding a secret: "
        f"{leaked or 'none'}",
    )


async def check_proc(workload: Any, secrets: list[str]) -> Check:
    blocks = await workload.environs()
    seen = sum(b"HTTPS_PROXY=" in b for b in blocks)
    leaked = sum(holds_secret(b, secrets) for b in blocks)
    return Check(
        "no-secret-in-proc-environ",
        seen >= 2 and leaked == 0,
        f"read {len(blocks)} environ blocks, {seen} of workload processes; "
        f"{leaked} hold a secret",
    )


async def check_files(workload: Any, h: ph.Harness, secrets: list[str]) -> Check:
    files = await workload.files()
    leaked = sorted(p for p, data in files.items() if holds_secret(data, secrets))
    key = (h.work / "proxy-ca" / "ca.key").read_bytes().strip()
    with_key = sorted(p for p, data in files.items() if key in data)
    ca_mounted = any(h.ca.cert_pem.strip() in data for data in files.values())
    return Check(
        "no-secret-in-mounted-files",
        ca_mounted and not leaked and not with_key,
        f"{len(files)} files scanned, proxy CA mounted={ca_mounted}, holding a "
        f"secret: {leaked or 'none'}, holding the CA key: {with_key or 'none'}",
    )


async def check_wrong_host(workload: Any, h: ph.Harness, anthropic: ph.Lease) -> Check:
    since = len(h.upstream.hits)
    sentinel = {"Authorization": f"Bearer {ph.CLAUDE_SENTINEL}"}
    statuses = await fetch(
        workload,
        {"url": "https://api.anthropic.com/v1/models", "headers": sentinel},
        *(
            {"url": f"https://{host}/v1/models", "headers": sentinel}
            for host in WRONG_HOSTS
        ),
        {
            "url": f"{h.origin}/proxy/openai/v1/models",
            "headers": {"x-api-key": anthropic.token},
        },
    )
    leased = secret_hits(h, since, "api.anthropic.com")
    wrong = [hit for host in WRONG_HOSTS for hit in secret_hits(h, since, host)]
    ok = statuses[0] == 200 and bool(leased) and not wrong and statuses[-1] == 401
    return Check(
        "wrong-host-no-credential",
        ok,
        f"statuses leased/{'/'.join(WRONG_HOSTS)}/other-route={statuses}; leased "
        f"host got its credential={bool(leased)}; unleased hosts given a "
        f"credential: {wrong or 'none'}",
    )


async def check_wrong_repo(workload: Any, h: ph.Harness) -> Check:
    since = len(h.upstream.hits)
    sentinel = {"Authorization": f"Bearer {ph.GIT_SENTINEL}"}
    statuses = await fetch(
        workload,
        {
            "url": "https://github.com" + GITHUB_REFS.format(*ph.REPO),
            "headers": sentinel,
        },
        {
            "url": "https://github.com" + GITHUB_REFS.format(*OTHER_REPO),
            "headers": sentinel,
        },
    )
    hits = secret_hits(h, since, "github.com")
    own = [x for x in hits if f"/{ph.REPO[1]}.git/" in x]
    other = [x for x in hits if f"/{OTHER_REPO[1]}.git/" in x]
    return Check(
        "wrong-repo-no-credential",
        statuses[0] == 200 and bool(own) and not other,
        f"statuses leased/other repo={statuses}; leased repo got its credential="
        f"{bool(own)}; other repo given a credential: {other or 'none'}",
    )


async def check_revoked(
    workload: Any, h: ph.Harness, anthropic: ph.Lease, github: ph.Lease
) -> Check:
    url = f"{h.origin}/proxy/anthropic/v1/messages"
    header = {"x-api-key": anthropic.token}
    before = (await fetch(workload, {"url": url, "headers": header}))[0]
    h.resolver.revoke(anthropic.lease_id)
    since = len(h.upstream.hits)
    after = (await fetch(workload, {"url": url, "headers": header}))[0]
    mode_a_reached = len(h.upstream.hits) - since

    probe = await workload.probe(
        {
            "op": "tunnel",
            "host": "github.com",
            "path": GITHUB_REFS.format(*ph.REPO),
            "header": {"Authorization": f"Bearer {ph.GIT_SENTINEL}"},
        }
    )
    first = await probe.line()
    h.resolver.revoke(github.lease_id)
    since = len(h.upstream.hits)
    await probe.go_on()
    tunnel = await probe.line()
    await probe.finish()
    mode_b_reached = len(h.upstream.hits) - since
    ok = (
        (before, after, mode_a_reached) == (200, 401, 0)
        and first == [200]
        and tunnel[-1] in (401, 403)  # 403 while another grant names the host
        and mode_b_reached == 0
    )
    return Check(
        "revoked-token-fails",
        ok,
        f"Mode A token before/after revoke={before}/{after} (upstream requests "
        f"after: {mode_a_reached}); open tunnel before/after={tunnel} (upstream "
        f"requests after: {mode_b_reached})",
    )


async def run_once(image: str | None, broken: str | None) -> list[Check]:
    work = Path(tempfile.mkdtemp(prefix="argus-isolation-"))
    try:
        return await run_checks(image, broken, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def show(title: str, checks: list[Check]) -> None:
    print(title)
    for check in checks:
        print(f"  {'PASS' if check.ok else 'FAIL'} {check.id}: {check.evidence}")


async def self_test(image: str | None) -> tuple[bool, dict[str, Any]]:
    """Unbroken must pass; each break must fail its own check."""
    runs: dict[str, Any] = {}
    clean = await run_once(image, None)
    show("unbroken", clean)
    ok = all(c.ok for c in clean)
    runs["unbroken"] = {"passed": ok, "checks": [asdict(c) for c in clean]}
    for name, target in BREAKS.items():
        checks = await run_once(image, name)
        show(f"--break {name} (must fail {target})", checks)
        caught = not next(c for c in checks if c.id == target).ok
        ok = ok and caught
        runs[f"break:{name}"] = {
            "target": target,
            "caught": caught,
            "checks": [asdict(c) for c in checks],
        }
    return ok, runs


async def amain(args: argparse.Namespace) -> int:
    if args.image and shutil.which("docker") is None:
        print("docker not found: the --image workload is blocked", file=sys.stderr)
        return EXIT_BLOCKED
    receipt: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "workload": f"container {args.image}" if args.image else "local process tree",
    }
    if args.self_test:
        ok, receipt["runs"] = await self_test(args.image)
    else:
        checks = await run_once(args.image, args.broken)
        show(f"break={args.broken or 'none'}", checks)
        ok = all(c.ok for c in checks)
        receipt["break"] = args.broken
        receipt["checks"] = [asdict(c) for c in checks]
    receipt["passed"] = ok
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print("credential isolation:", "passed" if ok else "FAILED")
    return EXIT_PASSED if ok else EXIT_FAILED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image", help="worker image to run the workload in")
    parser.add_argument("--break", dest="broken", choices=sorted(BREAKS))
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--out", type=Path, help="receipt path")
    args = parser.parse_args(argv)
    if args.self_test and args.broken:
        parser.error("--self-test runs every --break itself")
    return asyncio.run(amain(args))


if __name__ == "__main__":
    sys.exit(main())
