"""Shared fixtures for the worker tests."""

import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from argus_api.main import app
from argus_worker.workspace import depcache

_owned_dep_cache_stores = pytest.StashKey[list[Path]]()


@pytest.fixture(autouse=True)
def _trust_host_temp_root(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The dependency cache refuses a store below a directory others can write, and the
    host's temp root usually is one (`/tmp`, 1777). Accept the directories above pytest's
    base only: everything a test creates is still checked."""
    above = {
        (st.st_dev, st.st_ino)
        for st in map(os.stat, tmp_path_factory.getbasetemp().parents)
    }
    real = depcache._ancestor_ok
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            depcache,
            "_ancestor_ok",
            lambda st: (st.st_dev, st.st_ino) in above or real(st),
        )
        yield


@pytest.fixture
def owned_dep_cache_stores(request: pytest.FixtureRequest) -> list[Path]:
    """Tmp-path dep-cache roots whose scratch trees this test may register for teardown."""
    stores: list[Path] = request.node.stash[_owned_dep_cache_stores]
    return stores


@pytest.fixture(autouse=True)
def _discard_owned_dep_cache_scratch(request: pytest.FixtureRequest) -> Iterator[None]:
    """Remove scratch only under dep-cache stores this test registered (under tmp_path)."""
    owned: list[Path] = []
    request.node.stash[_owned_dep_cache_stores] = owned
    yield
    for root in owned:
        scratch = root / "scratch"
        if not scratch.is_dir():
            continue
        try:
            if not scratch.resolve().is_relative_to(root):
                continue
        except (OSError, ValueError):
            continue
        shutil.rmtree(scratch, ignore_errors=True)


@pytest.fixture(autouse=True)
def _reset_shared_app_state() -> Iterator[None]:
    """Tests that run the API lifespan leave `app.state` populated; API tests assert it is empty."""
    yield
    for name in ("credential_proxy", "secrets", "secrets_ok"):
        vars(app.state).get("_state", {}).pop(name, None)
