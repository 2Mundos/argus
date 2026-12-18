"""Shared fixtures for the worker tests."""

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from argus_api.main import app


def register_owned_dep_cache_store(request: pytest.FixtureRequest, root: Path) -> None:
    stores: list[Path] = request.node._owned_dep_cache_stores  # type: ignore[attr-defined]
    stores.append(root.resolve())


@pytest.fixture(autouse=True)
def _discard_owned_dep_cache_scratch(request: pytest.FixtureRequest) -> Iterator[None]:
    """Remove scratch only under dep-cache stores this test registered (under tmp_path)."""
    owned: list[Path] = []
    request.node._owned_dep_cache_stores = owned  # type: ignore[attr-defined]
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
