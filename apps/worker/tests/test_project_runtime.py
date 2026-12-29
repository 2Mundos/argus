"""Native worker project runtime parity (docs/specs/project-runtime.spec.md).

Verifies that `argus-worker` calls `/runtime/prepare`, runs tasks in the selected
derived project image (`argus-project-runtime:<project>-<key>`), confirms the
running container image via `/runtime/used`, holds on local/host errors without
spending attempts, and falls back to the base image only when disabled or on 404.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from api_support import insert_agent
from argus_api.config import Settings
from argus_api.db import Database
from argus_api.runtime import service as runtime_service
from argus_api.runtime.docker import KEY_LABEL, BuildResult, Daemon, ProbeResult
from argus_api.runtime.service import RuntimeManager
from argus_api.tasks import service as tasks_service
from argus_core.runtime import ComponentRef, RuntimeSpec, Selection
from argus_core.tasks import TaskCreate
from argus_worker.api_client import ArgusClient
from argus_worker.loop import Worker
from argus_worker.runner import ContainerRunner, DockerError
from argus_worker.runtime import ProjectRuntimeResolver
from argus_worker.sessions.base import Directive, ScriptedFactory, ScriptedSession
from worker_support import (
    AGENT_TOKEN,
    BOOTSTRAP,
    FakeArgus,
    StubDocker,
    err,
    make_settings,
    task_json,
)

BASE_REF = "ghcr.io/2mundos/argus-worker-agent:v0.34.3"
BASE_ID = "sha256:" + "1" * 64
DERIVED_REF = "argus-project-runtime:argus-000000000001"
DERIVED_ID = "sha256:" + "2" * 64


class _RuntimeStubDocker(StubDocker):
    def __init__(
        self,
        *,
        host_id: str = "daemon-1",
        arch: str = "x86_64",
        images: dict[str, str] | None = None,
        container_image_id: str = DERIVED_ID,
    ) -> None:
        super().__init__()
        self.host_id = host_id
        self.arch = arch
        self.images = images if images is not None else {BASE_REF: BASE_ID}
        self.container_image_id = container_image_id

    async def run(self, *args: str, **_kw: Any) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ("info", "--format"):
            return 0, f"{self.host_id}|linux/{self.arch}\n", ""
        if args[:2] == ("image", "inspect"):
            ref = args[-1]
            img_id = self.images.get(ref)
            if img_id is None:
                return 1, "", f"Error: No such image: {ref}"
            return 0, f"{img_id}\n", ""
        if args[0] == "inspect" and "{{.Image}}" in args:
            return 0, f"{self.container_image_id}\n", ""
        # Pop the duplicated append before delegating to StubDocker.run.
        self.calls.pop()
        return await super().run(*args)


def _ready_selection() -> dict[str, Any]:
    return {
        "state": "ready",
        "project": "argus",
        "declared": True,
        "build_key": "000000000001",
        "image": {
            "ref": DERIVED_REF,
            "id": DERIVED_ID,
            "base_ref": BASE_REF,
            "base_id": BASE_ID,
            "platform": "linux/amd64",
        },
        "tools": [
            {"name": "gitleaks", "ok": True, "output": "8.30.1"},
            {"name": "pnpm", "ok": True, "output": "10.0.0"},
        ],
        "services": [],
        "gaps": [],
        "task_held": False,
    }


def _make_runtime_worker(
    fake: FakeArgus,
    sessions: list[ScriptedSession],
    docker: _RuntimeStubDocker,
) -> Worker:
    settings = make_settings(ARGUS_AGENT_IMAGE=BASE_REF)
    client = ArgusClient(settings.api_url, transport=fake.transport())
    runner = ContainerRunner(
        docker, settings.instance_id, forbidden_values=[BOOTSTRAP, AGENT_TOKEN]
    )
    resolver = ProjectRuntimeResolver(docker, client, BASE_REF)
    worker = Worker(
        settings, client, ScriptedFactory(sessions), runner, runtime=resolver
    )
    fake.on_idle = worker.request_stop
    return worker


async def test_native_worker_uses_prepared_project_runtime_image_and_verifies_used() -> (
    None
):
    fake = FakeArgus()
    fake.on("POST /tasks/claim", task_json("t-rt-1", project="argus"))
    fake.on("POST /runtime/prepare", _ready_selection())
    fake.on(
        "POST /runtime/used",
        {
            "verified": True,
            "selected_image_id": DERIVED_ID,
            "used_image_id": DERIVED_ID,
        },
    )
    docker = _RuntimeStubDocker(container_image_id=DERIVED_ID)
    session = ScriptedSession([Directive("complete", "done")])
    worker = _make_runtime_worker(fake, [session], docker)
    await worker.run()

    prep = fake.bodies("POST /runtime/prepare")
    assert len(prep) == 1
    assert prep[0]["base_ref"] == BASE_REF
    assert prep[0]["base_id"] == BASE_ID
    assert prep[0]["platform"] == "linux/amd64"
    assert prep[0]["run_as"] == "1000:1000"

    run_args = docker.run_args()
    assert DERIVED_REF in run_args
    assert BASE_REF not in run_args

    used = fake.bodies("POST /runtime/used")
    assert len(used) == 1
    assert used[0]["image_id"] == DERIVED_ID
    assert "POST /tasks/{id}/complete" in fake.seen()


async def test_native_worker_does_not_start_container_when_runtime_preparing() -> None:
    fake = FakeArgus()
    fake.on("POST /tasks/claim", task_json("t-rt-2", project="argus"))
    fake.on(
        "POST /runtime/prepare",
        {
            "state": "preparing",
            "project": "argus",
            "declared": True,
            "build_key": "000000000001",
            "task_held": True,
        },
    )
    docker = _RuntimeStubDocker()
    session = ScriptedSession([Directive("complete", "should not run")])
    worker = _make_runtime_worker(fake, [session], docker)
    await worker.run()

    assert "run" not in docker.verbs()
    assert "POST /accounts/lease" not in fake.seen()
    assert "POST /tasks/{id}/complete" not in fake.seen()
    assert "POST /tasks/{id}/fail" not in fake.seen()


async def test_native_worker_stops_container_on_runtime_image_mismatch() -> None:
    fake = FakeArgus()
    fake.on("POST /tasks/claim", task_json("t-rt-3", project="argus"))
    fake.on("POST /runtime/prepare", _ready_selection())
    fake.on(
        "POST /runtime/used",
        err(409, "runtime_image_mismatch", "container ran wrong image"),
    )
    docker = _RuntimeStubDocker(container_image_id=BASE_ID)
    session = ScriptedSession([Directive("complete", "should not run")])
    worker = _make_runtime_worker(fake, [session], docker)
    await worker.run()

    assert "run" in docker.verbs()
    assert "rm" in docker.verbs()
    assert "POST /tasks/{id}/complete" not in fake.seen()


def _refused(_body: dict[str, Any]) -> Any:
    raise httpx.ConnectError("connection refused")


@pytest.mark.parametrize(
    ("image", "used", "runs", "held"),
    [
        # The worker sees the wrong image itself: no answer from Argus lets it run.
        (BASE_ID, err(503, "unavailable"), False, True),
        (BASE_ID, _refused, False, True),
        (DERIVED_ID, err(409, "stale_attempt"), False, False),
        (DERIVED_ID, err(409, "runtime_not_selected"), False, True),
        # The right image; only the record of it is missing.
        (DERIVED_ID, err(503, "unavailable"), True, False),
        (DERIVED_ID, _refused, True, False),
    ],
)
async def test_only_a_locally_verified_image_runs_without_an_answer(
    image: str, used: Any, runs: bool, held: bool
) -> None:
    fake = FakeArgus()
    fake.on("POST /tasks/claim", task_json("t-rt-6", project="argus"))
    fake.on("POST /runtime/prepare", _ready_selection())
    fake.on("POST /runtime/used", used)
    docker = _RuntimeStubDocker(container_image_id=image)
    session = ScriptedSession([Directive("complete", "done")])
    await _make_runtime_worker(fake, [session], docker).run()

    assert bool(session.started) is runs
    assert ("POST /runtime/hold" in fake.seen()) is held
    assert not docker.running_ids


async def test_a_failed_image_inspection_leaves_no_container() -> None:
    class Docker(_RuntimeStubDocker):
        async def run(self, *args: str, **kw: Any) -> tuple[int, str, str]:
            if args[0] == "inspect" and "{{.Image}}" in args:
                raise DockerError("the daemon does not answer")
            return await super().run(*args, **kw)

    fake = FakeArgus()
    fake.on("POST /tasks/claim", task_json("t-rt-7", project="argus"))
    fake.on("POST /runtime/prepare", _ready_selection())
    docker = Docker()
    session = ScriptedSession([Directive("complete", "never")])
    await _make_runtime_worker(fake, [session], docker).run()

    assert not session.started and not docker.running_ids
    assert "POST /runtime/hold" in fake.seen()


async def test_native_worker_falls_back_to_base_image_when_runtime_disabled_or_404() -> (
    None
):
    for reply in (
        {"state": "disabled", "project": "argus", "declared": False, "reason": "off"},
        httpx.Response(404, json={"detail": "Not Found"}),
    ):
        fake = FakeArgus()
        fake.on("POST /tasks/claim", task_json("t-rt-4", project="argus"))
        fake.on("POST /runtime/prepare", reply)
        docker = _RuntimeStubDocker()
        session = ScriptedSession([Directive("complete", "done")])
        worker = _make_runtime_worker(fake, [session], docker)
        await worker.run()

        assert BASE_REF in docker.run_args()
        assert "POST /runtime/used" not in fake.seen()
        assert "POST /tasks/{id}/complete" in fake.seen()


async def test_native_worker_holds_task_without_attempt_when_base_image_missing() -> (
    None
):
    fake = FakeArgus()
    fake.on("POST /tasks/claim", task_json("t-rt-5", project="argus"))
    docker = _RuntimeStubDocker(images={})
    session = ScriptedSession([Directive("complete", "should not run")])
    worker = _make_runtime_worker(fake, [session], docker)
    await worker.run()

    holds = fake.bodies("POST /runtime/hold")
    assert len(holds) == 1
    assert BASE_REF in holds[0]["error"]
    assert "run" not in docker.verbs()
    assert "POST /tasks/{id}/complete" not in fake.seen()


class _ApiFakeDocker:
    def __init__(
        self,
        *,
        base_ref: str = BASE_REF,
        base_id: str = BASE_ID,
        probe_overrides: dict[str, ProbeResult] | None = None,
    ) -> None:
        self.images: dict[str, str] = {base_ref: base_id}
        self.labels: dict[str, dict[str, str]] = {}
        self.probed: list[tuple[str, str]] = []
        self.built_dockerfiles: list[str] = []
        self.probe_overrides = probe_overrides or {}

    async def daemon(self) -> Daemon:
        return Daemon("daemon-native", "linux/amd64")

    async def image_id(self, ref: str) -> str | None:
        return self.images.get(ref)

    async def image_label(self, ref: str, label: str) -> str | None:
        return self.labels.get(ref, {}).get(label)

    async def tag(self, image_id: str, ref: str) -> None:
        self.images[ref] = image_id

    async def build(
        self, *, dockerfile, files, base, ref, key, timeout_s
    ) -> BuildResult:
        self.built_dockerfiles.append(dockerfile)
        self.images[ref] = DERIVED_ID
        self.labels[ref] = {KEY_LABEL: key}
        return BuildResult(True, "")

    async def probe(self, ref, probe, run_as) -> ProbeResult:
        self.probed.append((probe.name, run_as))
        if probe.name in self.probe_overrides:
            return self.probe_overrides[probe.name]
        py_ver = "Python 3.12.10" if "3.12" in probe.argv[-1] else "Python 3.13.18"
        outputs = {
            "git": "git version 2.47.2",
            "ssh": "OpenSSH_9.9p1",
            "node": "v22.24.0",
            "python": py_ver,
            "chromium": "/usr/bin/chromium\nChromium 135.0.7049.52 built on Debian GNU/Linux 13 (trixie)",
            "gitleaks": "8.30.1",
            "pnpm": "10.0.0",
        }
        return ProbeResult(True, outputs[probe.name])

    async def remove_owned_containers(self) -> int:
        return 0


async def test_api_runtime_manager_builds_argus_runtime_from_native_worker_pool_base(
    tmp_path: Path,
) -> None:
    """A `worker` pool declaring `argus-worker-agent` is an approved base for
    `argus`'s derived project runtime carrying `gitleaks`, `pnpm`, and `python`."""
    db = await Database.open(tmp_path / "argus.db", readers=2)
    try:
        docker = _ApiFakeDocker()
        manager = RuntimeManager(db, docker, Settings(data_dir=tmp_path))
        await insert_agent(db, "agent-native")
        async with db.write() as tx:
            await tx.conn.execute(
                "INSERT INTO pools (name, target, runtime, image, capabilities, max_replicas, config, created_at, updated_at)"
                " VALUES ('native-argus', 'docker', 'worker', ?, '[]', 1, ?, '2026-12-13T00:00:00Z', '2026-12-13T00:00:00Z')",
                (
                    BASE_REF,
                    json.dumps(
                        {
                            "worker": {
                                "agent_image": BASE_REF,
                                "workspaces_root": "/srv/argus/ws",
                            }
                        }
                    ),
                ),
            )
            await tx.conn.execute(
                "INSERT INTO projects (slug, name, description, created_at, updated_at)"
                " VALUES ('argus', 'Argus', '', '2026-12-13T00:00:00Z', '2026-12-13T00:00:00Z')"
            )
            await runtime_service.put_spec(
                tx,
                "argus",
                RuntimeSpec(
                    components=[
                        ComponentRef(id="git"),
                        ComponentRef(id="node", version="22"),
                        ComponentRef(id="python", version="3.12"),
                        ComponentRef(id="gitleaks", version="8.30.1"),
                        ComponentRef(id="pnpm", version="10.0.0"),
                    ]
                ),
                "human:test",
            )
            await tasks_service.create_task(
                tx, TaskCreate(project="argus", title="delivery check"), "human:test"
            )
        async with db.write() as tx:
            first = await tasks_service.claim(tx, "agent-native", [])
        assert first is not None
        from argus_core.runtime import PrepareRequest

        held = await manager.prepare(
            "agent-native",
            PrepareRequest(
                task_id=first.id,
                attempt=first.attempt,
                host_id="daemon-native",
                run_as="1000:1000",
                base_ref=BASE_REF,
                base_id=BASE_ID,
                platform="linux/amd64",
            ),
        )
        assert held.state == "preparing" and held.task_held
        assert await manager.work_once()

        async with db.write() as tx:
            second = await tasks_service.claim(tx, "agent-native", [])
        assert second is not None and second.id == first.id
        ready: Selection = await manager.prepare(
            "agent-native",
            PrepareRequest(
                task_id=second.id,
                attempt=second.attempt,
                host_id="daemon-native",
                run_as="1000:1000",
                base_ref=BASE_REF,
                base_id=BASE_ID,
                platform="linux/amd64",
            ),
        )
        assert ready.state == "ready"
        assert ready.image is not None and ready.image.ref.startswith(
            "argus-project-runtime:argus-"
        )
        assert {t.name for t in ready.tools if t.ok} >= {
            "git",
            "ssh",
            "node",
            "python",
            "gitleaks",
            "pnpm",
        }
        assert (
            "COPY --from=pnpm-build /out/pnpm /usr/local/lib/pnpm"
            in (docker.built_dockerfiles[0])
        )
        assert (
            "ENV UV_PYTHON_INSTALL_DIR=/home/node/.local/share/uv/python"
            in (docker.built_dockerfiles[0])
        )
        assert "chromium" not in docker.built_dockerfiles[0].lower()
    finally:
        await db.close()


def _deployed_argus_components(*, with_pnpm: bool = False) -> list[ComponentRef]:
    components = [
        ComponentRef(id="python", version="3.13"),
        ComponentRef(id="node", version="22"),
        ComponentRef(id="git"),
        ComponentRef(id="chromium", required=True),
        ComponentRef(id="gitleaks", version="8.30.1"),
    ]
    if with_pnpm:
        components.append(ComponentRef(id="pnpm", version="10.0.0"))
    return components


async def _setup_runtime_db(
    tmp_path: Path,
    *,
    project: str,
    spec: RuntimeSpec,
    pool_runtime: str = "worker",
    base_ref: str = BASE_REF,
    base_id: str = BASE_ID,
    probe_overrides: dict[str, ProbeResult] | None = None,
) -> tuple[Database, RuntimeManager, _ApiFakeDocker]:
    db = await Database.open(tmp_path / "argus.db", readers=2)
    docker = _ApiFakeDocker(
        base_ref=base_ref, base_id=base_id, probe_overrides=probe_overrides
    )
    manager = RuntimeManager(db, docker, Settings(data_dir=tmp_path))
    await insert_agent(db, "agent-rt")
    pool_config = (
        {"worker": {"agent_image": base_ref, "workspaces_root": "/srv/argus/ws"}}
        if pool_runtime == "worker"
        else {"nanoclaw": {"agent_image": base_ref}}
    )
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO pools (name, target, runtime, image, capabilities, max_replicas, config, created_at, updated_at)"
            " VALUES ('pool-rt', 'docker', ?, ?, '[]', 1, ?, '2026-12-13T00:00:00Z', '2026-12-13T00:00:00Z')",
            (pool_runtime, base_ref, json.dumps(pool_config)),
        )
        await tx.conn.execute(
            "INSERT INTO projects (slug, name, description, created_at, updated_at)"
            " VALUES (?, ?, '', '2026-12-13T00:00:00Z', '2026-12-13T00:00:00Z')",
            (project, project),
        )
        await runtime_service.put_spec(tx, project, spec, "human:test")
        await tasks_service.create_task(
            tx, TaskCreate(project=project, title="runtime regression"), "human:test"
        )
    return db, manager, docker


async def test_deployed_argus_declaration_provisions_chromium_without_dropping_delivery_tools(
    tmp_path: Path,
) -> None:
    """Reproduces the unchanged deployed Argus declaration (Python 3.13, Node 22,
    git, required chromium, Gitleaks 8.30.1) on the native worker base."""
    from argus_core.runtime import PrepareRequest

    db, manager, docker = await _setup_runtime_db(
        tmp_path,
        project="argus",
        spec=RuntimeSpec(components=_deployed_argus_components(with_pnpm=False)),
    )
    try:
        async with db.write() as tx:
            first = await tasks_service.claim(tx, "agent-rt", [])
        assert first is not None
        held = await manager.prepare(
            "agent-rt",
            PrepareRequest(
                task_id=first.id,
                attempt=first.attempt,
                host_id="daemon-native",
                run_as="1000:1000",
                base_ref=BASE_REF,
                base_id=BASE_ID,
                platform="linux/amd64",
            ),
        )
        assert held.state == "preparing" and held.task_held
        assert await manager.work_once()

        async with db.write() as tx:
            second = await tasks_service.claim(tx, "agent-rt", [])
        assert second is not None and second.id == first.id
        ready = await manager.prepare(
            "agent-rt",
            PrepareRequest(
                task_id=second.id,
                attempt=second.attempt,
                host_id="daemon-native",
                run_as="1000:1000",
                base_ref=BASE_REF,
                base_id=BASE_ID,
                platform="linux/amd64",
            ),
        )
        assert ready.state == "ready", ready.reason
        assert {t.name for t in ready.tools if t.ok} == {
            "git",
            "ssh",
            "python",
            "node",
            "chromium",
            "gitleaks",
        }
        assert all(run_as == "1000:1000" for _, run_as in docker.probed)
        df = docker.built_dockerfiles[0]
        assert "apt-get install -y --no-install-recommends chromium" in df
        assert "COPY --from=gitleaks-build /out/gitleaks /usr/local/bin/gitleaks" in df
        assert "RUN uv python install 3.13 && uv python find 3.13" in df
        assert "pnpm" not in df.lower()
        assert "--no-sandbox" not in df
    finally:
        await db.close()


async def test_deployed_argus_declaration_plus_pnpm_coexists_with_chromium_and_gitleaks(
    tmp_path: Path,
) -> None:
    """Deployed declaration plus pnpm 10.0.0 provisions Chromium, Gitleaks 8.30.1,
    and standalone pnpm 10.0.0 together on the native worker base."""
    from argus_core.runtime import PrepareRequest

    db, manager, docker = await _setup_runtime_db(
        tmp_path,
        project="argus",
        spec=RuntimeSpec(components=_deployed_argus_components(with_pnpm=True)),
    )
    try:
        async with db.write() as tx:
            first = await tasks_service.claim(tx, "agent-rt", [])
        assert first is not None
        await manager.prepare(
            "agent-rt",
            PrepareRequest(
                task_id=first.id,
                attempt=first.attempt,
                host_id="daemon-native",
                run_as="1000:1000",
                base_ref=BASE_REF,
                base_id=BASE_ID,
                platform="linux/amd64",
            ),
        )
        assert await manager.work_once()

        async with db.write() as tx:
            second = await tasks_service.claim(tx, "agent-rt", [])
        assert second is not None
        ready = await manager.prepare(
            "agent-rt",
            PrepareRequest(
                task_id=second.id,
                attempt=second.attempt,
                host_id="daemon-native",
                run_as="1000:1000",
                base_ref=BASE_REF,
                base_id=BASE_ID,
                platform="linux/amd64",
            ),
        )
        assert ready.state == "ready", ready.reason
        assert {t.name for t in ready.tools if t.ok} == {
            "git",
            "ssh",
            "python",
            "node",
            "chromium",
            "gitleaks",
            "pnpm",
        }
        df = docker.built_dockerfiles[0]
        assert "apt-get install -y --no-install-recommends chromium" in df
        assert "COPY --from=gitleaks-build /out/gitleaks /usr/local/bin/gitleaks" in df
        assert "COPY --from=pnpm-build /out/pnpm /usr/local/lib/pnpm" in df
        assert "rm -f /usr/local/bin/pnpm" in df
        assert "corepack" not in df.lower()
        assert "--no-sandbox" not in df
    finally:
        await db.close()


async def test_missing_browser_fails_verification_and_holds_task_as_runtime_failed(
    tmp_path: Path,
) -> None:
    """Negative regression: when required Chromium is missing or outputs no valid
    browser version, verification fails closed with `verification failed: chromium`
    and holds the task as `runtime_failed` without spending an attempt."""
    from argus_core.runtime import PrepareRequest

    for sub, bad_probe in (
        ("missing", ProbeResult(False, "")),
        ("non-version", ProbeResult(True, "/usr/bin/chromium")),
    ):
        sub_dir = tmp_path / sub
        sub_dir.mkdir()
        db, manager, _docker = await _setup_runtime_db(
            sub_dir,
            project="argus",
            spec=RuntimeSpec(components=_deployed_argus_components(with_pnpm=False)),
            probe_overrides={"chromium": bad_probe},
        )
        try:
            async with db.write() as tx:
                first = await tasks_service.claim(tx, "agent-rt", [])
            assert first is not None
            await manager.prepare(
                "agent-rt",
                PrepareRequest(
                    task_id=first.id,
                    attempt=first.attempt,
                    host_id="daemon-native",
                    run_as="1000:1000",
                    base_ref=BASE_REF,
                    base_id=BASE_ID,
                    platform="linux/amd64",
                ),
            )
            assert await manager.work_once()

            async with db.read() as conn:
                view = await runtime_service.view(conn, "argus")
                async with conn.execute(
                    "SELECT state, block_reason, attempt FROM tasks WHERE id = ?",
                    (first.id,),
                ) as cur:
                    row = await cur.fetchone()
            assert view.builds[0].state == "failed"
            assert view.builds[0].reason == "verification failed: chromium"
            assert row is not None
            assert row["state"] == "blocked"
            assert row["block_reason"] == "runtime_failed"
            assert row["attempt"] == 0
        finally:
            await db.close()


async def test_unrelated_project_has_no_chromium_layer(
    tmp_path: Path,
) -> None:
    """Unrelated projects without `chromium` get no Chromium or pnpm layers."""
    from argus_core.runtime import PrepareRequest

    unrel_dir = tmp_path / "unrelated"
    unrel_dir.mkdir()
    db2, manager2, docker2 = await _setup_runtime_db(
        unrel_dir,
        project="other",
        spec=RuntimeSpec(
            components=[
                ComponentRef(id="git"),
                ComponentRef(id="node", version="22"),
                ComponentRef(id="python", version="3.13"),
                ComponentRef(id="gitleaks", version="8.30.1"),
            ]
        ),
    )
    try:
        async with db2.write() as tx:
            first2 = await tasks_service.claim(tx, "agent-rt", [])
        assert first2 is not None
        await manager2.prepare(
            "agent-rt",
            PrepareRequest(
                task_id=first2.id,
                attempt=first2.attempt,
                host_id="daemon-native",
                run_as="1000:1000",
                base_ref=BASE_REF,
                base_id=BASE_ID,
                platform="linux/amd64",
            ),
        )
        assert await manager2.work_once()
        assert "chromium" not in docker2.built_dockerfiles[0].lower()
        assert "pnpm" not in docker2.built_dockerfiles[0].lower()
        assert "chromium" not in {name for name, _ in docker2.probed}
    finally:
        await db2.close()
