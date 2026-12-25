"""The claim with proxy delivery: leases as delivered, per-attempt CONNECT settings,
the mounted CA, and no raw credential or CONNECT password anywhere."""

import logging
import os
import stat
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from argus_core.accounts import AccountLease
from argus_core.tasks import ClaimedTask, TaskResult
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.proxy_ca import ProxyCa, ProxyUnavailable
from argus_worker.sessions import wiring
from argus_worker.sessions.base import Directive, ScriptedSession
from argus_worker.sessions.wiring import CA_CONTAINER_PATH
from argus_worker.workspace.depcache import DepCache
from worker_support import (
    CA_PEM,
    FakeArgus,
    err,
    lease_json,
    make_worker,
    task_json,
)

CLAIM = "POST /tasks/claim"
COMPLETE = "POST /tasks/{id}/complete"
FAIL = "POST /tasks/{id}/fail"
LEASE = "POST /accounts/lease"
CA = "GET /proxy/ca.pem"
PASSWORD = "connect-pw-9f3a"
CONNECT = f"http://agent-1:{PASSWORD}@172.17.0.1:10256"


def done() -> Directive:
    return Directive("complete", result=TaskResult(summary="ok"))


def claim_with(**over: Any) -> FakeArgus:
    fake = FakeArgus()
    fake.on(
        CLAIM,
        task_json(engine_lease=lease_json(connect_url=CONNECT), **over),
    )
    return fake


async def test_no_lease_call_at_attempt_start_and_the_claim_asks_for_proxy() -> None:
    fake = claim_with(executor_lease=lease_json("executor", connect_url=CONNECT))
    session = ScriptedSession([done()])
    worker, _, _ = make_worker(fake, [session])
    await worker.run()

    assert fake.bodies(CLAIM)[0]["credential_delivery"] == "proxy"
    assert LEASE not in fake.seen()
    assert set(session.ctx.leases) == {"engine", "executor"}  # type: ignore[union-attr] — ctx is set once the session runs
    assert session.started[0].engine_lease is None
    assert session.started[0].executor_lease is None


async def test_proxy_codex_lease_may_carry_only_chatgpt_workspace_id() -> None:
    lease = lease_json(connect_url=CONNECT) | {
        "provider": "openai",
        "kind": "subscription",
        "credential": {"chatgpt_workspace_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890"},
    }
    fake = FakeArgus()
    fake.on(CLAIM, task_json(engine_lease=lease))
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    assert FAIL not in fake.seen()
    assert "run" in docker.verbs()


@pytest.mark.parametrize(
    "bad",
    [
        {"credential": {"api_key": "sk-raw-key"}},
        {"proxy": None},
        {"credential": {"api_key": "sk-raw-key"}, "proxy": None},
    ],
)
async def test_an_inline_claim_lease_is_refused_and_nothing_starts(
    bad: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    lease = lease_json() | bad
    fake = FakeArgus()
    fake.on(CLAIM, task_json(engine_lease=lease))
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    (fail,) = fake.bodies(FAIL)
    assert "lease_not_proxied" in fail["error"]
    assert fail["reason"] == "channel_error"  # it repeats: back off, and bounded
    assert "sk-raw-key" not in str(fake.calls) + caplog.text
    assert "run" not in docker.verbs()
    assert not session.started
    assert LEASE not in fake.seen()


async def test_a_refused_account_lease_is_admission_not_the_workers_word() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    fake.on(LEASE, err(409, "no_account", "no usable engine account"))
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    (fail,) = fake.bodies(FAIL)
    assert fail["reason"] == "account_unavailable"
    assert "no usable engine account" in fail["error"]
    assert "run" not in docker.verbs()


async def test_a_local_lease_is_used_as_delivered() -> None:
    local = lease_json(provider="local") | {
        "proxy": None,
        "credential": {"base_url": "http://127.0.0.1:11434", "auth_token": "x"},
    }
    fake = FakeArgus()
    fake.on(CLAIM, task_json(engine_lease=local))
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(fake, [session])
    await worker.run()

    assert FAIL not in fake.seen()
    assert session.ctx.leases["engine"].provider == "local"  # type: ignore[union-attr] — ctx is set once the session runs
    assert "run" in docker.verbs()


async def test_claim_without_a_lease_reads_the_held_one_with_proxy_delivery() -> None:
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    session = ScriptedSession([done()])
    worker, _, _ = make_worker(fake, [session])
    await worker.run()

    assert [b["credential_delivery"] for b in fake.bodies(LEASE)] == ["proxy"]


async def test_proxy_disabled_on_claim_backs_off_instead_of_spinning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeArgus()
    fake.on(CLAIM, err(409, "credential_proxy_disabled", "the proxy is disabled"))
    worker, docker, _ = make_worker(fake, [])
    # one refused claim, then the stop set during the back-off ends the loop
    fake.hooks[CLAIM] = worker.request_stop
    with caplog.at_level(logging.ERROR):
        await worker.run()

    assert len(fake.bodies(CLAIM)) == 1
    assert "ARGUS_CREDENTIAL_PROXY_BIND" in caplog.text
    assert "argus worker setup --native" in caplog.text
    assert "run" not in docker.verbs()


async def test_ca_is_fetched_stored_0644_and_mounted_read_only(tmp_path: Path) -> None:
    fake = claim_with()
    session = ScriptedSession([done()])
    ca = ProxyCa(tmp_path / "ca")
    worker, docker, _ = make_worker(fake, [session], ca=ca)
    await worker.run()

    assert ca.path.read_text() == CA_PEM
    assert stat.S_IMODE(ca.path.stat().st_mode) == 0o644
    assert stat.S_IMODE(ca.path.parent.stat().st_mode) == 0o755
    args = docker.run_args()
    assert f"{ca.path}:{CA_CONTAINER_PATH}:ro" in args
    mounts = [a for i, a in enumerate(args) if args[i - 1] == "-v"]
    assert len(mounts) == 2  # the workspace root and the CA, nothing else
    ctx = session.ctx
    assert ctx is not None
    assert ctx.proxy.ca_file == CA_CONTAINER_PATH
    assert ctx.proxy.connect_url == CONNECT


async def test_ca_is_fetched_at_startup_and_rewritten_only_when_it_changes(
    tmp_path: Path,
) -> None:
    fake = claim_with()
    changed = "-----BEGIN CERTIFICATE-----\nNEW\n-----END CERTIFICATE-----\n"
    fake.on(CA, httpx.Response(200, text=CA_PEM), httpx.Response(200, text=changed))
    ca = ProxyCa(tmp_path)
    worker, _, _ = make_worker(fake, [ScriptedSession([done()])], ca=ca)
    await worker.run()

    assert fake.seen().count(CA) == 2  # startup, then the attempt re-check
    assert ca.path.read_text() == changed


async def test_proxy_disabled_at_startup_fails_clearly(tmp_path: Path) -> None:
    fake = FakeArgus()
    fake.on(CA, err(409, "credential_proxy_disabled"))
    worker, _, _ = make_worker(fake, [], ca=ProxyCa(tmp_path))
    with pytest.raises(ProxyUnavailable, match="ARGUS_CREDENTIAL_PROXY_BIND"):
        await worker.run()
    assert CLAIM not in fake.seen()
    assert fake.seen()[-1] == "POST /agents/me/leave"


@pytest.mark.parametrize("kind", ["subscription", "api_key"])
async def test_mode_b_engines_get_the_delivered_connect_url(
    tmp_path: Path, kind: str
) -> None:
    cursor = lease_json(provider="cursor", connect_url=CONNECT)
    cursor["kind"] = kind
    fake = FakeArgus()
    fake.on(CLAIM, task_json(engine_lease=cursor))
    session = ScriptedSession([done()])
    worker, _, _ = make_worker(fake, [session], ca=ProxyCa(tmp_path))
    await worker.run()

    ctx = session.ctx
    assert ctx is not None
    w = wiring.cursor(ctx.leases["engine"], ctx.proxy)  # raised WiringError before
    assert w.env["HTTPS_PROXY"] == CONNECT
    assert w.env["SSL_CERT_FILE"] == CA_CONTAINER_PATH
    assert w.env["NODE_EXTRA_CA_CERTS"] == CA_CONTAINER_PATH
    assert w.env["GIT_SSL_CAINFO"] == CA_CONTAINER_PATH


async def test_no_connect_password_or_token_in_logs_failures_or_progress(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    caplog.set_level(logging.DEBUG)
    fake = claim_with()
    session = ScriptedSession([Directive("fail", "boom", reason="verification_failed")])
    worker, _docker, _ = make_worker(fake, [session], ca=ProxyCa(tmp_path))
    await worker.run()

    reports = str([b for k, b in fake.calls if k != "POST /agents/register"])
    assert PASSWORD not in reports
    assert PASSWORD not in caplog.text
    ctx = session.ctx
    assert ctx is not None
    assert PASSWORD in ctx.exec.forbidden_values
    assert CONNECT in ctx.exec.forbidden_values


def test_host_side_git_gets_the_per_attempt_url_and_ca() -> None:
    hooks = NativeAttemptHooks(
        None,  # type: ignore[arg-type] — deliberately no client
        group_dir="/g",
        git_ca_path=CA_CONTAINER_PATH,
    )
    task = ClaimedTask.model_validate(
        task_json(project_repository="https://github.com/org/repo.git")
    )
    leases = {"engine": AccountLease.model_validate(lease_json(connect_url=CONNECT))}
    env: dict[str, str] = {}
    hooks.container_env(task, env, leases)
    assert env["HTTPS_PROXY"] == CONNECT
    assert env["GIT_SSL_CAINFO"] == CA_CONTAINER_PATH

    other = "http://agent-1:other-pw@172.17.0.1:10256"
    env = {}
    hooks.container_env(
        task,
        env,
        {"engine": AccountLease.model_validate(lease_json(connect_url=other))},
    )
    assert env["HTTPS_PROXY"] == other


def test_attach_bridge_env_points_at_the_native_group_dir() -> None:
    """`argus-task attach` defaults to the retired `/workspace/agent`; the native worker
    must say where its bridge and the allowed files are."""
    hooks = NativeAttemptHooks(None, group_dir="/g")  # type: ignore[arg-type] — hooks need no API client to build the env
    env: dict[str, str] = {}
    hooks.container_env(ClaimedTask.model_validate(task_json()), env, {})
    assert env["ARGUS_TASK_BRIDGE_DIR"] == "/g"
    assert env["ARGUS_TASK_ATTACH_ROOTS"] == "/g"


def _snapshot(top: Path) -> dict[str, tuple[int, int, int, str]]:
    """Everything a write would change below `top`: inode, mode, mtime and content."""
    found = {}
    for path in [top, *sorted(top.rglob("*"))]:
        st = path.lstat()
        text = path.read_text() if path.is_file() and not path.is_symlink() else ""
        found[str(path)] = (st.st_ino, st.st_mode, st.st_mtime_ns, text)
    return found


@pytest.mark.parametrize("cached", [False, True], ids=["cache-off", "cache-on"])
@pytest.mark.parametrize(
    "layout",
    ["in-mount", "other-instance", "link-into-mount", "link-in-mount", "no-root-yet"],
)
async def test_startup_writes_no_ca_through_a_task_writable_directory(
    tmp_path: Path, layout: str, cached: bool
) -> None:
    """A task of an earlier attempt, or of another instance, shares the worker's uid and
    can point any name inside its workspace elsewhere. The worker would follow it with
    its own mkdir, chmod and rename on its next start, before any mount is checked."""
    victim = tmp_path / "victim"
    (victim / "real").mkdir(parents=True)
    for private in (victim, victim / "real"):
        (private / "proxy-ca.pem").write_text("private")
        private.chmod(0o700)
    ws = tmp_path / "ws"
    mounted = ws / ("inst-2" if layout == "other-instance" else "inst-1")
    directory = mounted / "ca"
    if layout != "no-root-yet":
        mounted.mkdir(parents=True)
        (mounted / "ca").symlink_to(victim)  # what the task planted
    if layout == "link-into-mount":
        (tmp_path / "alias").symlink_to(mounted)
        directory = tmp_path / "alias" / "ca"
    elif layout == "link-in-mount":
        directory = mounted / "ca" / "real"
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(
        fake, [session], ca=ProxyCa(directory), ARGUS_WORKSPACES_ROOT=str(ws)
    )
    if cached:
        worker.dirs.dep_cache = DepCache(tmp_path / "store")
    before = _snapshot(tmp_path)
    with pytest.raises(ProxyUnavailable, match="ARGUS_PROXY_CA_DIR"):
        await worker.run()
    assert _snapshot(tmp_path) == before  # nothing created, chmod-ed or replaced
    assert "run" not in docker.verbs() and not session.started
    assert CLAIM not in fake.seen()
    assert fake.seen()[-1] == "POST /agents/me/leave"  # still leaves cleanly


@pytest.mark.parametrize("cached", [False, True], ids=["cache-off", "cache-on"])
@pytest.mark.parametrize("layout", ["nested", "linked"])
async def test_startup_writes_a_ca_beside_the_workspaces_and_runs(
    tmp_path: Path, layout: str, cached: bool
) -> None:
    """Positive control: a directory no task can write, missing parents included, or
    reached through the operator's own link, works with the cache off and on."""
    ws = tmp_path / "ws"
    (ws / "inst-1").mkdir(parents=True)
    directory = tmp_path / "state" / "deep" / "ca"
    if layout == "linked":
        (tmp_path / "disk").mkdir()
        (tmp_path / "state").symlink_to("disk")
    fake = FakeArgus()
    fake.on(CLAIM, task_json())
    session = ScriptedSession([done()])
    worker, docker, _ = make_worker(
        fake, [session], ca=ProxyCa(directory), ARGUS_WORKSPACES_ROOT=str(ws)
    )
    if cached:
        worker.dirs.dep_cache = DepCache(tmp_path / "store")
    await worker.run()
    pem = directory / "proxy-ca.pem"
    assert pem.read_text() == CA_PEM and pem.stat().st_mode & 0o777 == 0o644
    assert directory.stat().st_mode & 0o777 == 0o755
    assert [p.name for p in directory.iterdir()] == ["proxy-ca.pem"]
    assert any(a.startswith(f"{pem}:") for a in docker.run_args())
    assert session.stopped == 1 and (worker.dirs.dep_cache is not None) == cached


async def test_a_ca_directory_replaced_while_it_is_written_redirects_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The directory is judged and written through one open handle: a name swapped
    after it was judged does not move the chmod or the write."""
    directory, victim = tmp_path / "ca", tmp_path / "victim"
    victim.mkdir(mode=0o700)
    (victim / "proxy-ca.pem").write_text("private")
    before = _snapshot(victim)
    real = os.chmod

    def swap_then_chmod(*args: Any, **kwargs: Any) -> None:
        if not (tmp_path / "moved").exists():
            directory.rename(tmp_path / "moved")
            directory.symlink_to(victim)
        real(*args, **kwargs)

    monkeypatch.setattr("argus_worker.proxy_ca.os.chmod", swap_then_chmod)
    fake = FakeArgus()
    worker, _, _ = make_worker(fake, [])
    assert await ProxyCa(directory).refresh(worker.client)
    assert _snapshot(victim) == before
    assert (tmp_path / "moved" / "proxy-ca.pem").read_text() == CA_PEM
