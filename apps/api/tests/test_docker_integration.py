"""Real Docker: Argus scales a pool of echo workers up, they do work, it scales
them down. Opt-in (needs a Docker daemon): ARGUS_DOCKER_TESTS=1 / make test-docker.
"""

import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path

import httpx2 as httpx
import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("ARGUS_DOCKER_TESTS") != "1", reason="set ARGUS_DOCKER_TESTS=1"
)

ROOT = Path(__file__).resolve().parents[3]
IMAGE = "argus-echo-worker:test"
TOKEN = "docker-it-admin-token-" + "d" * 32
POOL = "it-echo"


def free_port() -> int:
    # The probe only discovers a free port number. uvicorn then listens on
    # 0.0.0.0 so a Docker container can reach this process through
    # host.docker.internal; the probe itself stays on loopback.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(check: Callable[[], bool], timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    # check-tests: allow poll-loop — real Docker containers expose no event to await
    while time.monotonic() < deadline:
        if check():
            return
        # check-tests: allow sleep — between checks of real Docker state
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


def docker_ps() -> list[str]:
    out = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label=argus.pool={POOL}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.split()


@pytest.fixture(scope="module")
def argus(tmp_path_factory: pytest.TempPathFactory) -> Generator[httpx.Client]:
    import uvicorn

    subprocess.run(
        ["docker", "build", "-q", "-t", IMAGE, str(ROOT / "examples/echo-worker")],
        check=True,
        capture_output=True,
    )
    port = free_port()
    os.environ |= {
        "ARGUS_DATA_DIR": str(tmp_path_factory.mktemp("argus")),
        "ARGUS_ADMIN_TOKEN": TOKEN,
        # How worker containers/pods reach this process: host.docker.internal on
        # Docker Desktop; on Linux CI, the Docker network's gateway address.
        "ARGUS_PUBLIC_URL": (
            f"http://{os.environ.get('ARGUS_IT_HOST', 'host.docker.internal')}:{port}"
        ),
        "ARGUS_RECONCILE_INTERVAL_S": "1",
    }
    from argus_api.main import app

    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    client = httpx.Client(
        base_url=f"http://127.0.0.1:{port}/api",
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=10,
    )
    wait_for(lambda: server.started, 20, "Argus to start")
    try:
        yield client
    finally:
        client.put(f"/pools/{POOL}", json=_pool(0))
        server.should_exit = True
        thread.join(timeout=30)
        if ids := docker_ps():
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True)


def _pool(desired: int) -> dict:
    return {
        "image": IMAGE,
        "desired_replicas": desired,
        "max_replicas": 3,
        "env": {"ECHO_WORK_SECONDS": "0.5"},
        "docker": {"extra_hosts": ["host.docker.internal:host-gateway"]},
    }


def test_scale_up_work_and_scale_down(argus: httpx.Client) -> None:
    assert argus.put(f"/pools/{POOL}", json=_pool(2)).status_code == 200

    def active_agents() -> list[dict]:
        return argus.get("/agents", params={"state": "active"}).json()

    wait_for(lambda: len(active_agents()) == 2, 90, "two workers to register")
    assert len(docker_ps()) == 2

    ids = [
        argus.post("/tasks", json={"project": "demo", "title": f"job {n}"}).json()["id"]
        for n in range(4)
    ]

    def all_done() -> bool:
        return all(argus.get(f"/tasks/{i}").json()["state"] == "succeeded" for i in ids)

    wait_for(all_done, 60, "tasks to complete")
    assert argus.get(f"/tasks/{ids[0]}").json()["result"]["summary"] == "echo: job 0"

    argus.post(f"/pools/{POOL}/scale", json={"desired_replicas": 0})
    wait_for(lambda: not active_agents(), 60, "workers to drain and leave")
    wait_for(lambda: not docker_ps(), 60, "containers to be removed")

    def instances_now() -> list[dict]:
        return argus.get(
            "/instances", params={"pool": POOL, "include_terminated": True}
        ).json()

    # The reconciler records the end on its next tick, after the containers go.
    wait_for(
        lambda: [i["state"] for i in instances_now()] == ["terminated"] * 2,
        30,
        "instances to be recorded as terminated",
    )
    instances = instances_now()
    # Scale-down drains the workers; the reconciler ends an idle drained instance
    # as "drained" unless the worker leaves ("all agents left") or its container
    # exits cleanly first. Any other reason (a crash, a lost agent) fails.
    assert {i["exit_reason"] for i in instances} <= {
        "drained",
        "all agents left",
        "exited (0)",
    }


K8S_CONTEXT = os.environ.get("ARGUS_K8S_CONTEXT")
K8S_NAMESPACE = os.environ.get("ARGUS_K8S_NAMESPACE", "workers")
KIND_CLUSTER = os.environ.get("ARGUS_KIND_CLUSTER")  # load the image into kind


def _k8s_diagnostics(api, argus: httpx.Client, pool: str) -> str:
    """Why pods did not register: pod phase and container state, events, instances."""
    lines = []
    for pod in api.list_namespaced_pod(K8S_NAMESPACE).items:
        statuses = (pod.status.container_statuses if pod.status else None) or []
        states = [
            cs.state.waiting or cs.state.terminated or cs.state.running
            for cs in statuses
            if cs.state
        ]
        lines.append(f"pod {pod.metadata.name}: {pod.status.phase} {states}")
    lines += [
        f"event {ev.involved_object.name}: {ev.reason}: {ev.message}"
        for ev in api.list_namespaced_event(K8S_NAMESPACE).items
    ]
    lines += [
        f"instance {i['id']}: {i['state']} {i.get('exit_reason')}"
        for i in argus.get("/instances", params={"pool": pool}).json()
    ]
    return "\n".join(lines)


@pytest.mark.skipif(
    not K8S_CONTEXT,
    reason="set ARGUS_K8S_CONTEXT (a kubeconfig context; use an isolated cluster such as kind)",
)
def test_kubernetes_target_scales_runs_work_and_cleans_up(argus: httpx.Client) -> None:
    """Pods as instances: scale up, do work, an orphan pod is removed, scale down."""
    from kubernetes import client, config

    if KIND_CLUSTER:
        subprocess.run(
            ["kind", "load", "docker-image", IMAGE, "--name", KIND_CLUSTER],
            check=True,
            capture_output=True,
        )
    api = client.CoreV1Api(config.new_client_from_config(context=K8S_CONTEXT))
    try:  # the namespace is the test's to create on a throwaway cluster
        api.create_namespace({"metadata": {"name": K8S_NAMESPACE}})
    except Exception as exc:
        if getattr(exc, "status", None) != 409:
            raise
    pool = "it-k8s"

    def pods() -> list[str]:
        found = api.list_namespaced_pod(
            K8S_NAMESPACE, label_selector=f"argus.pool={pool}"
        )
        return [p.metadata.name for p in found.items]

    body = {
        "target": "kubernetes",
        "image": IMAGE,
        "desired_replicas": 2,
        "max_replicas": 2,
        "env": {"ECHO_WORK_SECONDS": "0.5"},
        "kubernetes": {"context": K8S_CONTEXT, "namespace": K8S_NAMESPACE},
    }
    try:
        assert argus.put(f"/pools/{pool}", json=body).status_code == 200
        try:
            wait_for(
                lambda: (
                    len(argus.get("/agents", params={"state": "active"}).json()) == 2
                ),
                120,
                "two pods to register",
            )
        except AssertionError as exc:
            raise AssertionError(
                f"{exc}\n{_k8s_diagnostics(api, argus, pool)}"
            ) from exc
        assert len(pods()) == 2

        ids = [
            argus.post(
                "/tasks", json={"project": "demo", "title": f"k8s job {n}"}
            ).json()["id"]
            for n in range(3)
        ]
        wait_for(
            lambda: all(
                argus.get(f"/tasks/{i}").json()["state"] == "succeeded" for i in ids
            ),
            60,
            "tasks to complete on the pods",
        )

        # The logs endpoint returns decoded text from the pod.
        [first, *_] = argus.get("/instances", params={"pool": pool}).json()
        text = argus.get(f"/instances/{first['id']}/logs").text
        assert "registered as" in text
        assert not text.startswith("b'")

        # An orphan (our labels, no instance row) is stopped by the reconciler.
        api.create_namespaced_pod(
            K8S_NAMESPACE,
            {
                "metadata": {
                    "name": "argus-orphan-test",
                    "labels": {
                        "argus.managed": "true",
                        "argus.pool": pool,
                        "argus.instance_id": "00000000-0000-0000-0000-000000000000",
                    },
                },
                "spec": {
                    "restartPolicy": "Never",
                    "containers": [
                        {"name": "c", "image": IMAGE, "command": ["sleep", "300"]}
                    ],
                },
            },
        )
        wait_for(
            lambda: "argus-orphan-test" not in pods(),
            60,
            "the orphan pod to be removed",
        )

        argus.post(f"/pools/{pool}/scale", json={"desired_replicas": 0})
        wait_for(lambda: not pods(), 90, "pods to be removed")
        wait_for(
            lambda: all(
                i["state"] == "terminated"
                for i in argus.get(
                    "/instances", params={"pool": pool, "include_terminated": True}
                ).json()
            ),
            60,
            "instances to be confirmed terminated",
        )
    finally:
        argus.put(f"/pools/{pool}", json={**body, "desired_replicas": 0})
        for name in pods():
            api.delete_namespaced_pod(name, K8S_NAMESPACE, grace_period_seconds=0)
