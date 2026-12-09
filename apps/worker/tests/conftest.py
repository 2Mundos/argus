"""Shared fixtures for the worker tests."""

from collections.abc import Iterator

import pytest
from argus_api.main import app


@pytest.fixture(autouse=True)
def _reset_shared_app_state() -> Iterator[None]:
    """Tests that run the API lifespan leave `app.state` populated; API tests assert it is empty."""
    yield
    for name in ("credential_proxy", "secrets", "secrets_ok"):
        vars(app.state).get("_state", {}).pop(name, None)
