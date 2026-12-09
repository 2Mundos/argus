"""Error decoding and the claim-lost rule, shared with the NanoClaw channel."""

import httpx2 as httpx
import pytest
from argus_worker.api_client import ArgusClient, ArgusError, describe_error
from worker_support import FakeArgus, err


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"detail": {"code": "stale_attempt", "message": "m"}}, ("stale_attempt", "m")),
        (
            {"detail": [{"loc": ["body", "x"], "msg": "bad"}]},
            ("validation_failed", "x: bad"),
        ),
        ({"detail": "plain"}, ("error", "plain")),
        (None, ("error", "Bad Gateway")),
    ],
)
def test_describe_error_handles_every_server_shape(data, expected) -> None:
    code, message, _ = describe_error(data, "Bad Gateway")
    assert (code, message) == expected


@pytest.mark.parametrize(
    ("status", "code", "claim_lost", "permanent"),
    [
        (409, "stale_attempt", True, False),
        (409, "not_assignee", True, False),
        (409, "not_claimed", True, False),
        (409, "already_paused", False, False),
        (400, "bad", False, True),
        (422, "validation_failed", False, True),
        (401, "x", False, False),
        (429, "x", False, False),
        (503, "x", False, False),
    ],
)
def test_error_classification(status, code, claim_lost, permanent) -> None:
    e = ArgusError(status, code, "m")
    assert (e.claim_lost, e.permanent) == (claim_lost, permanent)


async def test_claim_204_is_none_and_errors_carry_the_code() -> None:
    fake = FakeArgus()
    client = ArgusClient("http://argus.test", "tok", transport=fake.transport())
    assert await client.claim(["x"], ["anthropic"], 0) is None
    fake.on("POST /accounts/lease", err(409, "credential_proxy_disabled"))
    with pytest.raises(ArgusError) as info:
        await client.lease(["anthropic"], task_id="t1", attempt=1)
    assert info.value.code == "credential_proxy_disabled"
    await client.aclose()


async def test_requests_carry_the_bearer_token_only_after_registration() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        if request.url.path.endswith("/register"):
            return httpx.Response(
                201, json={"agent": {}, "token": "t-1", "heartbeat_interval_s": 30}
            )
        return httpx.Response(204)

    client = ArgusClient("http://x", transport=httpx.MockTransport(handler))
    await client.register("boot", "w", [])
    await client.leave()
    assert seen == [None, "Bearer t-1"]
