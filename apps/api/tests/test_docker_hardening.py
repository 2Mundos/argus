"""Docker target container hardening and network options."""

import os
from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from argus_api.fleet.targets import RUNTIME_TMPFS, DockerTarget, Mount
from argus_api.main import app
from fastapi.testclient import TestClient

ADMIN_TOKEN = "test-admin-token-" + "h" * 32
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient]:
    monkeypatch.setenv("ARGUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ADMIN_TOKEN", ADMIN_TOKEN)
    with TestClient(app) as c:
        yield c


def test_prepare_dir_uses_host_side_on_local_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    work = tmp_path / "instances" / "i-1"
    mount = Mount(
        str(work), str(work), "rw", create_owner=f"{os.getuid()}:{os.getgid()}"
    )
    target = DockerTarget(host=None)
    client = MagicMock()
    target._prepare_dir(client, "img:1", mount)
    assert work.is_dir()
    assert client.containers.run.call_count == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_prepare_dir_falls_back_to_a_helper_when_the_host_side_is_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The launcher's API container runs as nobody on a local socket: it cannot
    # create the instance directory under the operator's instances root.
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    root = tmp_path / "i"
    root.mkdir(mode=0o555)
    work = root / "i-1"
    mount = Mount(str(work), str(work), "rw", create_owner="1000:1000")
    client = MagicMock()
    DockerTarget(host=None)._prepare_dir(client, "img:1", mount)
    entrypoints = [c.kwargs["entrypoint"] for c in client.containers.run.call_args_list]
    assert entrypoints == [
        ["/bin/mkdir", "-p", str(work)],
        ["/bin/chown", "1000:1000", str(work)],
    ]


async def test_an_os_error_in_a_start_is_a_target_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet.targets import ContainerSpec, TargetError

    def denied(_spec: ContainerSpec) -> str:
        raise PermissionError(13, "Permission denied", "/srv/nc/i/i-1")

    target = DockerTarget(host=None)
    monkeypatch.setattr(target, "_start", denied)
    with pytest.raises(TargetError, match="Permission denied"):
        await target.start(MagicMock(spec=ContainerSpec))


def test_prepare_dir_remote_avoids_shell() -> None:
    target = DockerTarget(host="tcp://remote:2375?tls=true")
    client = MagicMock()
    mount = Mount("/srv/nc-i/i-1", "/srv/nc-i/i-1", "rw", create_owner="1000:1000")
    target._prepare_dir(client, "img:1", mount)
    assert client.containers.run.call_count == 2
    for call in client.containers.run.call_args_list:
        kwargs = call.kwargs
        assert kwargs["entrypoint"][0] in ("/bin/mkdir", "/bin/chown")
        assert "sh" not in kwargs["entrypoint"]
        assert kwargs["network_mode"] == "none"
        assert kwargs["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in kwargs["security_opt"]
        assert kwargs["volumes"] == {"/srv/nc-i": {"bind": "/srv/nc-i", "mode": "rw"}}


def test_docker_start_passes_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    from argus_api.fleet.targets import ContainerSpec

    runs: list[dict] = []

    class FakeContainers:
        def get(self, name):
            from docker.errors import NotFound

            raise NotFound("missing")

        def run(self, image, **kwargs):
            runs.append({"image": image, **kwargs})
            return MagicMock()

    class FakeImages:
        def get(self, image):
            return MagicMock()

    class FakeClient:
        containers = FakeContainers()
        images = FakeImages()

    target = DockerTarget(host=None)
    monkeypatch.setattr(target, "_docker", lambda: FakeClient())
    spec = ContainerSpec(
        instance_id="11111111-2222-3333-4444-555555555555",
        image="worker:1",
        env={},
        labels={"argus.pool": "web", "argus.instance_id": "x", "argus.managed": "true"},
    )
    assert target._start(spec) == spec.name
    assert len(runs) == 1
    assert runs[0]["cap_drop"] == ["ALL"]
    assert runs[0]["security_opt"] == ["no-new-privileges:true"]
    assert runs[0]["read_only"] is True
    assert runs[0]["pids_limit"] == 2048
    assert runs[0]["tmpfs"] == RUNTIME_TMPFS


def test_mutable_tag_present_locally_is_not_pulled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet.targets import ContainerSpec

    pulls: list[str] = []

    class FakeImages:
        def get(self, image):
            return MagicMock()

        def pull(self, image):
            pulls.append(image)

    class FakeContainers:
        def get(self, name):
            from docker.errors import NotFound

            raise NotFound("missing")

        def run(self, image, **kwargs):
            return MagicMock()

    class FakeClient:
        containers = FakeContainers()
        images = FakeImages()

    target = DockerTarget(host=None)
    monkeypatch.setattr(target, "_docker", lambda: FakeClient())
    spec = ContainerSpec(
        instance_id="11111111-2222-3333-4444-555555555555",
        image="worker:latest",
        env={},
        labels={"argus.pool": "web", "argus.instance_id": "x", "argus.managed": "true"},
    )
    target._start(spec)
    assert pulls == []


def test_mutable_tag_missing_is_refused_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet.targets import ContainerSpec, TargetError

    class FakeImages:
        def get(self, image):
            from docker.errors import ImageNotFound

            raise ImageNotFound("missing")

        def pull(self, image):
            raise AssertionError("must not pull")

    class FakeContainers:
        def get(self, name):
            from docker.errors import NotFound

            raise NotFound("missing")

    class FakeClient:
        containers = FakeContainers()
        images = FakeImages()

    target = DockerTarget(host=None)
    monkeypatch.setattr(target, "_docker", lambda: FakeClient())
    spec = ContainerSpec(
        instance_id="11111111-2222-3333-4444-555555555555",
        image="worker:latest",
        env={},
        labels={"argus.pool": "web", "argus.instance_id": "x", "argus.managed": "true"},
    )
    with pytest.raises(TargetError, match=r"mutable tag"):
        target._start(spec)


def test_mutable_tag_missing_pulls_when_pool_opts_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet.targets import ContainerSpec

    pulls: list[str] = []

    class FakeImages:
        def get(self, image):
            from docker.errors import ImageNotFound

            raise ImageNotFound("missing")

        def pull(self, image):
            pulls.append(image)

    class FakeContainers:
        def get(self, name):
            from docker.errors import NotFound

            raise NotFound("missing")

        def run(self, image, **kwargs):
            return MagicMock()

    class FakeClient:
        containers = FakeContainers()
        images = FakeImages()

    target = DockerTarget(host=None)
    monkeypatch.setattr(target, "_docker", lambda: FakeClient())
    spec = ContainerSpec(
        instance_id="11111111-2222-3333-4444-555555555555",
        image="worker:latest",
        env={},
        labels={"argus.pool": "web", "argus.instance_id": "x", "argus.managed": "true"},
        allow_mutable_images=True,
    )
    target._start(spec)
    assert pulls == ["worker:latest"]


def test_docker_start_publishes_on_the_bridge_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet.targets import HOST_GATEWAY, ContainerSpec

    runs: list[dict] = []

    class FakeContainers:
        def get(self, name):
            from docker.errors import NotFound

            raise NotFound("missing")

        def run(self, image, **kwargs):
            runs.append(kwargs)
            return MagicMock()

    class FakeNetworks:
        def get(self, name):
            assert name == "bridge"
            net = MagicMock()
            net.attrs = {
                "IPAM": {
                    "Config": [{"Subnet": "172.17.0.0/16", "Gateway": "172.17.0.1"}]
                }
            }
            return net

    class FakeClient:
        containers = FakeContainers()
        images = MagicMock()
        networks = FakeNetworks()

    target = DockerTarget(host=None)
    monkeypatch.setattr(target, "_docker", lambda: FakeClient())
    spec = ContainerSpec(
        instance_id="11111111-2222-3333-4444-555555555555",
        image="worker:1",
        env={},
        labels={},
        ports={"3141/tcp": (HOST_GATEWAY, None)},
    )
    target._start(spec)
    assert runs[0]["ports"] == {"3141/tcp": ("172.17.0.1", None)}


def test_docker_start_without_ports_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet.targets import ContainerSpec

    runs: list[dict] = []

    class FakeContainers:
        def get(self, name):
            from docker.errors import NotFound

            raise NotFound("missing")

        def run(self, image, **kwargs):
            runs.append(kwargs)
            return MagicMock()

    class FakeClient:
        containers = FakeContainers()
        images = MagicMock()

    target = DockerTarget(host=None)
    monkeypatch.setattr(target, "_docker", lambda: FakeClient())
    target._start(ContainerSpec(instance_id="i-2", image="worker:1", env={}, labels={}))
    assert runs[0]["ports"] is None


def test_docker_start_refuses_to_publish_without_a_bridge_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.fleet.targets import HOST_GATEWAY, ContainerSpec, TargetError

    class FakeContainers:
        def get(self, name):
            from docker.errors import NotFound

            raise NotFound("missing")

        def run(self, image, **kwargs):  # pragma: no cover - must not be reached
            raise AssertionError("started without a reachable bridge port")

    class FakeNetworks:
        def get(self, name):
            net = MagicMock()
            net.attrs = {"IPAM": {"Config": []}}
            return net

    class FakeClient:
        containers = FakeContainers()
        images = MagicMock()
        networks = FakeNetworks()

    target = DockerTarget(host=None)
    monkeypatch.setattr(target, "_docker", lambda: FakeClient())
    spec = ContainerSpec(
        instance_id="i-3",
        image="worker:1",
        env={},
        labels={},
        ports={"3141/tcp": (HOST_GATEWAY, None)},
    )
    with pytest.raises(TargetError, match="no IPv4 gateway"):
        target._start(spec)


def test_extra_networks_round_trip_through_pool_put_and_get(client: TestClient) -> None:
    body = {
        "image": "img:1",
        "desired_replicas": 0,
        "max_replicas": 1,
        "docker": {"network": "onecli", "extra_networks": ["bridge"]},
    }
    res = client.put("/api/pools/xnet", json=body, headers=ADMIN)
    assert res.status_code == 200, res.text
    assert res.json()["docker"]["extra_networks"] == ["bridge"]
    assert client.get("/api/pools/xnet", headers=ADMIN).json()["docker"][
        "extra_networks"
    ] == ["bridge"]

    body["docker"]["extra_networks"] = ["onecli"]
    res = client.put("/api/pools/xnet", json=body, headers=ADMIN)
    assert res.status_code == 422, res.text
