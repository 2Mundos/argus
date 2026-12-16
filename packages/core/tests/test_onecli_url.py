"""onecli_url_ok allowlist (removed with OneCLI cleanup in Phase 6 3/4)."""

import pytest
from argus_core.fleet import onecli_url_ok


@pytest.mark.parametrize(
    "url",
    [
        "http://host.docker.internal:10254",
        "http://127.0.0.1:10254",
        "http://localhost:10254",
        "http://onecli:10254",
        "http://onecli:10254/",
        "https://onecli.example.com",
        "https://onecli.example.com:8443/path",
    ],
)
def test_onecli_url_accepted(url: str) -> None:
    assert onecli_url_ok(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://evil.example/x",
        "http://onecli.evil:10254",
        "http://evilonecli:10254",
        "http://onecli:10255",
        "http://onecli:abc",
        "http://onecli:10254/extra",
        "http://onecli:10254?x=1",
        "http://onecli:10254#frag",
        "https://user:pass@onecli.example.com",
        "http://user@127.0.0.1:10254",
        "http://user@onecli:10254",
        "ftp://host.docker.internal:10254",
    ],
)
def test_onecli_url_rejected(url: str) -> None:
    assert not onecli_url_ok(url)
