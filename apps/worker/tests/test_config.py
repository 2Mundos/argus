"""Tests for worker resource settings validation."""

import pytest
from argus_worker.config import ConfigError, WorkerSettings


def _base_env() -> dict[str, str]:
    return {
        "ARGUS_URL": "http://argus.test",
        "ARGUS_BOOTSTRAP_TOKEN": "boot_secret_token_123456",
        "ARGUS_WORKSPACES_ROOT": "/srv/workspaces",
        "ARGUS_AGENT_IMAGE": "argus-worker-agent:dev",
    }


def test_worker_settings_accepts_valid_resource_limits() -> None:
    s = WorkerSettings.from_env(
        {
            **_base_env(),
            "ARGUS_WORKER_CPUS": "1.5",
            "ARGUS_WORKER_MEMORY": "2g",
            "ARGUS_WORKER_PIDS": "256",
        }
    )
    assert s.cpus == "1.5"
    assert s.memory == "2g"
    assert s.pids_limit == 256


@pytest.mark.parametrize("blank", [None, "", "  "])
def test_worker_settings_uses_resource_defaults(blank: str | None) -> None:
    keys = ("ARGUS_WORKER_CPUS", "ARGUS_WORKER_MEMORY", "ARGUS_WORKER_PIDS")
    env = {} if blank is None else dict.fromkeys(keys, blank)
    s = WorkerSettings.from_env({**_base_env(), **env})
    assert s.cpus == "2"
    assert s.memory == "4g"
    assert s.pids_limit == 512


@pytest.mark.parametrize("cpus", ["0", "-1", "nan", "inf", "two"])
def test_worker_settings_rejects_bad_cpus(cpus: str) -> None:
    with pytest.raises(ConfigError, match="ARGUS_WORKER_CPUS"):
        WorkerSettings.from_env({**_base_env(), "ARGUS_WORKER_CPUS": cpus})


@pytest.mark.parametrize("memory", ["1.5g", "4gb", "4GiB", "512M", "4294967296"])
def test_worker_settings_keeps_docker_memory_spellings(memory: str) -> None:
    s = WorkerSettings.from_env({**_base_env(), "ARGUS_WORKER_MEMORY": memory})
    assert s.memory == memory


@pytest.mark.parametrize("memory", ["0g", "two", "4", "-1g", "5m", "4x", "g"])
def test_worker_settings_rejects_bad_memory(memory: str) -> None:
    with pytest.raises(ConfigError, match="ARGUS_WORKER_MEMORY"):
        WorkerSettings.from_env({**_base_env(), "ARGUS_WORKER_MEMORY": memory})


@pytest.mark.parametrize("pids", ["0", "-1", "many", "1.5"])
def test_worker_settings_rejects_bad_pids(pids: str) -> None:
    with pytest.raises(ConfigError, match="ARGUS_WORKER_PIDS"):
        WorkerSettings.from_env({**_base_env(), "ARGUS_WORKER_PIDS": pids})
