"""Test helpers for the API tests (importable because of pytest `pythonpath`)."""

import threading
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

from argus_api.db import Database, ts
from argus_core.tasks import TaskResult
from fastapi.testclient import TestClient

DONE = TaskResult(summary="done")


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


async def insert_agent(db: Database, agent_id: str, state: str = "active") -> None:
    """Shortcut for tests that need an agent row but not the registration flow."""
    async with db.write() as tx:
        ended = ts(tx.now) if state in ("gone", "lost") else None
        await tx.conn.execute(
            "INSERT INTO agents (id, name, role, capabilities, state,"
            " last_heartbeat_at, created_at, ended_at)"
            " VALUES (?, ?, 'worker', '[]', ?, ?, ?, ?)",
            (agent_id, agent_id, state, ts(tx.now), ts(tx.now), ended),
        )


async def insert_project(db: Database, slug: str = "demo") -> None:
    """A project row for tests: tasks cannot live in the seeded `global` project."""
    async with db.write() as tx:
        await tx.conn.execute(
            "INSERT INTO projects (slug, name, description, created_at, updated_at)"
            " VALUES (?, ?, 'Test project.', ?, ?)",
            (slug, slug.title(), ts(tx.now), ts(tx.now)),
        )


class FakeTarget:
    """In-memory Target with switches for the failures the reconciler must survive."""

    def __init__(self) -> None:
        from argus_api.fleet.targets import ContainerSpec

        self.containers: dict[str, dict] = {}
        self.specs: dict[str, ContainerSpec] = {}
        self.reachable = True
        self.runtimes: list[str] = ["runc"]
        self.shares_filesystem = False
        self.labeled: dict[str, dict[str, str]] = {}  # image tag -> labels
        self.images: set[str] | None = None  # None: presence cannot be told
        # (image, path) -> contents; a missing key is a missing file. None: cannot tell
        self.image_files: dict[tuple[str, str], str] | None = None
        self.fail_start = False
        self.ambiguous_start = False  # creates the container, then reports failure
        self.fail_stop = False
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.paused: list[str] = []  # every pause call, in order
        self.unpaused: list[str] = []
        # Containers the runtime itself created (not started by Argus):
        # name -> {"label": key, "value": value}
        self.children: dict[str, dict] = {}
        # Extra (container, host path, running) mounts for workspace cleanup.
        self.mounts: list[tuple[str, str, bool]] = []
        self.mount_sources_extra: list = []  # full MountSource records
        self.mounts_error = False

    def _check(self) -> None:
        from argus_api.fleet.targets import TargetError

        if not self.reachable:
            raise TargetError("unreachable")

    async def probe(self):
        from argus_api.fleet.targets import TargetInfo

        self._check()
        return TargetInfo(
            version="test",
            runtimes=self.runtimes,
            cpus=4,
            memory_mb=8192,
            shares_filesystem=self.shares_filesystem,
        )

    async def mount_sources(self):
        from argus_api.fleet.targets import MountSource, TargetError

        self._check()
        if self.mounts_error:
            raise TargetError("listing failed")
        return [*(MountSource(*m) for m in self.mounts), *self.mount_sources_extra]

    async def labeled_images(self, key):
        from argus_api.fleet.targets import LabeledImage

        self._check()
        return [LabeledImage(t, labels) for t, labels in self.labeled.items()]

    async def image_present(self, image):
        self._check()
        return image in self.images if self.images is not None else None

    async def read_image_file(self, image, path):
        self._check()
        if self.image_files is None:
            return None
        return self.image_files.get((image, path), "")

    async def start(self, spec):
        from argus_api.fleet.targets import TargetError

        self._check()
        if spec.name in self.containers:
            return spec.name
        if self.fail_start:
            raise TargetError("image not found")
        self.containers[spec.name] = {
            "instance_id": spec.instance_id,
            "pool": spec.labels["argus.pool"],
            "status": "running",
            "exit_code": None,
            "image_digest": f"sha256:{spec.image}",
        }
        self.specs[spec.name] = spec
        self.started.append(spec.name)
        if self.ambiguous_start:
            raise TargetError("timed out waiting for the daemon")
        return spec.name

    async def stop(self, ref, *, grace):
        from argus_api.fleet.targets import TargetError

        self._check()
        if self.fail_stop:
            raise TargetError("stop failed")
        self.containers.pop(ref, None)
        self.children.pop(ref, None)
        self.stopped.append(ref)

    async def pause(self, ref):
        self._check()
        self.paused.append(ref)
        if ref in self.children:
            self.children[ref]["paused"] = True

    async def unpause(self, ref):
        self._check()
        self.unpaused.append(ref)
        if ref in self.children:
            self.children[ref]["paused"] = False

    async def list(self, labels):
        from argus_api.fleet.targets import ProviderInstance

        self._check()
        return [
            ProviderInstance(
                c["instance_id"],
                name,
                c["status"],
                c["exit_code"],
                c.get("image_digest"),
            )
            for name, c in self.containers.items()
            if c["pool"] == labels["argus.pool"]
        ]

    async def list_by_label(self, key):
        from argus_api.fleet.targets import LabeledContainer

        self._check()
        return [
            LabeledContainer(
                name, c["value"], True, c.get("paused", False), c.get("container_id")
            )
            for name, c in self.children.items()
            if c["label"] == key
        ]

    async def logs(self, ref, *, tail):
        return f"logs of {ref}"

    def exit(self, name: str, code: int = 1) -> None:
        self.containers[name] |= {"status": "exited", "exit_code": code}


# -- event streams ---------------------------------------------------------------------

KEEPALIVE = ": keepalive\n\n"


async def live(stream) -> None:
    """Read an event stream until its first keepalive: by then it has fixed its
    cursor and is waiting live, so an event recorded next is delivered."""
    while await anext(stream) != KEEPALIVE:
        pass


async def next_event(stream) -> str:
    """The next chunk that is not a keepalive."""
    while (chunk := await anext(stream)) == KEEPALIVE:
        pass
    return chunk


def signal_when_waiting(monkeypatch) -> threading.Event:
    """An event set when any request starts waiting on the event bus (a long-poll
    claim found nothing and is now blocked), for tests on another thread."""
    from argus_api.events import Subscription

    waiting = threading.Event()
    real = Subscription.next_matching

    async def next_matching(self, predicate):
        waiting.set()
        return await real(self, predicate)

    monkeypatch.setattr(Subscription, "next_matching", next_matching)
    return waiting


def count_passes(stats) -> Callable[[int], None]:
    """Count the finished passes of an app loop (its `LoopStats`) and return a
    blocking `wait(n)`: returns once `n` more passes have finished. The pass in
    flight when `wait` is called may have started before an action under test, so
    wait for one more pass than the action needs."""
    finished = threading.Condition()
    count = 0
    real = stats.record

    def record(duration_s: float, ok: bool = True) -> None:
        nonlocal count
        real(duration_s, ok)
        with finished:
            count += 1
            finished.notify_all()

    stats.record = record

    def wait(n: int) -> None:
        with finished:
            goal = count + n
            finished.wait_for(lambda: count >= goal)

    return wait


def add_forge(
    client: TestClient,
    host: str,
    project: str = "demo",
    *,
    username: str = "bot",
    token: str = "dummy-token",
    access: str = "read_write",
) -> dict:
    """The project's forge integration (forge integrations spec 3.2); the project
    must already resolve a repository on `host`."""
    config = (
        {"host": host} if host == "github.com" else {"host": host, "username": username}
    )
    res = client.post(
        f"/api/projects/{project}/integrations",
        json={
            "kind": "forge",
            "name": "forge",
            "access": access,
            "config": config,
            "secret": {"token": token},
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def refresh_delivery(client: TestClient, task_id: str) -> None:
    """A forge event for the task: read the forge and refresh the stored projection."""
    from argus_api.tasks import delivery_process

    state = client.app.state
    state.pr_checker._cache.clear()
    assert client.portal is not None
    client.portal.call(
        delivery_process.refresh_task, state.db, state.pr_checker, task_id
    )


def run_on_app[T](client: TestClient, work: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on the loop of the app that `client` runs. Its database locks belong
    to that loop: under `asyncio.run` a call fails whenever a background loop holds one."""
    portal = client.portal
    assert portal is not None

    async def call() -> T:
        return await work

    return portal.call(call)
