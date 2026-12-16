# ruff: noqa: F811  (fixtures imported from test_launch are redefined as arguments)
"""Guided worker templates (docs/specs/worker-launch.spec.md)."""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest
from api_support import FakeTarget
from argus_api.fleet.names import WORDS, suggest
from argus_core.fleet import POOL_NAME_PATTERN
from fastapi.testclient import TestClient
from httpx2 import Response
from test_launch import (  # noqa: F401  (fixtures)
    ADMIN,
    agent_token,
    bearer,
    client,
    passes,
    public_url,
    rpc,
    target,
    tool,
)

ECHO = {"argus.worker": "plain", "argus.worker.capabilities": "python,git"}


def templates(client: TestClient, headers: dict = ADMIN) -> dict:
    res = client.get("/api/fleet/templates", headers=headers)
    assert res.status_code == 200, res.text
    return {t["id"]: t for t in res.json()["templates"]} | {"_": res.json()}


def create(client: TestClient, headers: dict = ADMIN, **body):
    return client.post("/api/fleet/workers", json=body, headers=headers)


def pools(client: TestClient) -> list[dict]:
    return client.get("/api/pools", headers=ADMIN).json()


@pytest.fixture
def extra_env(request: pytest.FixtureRequest) -> dict[str, str]:
    """Per test: extra environment variables (indirect param)."""
    return dict(getattr(request, "param", {}))


# -- fresh install and discovery ------------------------------------------------------


def test_fresh_install_lists_templates_with_explicit_missing_prerequisites(
    client: TestClient, target: FakeTarget
) -> None:
    cat = templates(client)
    assert cat["_"]["pools"] == 0 and cat["_"]["default_node"] == "local"
    assert [n["id"] for n in cat["_"]["nodes"]] == ["local"]
    for t in ("argus-worker", "native-worker"):
        assert cat[t]["ready"] is False
    for gone in (
        "nanoclaw",
        "nanoclaw-socket",
        "nanoclaw-sandbox",
        "nanoclaw-orchestrator",
    ):
        assert gone not in cat
    [w] = cat["argus-worker"]["readiness"]
    assert any("argus.worker=plain" in m for m in w["missing"]) and w["images"] == []
    [nw] = cat["native-worker"]["readiness"]
    assert any("argus worker" in m for m in nw["missing"])
    # Templates share one suggested constellation name.
    suggested = {cat[t]["defaults"]["name"] for t in ("argus-worker", "native-worker")}
    assert len(suggested) == 1 and suggested <= set(WORDS)
    assert cat["native-worker"]["setup"] and cat["argus-worker"]["setup"]
    # Looking creates nothing and starts nothing.
    assert pools(client) == [] and target.started == []


@pytest.mark.parametrize("public_url", [None])
@pytest.mark.parametrize("extra_env", [{"ARGUS_LAUNCHER": "1"}], indirect=True)
def test_a_launcher_install_names_the_command_that_sets_workers_up(
    client: TestClient, target: FakeTarget
) -> None:
    cat = templates(client)
    assert cat["_"]["launcher"] is True and cat["_"]["public_url_configured"] is False
    for t in ("argus-worker", "native-worker"):
        [r] = cat[t]["readiness"]
        assert "argus worker setup" in r["missing"][0], t
    caps = client.get("/api/fleet/capabilities", headers=ADMIN).json()
    assert caps["launcher"] is True


def test_no_reachable_node_makes_everything_unavailable(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    target.reachable = False
    cat = templates(client)
    assert not cat["_"]["nodes"][0]["available"]
    for t in ("argus-worker", "native-worker"):
        assert cat[t]["ready"] is False
        assert any("Docker daemon" in m for m in cat[t]["readiness"][0]["missing"])
    res = create(client, template="argus-worker", name="w", image="echo:1")
    assert (
        res.status_code == 409 and res.json()["detail"]["code"] == "template_not_ready"
    )
    assert pools(client) == []


def test_only_labelled_images_are_offered(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {
        "echo:1": ECHO,
        "random:1": {"maintainer": "x"},
        "other:1": {"argus.worker": "something-else"},
    }
    [w] = templates(client)["argus-worker"]["readiness"]
    assert w["ready"] and w["images"] == [
        {"image": "echo:1", "capabilities": ["python", "git"], "source": "label"}
    ]


@pytest.mark.parametrize(
    "extra_env", [{"ARGUS_WORKER_IMAGES": "trusted:1,absent:1"}], indirect=True
)
def test_configured_images_must_be_present_on_the_node(
    client: TestClient, target: FakeTarget, extra_env: dict
) -> None:
    target.images = {"trusted:1"}
    [w] = templates(client)["argus-worker"]["readiness"]
    assert [i["image"] for i in w["images"]] == ["trusted:1"]
    assert w["images"][0]["source"] == "config"


# -- creating -------------------------------------------------------------------------


def test_create_from_scratch_starts_a_real_launch(
    client: TestClient, target: FakeTarget, passes: Callable[[int], None]
) -> None:
    target.labeled = {"echo:1": ECHO}
    res = create(
        client, template="argus-worker", name="worker"
    )  # one image: chosen for the user
    assert res.status_code == 201, res.text
    body = res.json()
    assert (body["requested"], body["desired_replicas"]) == (1, 1)
    pool = body["pool"]
    assert (pool["name"], pool["template"], pool["runtime"]) == (
        "worker",
        "argus-worker",
        "plain",
    )
    assert (pool["image"], pool["capabilities"], pool["max_replicas"]) == (
        "echo:1",
        ["git", "python"],  # stored sorted
        3,
    )
    assert pool["docker"]["extra_hosts"] == ["host.docker.internal:host-gateway"]
    passes(3)  # one pass starts the worker, the next confirms it from the listing
    assert any(
        i["state"] == "running"
        for i in client.get("/api/instances", headers=ADMIN).json()
    )
    assert len(target.started) == 1
    # The suggested name moves on once taken.
    again = templates(client)["argus-worker"]["defaults"]["name"]
    assert again in WORDS and again != "worker"


def test_quantity_and_name_are_honoured(client: TestClient, target: FakeTarget) -> None:
    target.labeled = {"echo:1": ECHO}
    res = create(client, template="argus-worker", name="crew", quantity=2)
    pool = res.json()["pool"]
    assert (pool["name"], pool["desired_replicas"], pool["max_replicas"]) == (
        "crew",
        2,
        3,
    )
    assert create(client, template="argus-worker", name="Bad Name").status_code == 422
    assert (
        create(client, template="argus-worker", name="x", quantity=0).status_code == 422
    )


def test_server_rejects_forged_requests(client: TestClient, target: FakeTarget) -> None:
    target.labeled = {"echo:1": ECHO}
    bad = [
        ({"template": "ghost", "name": "w"}, "unknown_template"),
        ({"template": "argus-worker", "name": "w", "image": "evil:1"}, "unknown_image"),
        (
            {"template": "argus-worker", "name": "w", "node": "ssh://attacker"},
            "unknown_node",
        ),
        (
            {"template": "nanoclaw-socket", "name": "w", "image": "evil:1"},
            "unknown_template",
        ),
        ({"template": "nanoclaw", "name": "w"}, "unknown_template"),
    ]
    for body, code in bad:
        res = create(client, **body)
        assert res.status_code in (409, 422), (body, res.text)
        assert res.json()["detail"]["code"] in (code, "template_not_ready"), body
    # Fields the client must not control are ignored, not honoured.
    res = create(
        client,
        template="argus-worker",
        name="w",
        runtime="worker",
        target="kubernetes",
        worker={"workspaces_root": "/etc", "agent_image": "evil:1"},
        max_replicas=1000,
    )
    pool = res.json()["pool"]
    assert (
        pool["runtime"],
        pool["target"],
        pool["worker"],
        pool["max_replicas"],
    ) == (
        "plain",
        "docker",
        None,
        3,
    )


def test_image_choice_is_required_when_ambiguous(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"a:1": ECHO, "b:1": ECHO}
    res = create(client, template="argus-worker", name="w")
    assert res.json()["detail"]["code"] == "image_required" and pools(client) == []
    assert (
        create(client, template="argus-worker", name="w", image="b:1").status_code
        == 201
    )


def test_advanced_options_for_admin_only_and_validated(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    orch = bearer(agent_token(client, "orchestrator"))
    adv = {
        "capabilities": ["gpu"],
        "env": {"MODE": "x"},
        "extra_hosts": ["db:10.0.0.2"],
    }
    denied = create(client, orch, template="argus-worker", name="w", advanced=adv)
    assert denied.status_code == 403 and pools(client) == []
    assert (
        create(
            client, template="argus-worker", advanced={"env": {"1 bad": "x"}}
        ).status_code
        == 422
    )
    ok = create(client, template="argus-worker", name="w", advanced=adv).json()["pool"]
    assert (ok["capabilities"], ok["env"], ok["docker"]["extra_hosts"]) == (
        ["gpu"],
        {"MODE": "***"},  # values are write-only on every response
        ["db:10.0.0.2"],
    )
    for topology in (
        "ARGUS_INTEGRATION_ROUTE_BIND",
        "ARGUS_INTEGRATION_ROUTE_PORT",
        "ARGUS_INTEGRATION_MCP_PORT",
    ):
        asked = create(
            client,
            template="argus-worker",
            name="asks",
            advanced={"env": {topology: "10.9.9.9"}},
        )
        assert asked.status_code == 422 and topology in asked.text, asked.text


# -- scopes ---------------------------------------------------------------------------


def test_workers_cannot_see_or_provision(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    worker = bearer(agent_token(client, "worker"))
    assert client.get("/api/fleet/templates", headers=worker).status_code == 403
    assert create(client, worker, template="argus-worker", name="w").status_code == 403
    assert (
        client.post(
            "/api/fleet/workers", json={"template": "argus-worker", "name": "w"}
        ).status_code
        == 401
    )
    assert pools(client) == []


def test_orchestrator_creates_from_templates_within_bounds(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    orch = bearer(agent_token(client, "orchestrator"))
    assert templates(client, orch)["argus-worker"]["ready"]
    assert (
        create(client, orch, template="argus-worker", name="w", quantity=4).status_code
        == 403
    )
    assert (
        create(client, orch, template="argus-worker", name="w", quantity=2).status_code
        == 201
    )


# -- no double launches ---------------------------------------------------------------


def test_retry_creates_neither_a_second_pool_nor_a_second_worker(
    client: TestClient, target: FakeTarget, passes: Callable[[int], None]
) -> None:
    target.labeled = {"echo:1": ECHO}
    assert create(client, template="argus-worker", name="crew").status_code == 201
    again = create(client, template="argus-worker", name="crew")
    assert again.status_code == 409 and again.json()["detail"]["code"] == "pool_exists"
    [pool] = pools(client)
    assert pool["desired_replicas"] == 1
    passes(2)  # one whole pass after the create
    assert len(target.started) == 1


def test_concurrent_submissions_create_exactly_one(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    with ThreadPoolExecutor(6) as ex:
        results = list(
            ex.map(
                lambda _: create(client, template="argus-worker", name="crew"), range(6)
            )
        )
    codes = sorted(r.status_code for r in results)
    assert codes == [201] + [409] * 5
    assert len(pools(client)) == 1 and pools(client)[0]["desired_replicas"] == 1


def test_failed_write_leaves_no_pool_or_desired_state(
    client: TestClient, target: FakeTarget, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus_api.fleet import service

    target.labeled = {"echo:1": ECHO}
    real = service.record

    async def boom(tx, actor, subject_type, subject_id, kind, data=None):
        if kind == "pool.created":
            raise RuntimeError("disk full")
        return await real(tx, actor, subject_type, subject_id, kind, data)

    monkeypatch.setattr(service, "record", boom)
    with pytest.raises(RuntimeError):
        create(client, template="argus-worker", name="crew")
    monkeypatch.setattr(service, "record", real)
    assert pools(client) == [] and target.started == []
    assert create(client, template="argus-worker", name="crew").status_code == 201


# -- MCP parity -----------------------------------------------------------------------


def test_mcp_catalog_and_create_match_rest(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    orch = agent_token(client, "orchestrator")
    worker = agent_token(client, "worker")
    via_mcp = tool(client, orch, "list_worker_templates")
    via_rest = client.get("/api/fleet/templates", headers=ADMIN).json()
    assert via_mcp == via_rest
    assert tool(client, worker, "list_worker_templates")["error"].startswith(
        "403 forbidden"
    )
    assert tool(client, worker, "create_worker", template="argus-worker", name="w")[
        "error"
    ].startswith("403 forbidden")
    ghost = tool(client, orch, "create_worker", template="ghost", name="w")
    assert ghost["error"].startswith("422 unknown_template")
    adv = tool(
        client,
        orch,
        "create_worker",
        template="argus-worker",
        name="w",
        advanced={"env": {"A": "b"}},
    )
    assert adv["error"].startswith("403 forbidden")
    made = tool(client, orch, "create_worker", template="argus-worker", name="mcp-crew")
    assert made["requested"] == 1 and made["pool"]["template"] == "argus-worker"
    dup = tool(client, orch, "create_worker", template="argus-worker", name="mcp-crew")
    assert dup["error"].startswith("409 pool_exists")
    assert [p["name"] for p in pools(client)] == ["mcp-crew"]


# -- retries, names, caps ---------------------------------------------------------------


def test_omitted_name_is_rejected_so_a_retry_cannot_silently_duplicate(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    suggested = templates(client)["argus-worker"]["defaults"]["name"]
    first = create(client, template="argus-worker", name=suggested)
    assert first.status_code == 201
    for _ in range(2):  # the same public call, retried, with and without the name
        assert create(client, template="argus-worker").status_code == 422
        assert (
            create(client, template="argus-worker", name=suggested).status_code == 409
        )
    assert [p["name"] for p in pools(client)] == [suggested]
    assert pools(client)[0]["desired_replicas"] == 1
    # The catalog moves on to a new suggestion; using it is a new, explicit choice.
    moved = templates(client)["argus-worker"]["defaults"]["name"]
    assert moved in WORDS and moved != suggested


def test_mcp_create_worker_requires_a_name(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    orch = agent_token(client, "orchestrator")
    schema = next(
        t
        for t in rpc(client, orch, "tools/list")["tools"]
        if t["name"] == "create_worker"
    )["inputSchema"]
    assert "name" in schema["required"]
    missing = tool(client, orch, "create_worker", template="argus-worker")
    assert "name" in missing["error"] and pools(client) == []


def test_cap_defaults_and_explicit_cap(client: TestClient, target: FakeTarget) -> None:
    target.labeled = {"echo:1": ECHO}
    by_default = create(client, template="argus-worker", name="a", quantity=5).json()
    assert by_default["pool"]["max_replicas"] == 5  # max(quantity, 3)
    plain = create(client, template="argus-worker", name="b").json()
    assert plain["pool"]["max_replicas"] == 3
    explicit = create(
        client,
        template="argus-worker",
        name="c",
        quantity=2,
        advanced={"max_replicas": 8},
    ).json()
    assert (explicit["pool"]["max_replicas"], explicit["desired_replicas"]) == (8, 2)
    # An advanced block that leaves the cap alone does not change the default.
    kept = create(
        client, template="argus-worker", name="d", advanced={"capabilities": ["x"]}
    ).json()
    assert kept["pool"]["max_replicas"] == 3


def test_invalid_cap_is_rejected_before_anything_is_written(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    low = create(
        client,
        template="argus-worker",
        name="a",
        quantity=3,
        advanced={"max_replicas": 2},
    )
    assert low.status_code == 422 and low.json()["detail"]["code"] == "invalid_cap"
    for bad in (0, -1, 1001):
        res = create(
            client, template="argus-worker", name="a", advanced={"max_replicas": bad}
        )
        assert res.status_code == 422
    assert pools(client) == []


def test_only_admin_can_set_the_cap(client: TestClient, target: FakeTarget) -> None:
    target.labeled = {"echo:1": ECHO}
    orch = bearer(agent_token(client, "orchestrator"))
    res = create(
        client, orch, template="argus-worker", name="a", advanced={"max_replicas": 9}
    )
    assert res.status_code == 403 and pools(client) == []
    orch_token = agent_token(client, "orchestrator")
    via_mcp = tool(
        client,
        orch_token,
        "create_worker",
        template="argus-worker",
        name="a",
        advanced={"max_replicas": 9},
    )
    assert via_mcp["error"].startswith("403 forbidden") and pools(client) == []


def test_suggested_names_are_valid_unique_and_stable() -> None:
    assert len(set(WORDS)) == len(WORDS) >= 150
    assert all(re.fullmatch(POOL_NAME_PATTERN, w) for w in WORDS)
    taken = {"atlas", "nyx"}
    assert suggest(taken) == suggest(set(taken))  # same set, same pick
    assert suggest(taken) not in taken


def test_suggestion_skips_taken_names_and_falls_back_to_a_suffix() -> None:
    first = suggest(set())
    assert suggest({first}) != first
    everything = set(WORDS)
    pick = suggest(everything)
    assert pick.rsplit("-", 1)[1] == "2" and pick.rsplit("-", 1)[0] in WORDS
    assert suggest(everything | {pick}).endswith("-3")


# -- default capabilities and repository resolution (worker launch spec) ---------------


def worker_claiming(client: TestClient, pool: dict) -> Callable[[], Response]:
    """A worker as the container runs it: it registers and claims with the pool's
    ARGUS_CAPABILITIES (the claim body carries them)."""
    boot = client.post(
        "/api/agents/bootstrap-tokens", json={"role": "worker"}, headers=ADMIN
    ).json()["token"]
    token = client.post(
        "/api/agents/register",
        json={"bootstrap_token": boot, "capabilities": pool["capabilities"]},
    ).json()["token"]
    return lambda: client.post(
        "/api/tasks/claim",
        json={"wait_s": 0, "capabilities": pool["capabilities"]},
        headers=bearer(token),
    )


def _worker_pool(
    client: TestClient,
    name: str,
    *,
    capabilities: list[str] | None = None,
    repositories: dict[str, str] | None = None,
) -> dict:
    body = {
        "runtime": "worker",
        "image": "argus-worker:dev",
        "max_replicas": 1,
        "capabilities": (
            ["repository:write", "task-inputs"]
            if capabilities is None
            else capabilities
        ),
        "worker": {
            "workspaces_root": "/srv/i",
            "agent_image": "a:1",
            "repositories": repositories or {},
        },
    }
    res = client.put(f"/api/pools/{name}", json=body, headers=ADMIN)
    assert res.status_code in (200, 201), res.text
    return res.json()


def test_new_worker_claims_a_repository_task_and_resolves_its_project_repo(
    client: TestClient, target: FakeTarget
) -> None:
    cat = templates(client)
    assert cat["native-worker"]["defaults"]["capabilities"] == [
        "repository:write",
        "task-inputs",
    ]
    # Only native workers default to repository/input capabilities; plain images do not.
    assert cat["argus-worker"]["defaults"]["capabilities"] == []

    pool = _worker_pool(client, "fresh")
    assert pool["capabilities"] == ["repository:write", "task-inputs"]
    assert pool["worker"]["repositories"] == {}  # nothing hand-configured
    worker = worker_claiming(client, pool)

    repo = "https://git.example/acme/api"
    task = {
        "project": "acme",
        "title": "ship it",
        "deliverable": "branch",
        "required_capabilities": ["repository:write"],
    }
    # Unknown repository: refused up front, never invented.
    client.put("/api/projects/acme", json={"name": "Acme"}, headers=ADMIN)
    refused = client.post("/api/tasks", json=task, headers=ADMIN)
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "deliverable_repository"

    put = client.put(
        "/api/projects/acme",
        json={"name": "Acme", "repository_url": repo},
        headers=ADMIN,
    )
    assert put.status_code == 200, put.text
    other = client.put("/api/projects/other", json={"name": "Other"}, headers=ADMIN)
    assert other.json()["repository_url"] is None
    created = client.post("/api/tasks", json=task, headers=ADMIN)
    assert created.status_code == 201, created.text
    read_only = client.post(
        "/api/tasks", json={"project": "other", "title": "look"}, headers=ADMIN
    ).json()

    # Claim order between equal tasks is not the point; each carries its own answer.
    raw = [w() for w in (worker, worker_claiming(client, pool))]  # one task each
    claims = {c["id"]: c for c in (r.json() for r in raw)}
    assert claims[created.json()["id"]]["project_repository"] == repo
    # The pool map was never edited: the project record is the source.
    assert (
        client.get("/api/pools/fresh", headers=ADMIN).json()["worker"]["repositories"]
        == {}
    )
    # An unrelated project gets no repository (and so no lease or workspace).
    assert claims[read_only["id"]]["project_repository"] is None

    # A later project edit applies to the next claim without touching the worker.
    client.put(
        "/api/projects/other",
        json={"name": "Other", "repository_url": "https://git.example/acme/other"},
        headers=ADMIN,
    )
    client.post(
        "/api/tasks", json={"project": "other", "title": "again"}, headers=ADMIN
    )
    again = worker_claiming(client, pool)().json()
    assert again["project_repository"] == "https://git.example/acme/other"


def test_explicit_capabilities_and_existing_pools_are_not_widened(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    narrow = create(
        client,
        template="argus-worker",
        name="narrow",
        advanced={"capabilities": []},
    ).json()["pool"]
    assert narrow["capabilities"] == []
    client.put("/api/projects/acme", json={"name": "Acme"}, headers=ADMIN)
    client.put(
        "/api/projects/acme",
        json={"name": "Acme", "repository_url": "https://git.example/acme/api"},
        headers=ADMIN,
    )
    # A pool without the capability still cannot take a repository:write task.
    t = client.post(
        "/api/tasks",
        json={
            "project": "acme",
            "title": "w",
            "deliverable": "branch",
            "required_capabilities": ["repository:write"],
        },
        headers=ADMIN,
    )
    assert t.status_code == 201
    assert worker_claiming(client, narrow)().status_code == 204


def orchestrator(client: TestClient) -> dict:
    return bearer(agent_token(client, "orchestrator"))


def test_only_an_admin_decides_where_a_repository_credential_goes(
    client: TestClient, target: FakeTarget
) -> None:
    """The project URL picks the host a repository token is sent to: an orchestrator
    may manage projects but not point one at another host."""
    orch = orchestrator(client)
    evil = {"name": "Acme", "repository_url": "https://evil.example/acme/api"}
    assert client.put("/api/projects/acme", json=evil, headers=orch).status_code == 403
    assert (
        client.put(
            "/api/projects/acme", json={"name": "Acme"}, headers=orch
        ).status_code
        == 200
    )
    # Everything an orchestrator may do leaves the repository alone.
    admin_set = {"name": "Acme", "repository_url": "https://git.example/acme/api"}
    assert (
        client.put("/api/projects/acme", json=admin_set, headers=ADMIN).status_code
        == 200
    )
    renamed = client.put("/api/projects/acme", json={"name": "Acme 2"}, headers=orch)
    assert renamed.json()["repository_url"] == "https://git.example/acme/api"
    assert client.put("/api/projects/acme", json=evil, headers=orch).status_code == 403
    clear = client.put(
        "/api/projects/acme",
        json={"name": "Acme", "repository_url": None},
        headers=orch,
    )
    assert clear.status_code == 403
    # Credentials in the URL are refused outright, even for an admin.
    bad = {"name": "Acme", "repository_url": "https://u:tok@git.example/acme/api"}
    assert client.put("/api/projects/acme", json=bad, headers=ADMIN).status_code == 422
    # A worker token is not a manager at all.
    worker = bearer(agent_token(client, "worker"))
    assert (
        client.put("/api/projects/acme", json=admin_set, headers=worker).status_code
        == 403
    )


def test_orchestrator_create_bootstraps_repository_from_agreed_pool_map(
    client: TestClient, target: FakeTarget
) -> None:
    repo = "https://git.example/acme/api"
    _worker_pool(client, "map", repositories={"acme": repo})
    orch = orchestrator(client)
    created = client.put(
        "/api/projects/acme",
        json={"name": "Acme", "repository_url": None},
        headers=orch,
    )
    assert created.status_code == 200, created.text
    assert created.json()["repository_url"] == repo


def test_orchestrator_json_null_on_update_is_noop_when_repository_still_null(
    client: TestClient, target: FakeTarget
) -> None:
    orch = orchestrator(client)
    assert (
        client.put(
            "/api/projects/docs", json={"name": "Docs"}, headers=orch
        ).status_code
        == 200
    )
    renamed = client.put(
        "/api/projects/docs",
        json={"name": "Docs 2", "repository_url": None},
        headers=orch,
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["repository_url"] is None


def test_orchestrator_json_null_cannot_clear_a_stored_repository(
    client: TestClient, target: FakeTarget
) -> None:
    url = "https://git.example/acme/api"
    assert (
        client.put(
            "/api/projects/acme",
            json={"name": "Acme", "repository_url": url},
            headers=ADMIN,
        ).status_code
        == 200
    )
    orch = orchestrator(client)
    assert (
        client.put(
            "/api/projects/acme",
            json={"name": "Acme", "repository_url": None},
            headers=orch,
        ).status_code
        == 403
    )


def test_claim_resolves_project_repository_in_the_claim_write_transaction(
    client: TestClient,
    target: FakeTarget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argus_api.tasks import delivery as delivery_mod

    repo = "https://git.example/acme/api"
    client.put(
        "/api/projects/acme",
        json={"name": "Acme", "repository_url": repo},
        headers=ADMIN,
    )
    task = {
        "project": "acme",
        "title": "t",
        "deliverable": "branch",
        "required_capabilities": ["repository:write"],
    }
    assert client.post("/api/tasks", json=task, headers=ADMIN).status_code == 201
    pool = _worker_pool(client, "claim-tx")
    in_tx: list[bool | None] = []
    real = delivery_mod.project_repository_url

    async def tracked(conn, project: str):
        in_tx.append(getattr(conn, "in_transaction", None))
        return await real(conn, project)

    monkeypatch.setattr(delivery_mod, "project_repository_url", tracked)
    claim = worker_claiming(client, pool)()
    assert claim.status_code == 200, claim.text
    assert claim.json()["project_repository"] == repo
    assert in_tx == [True]


def test_mcp_set_project_repository_end_to_end(
    client: TestClient, target: FakeTarget
) -> None:
    client.put("/api/projects/acme", json={"name": "Acme"}, headers=ADMIN)
    url = "https://git.example/acme/api"
    admin = ADMIN["Authorization"].removeprefix("Bearer ")
    done = tool(
        client, admin, "set_project_repository", project="acme", repository_url=url
    )
    assert done["repository_url"] == url
    [acme] = [
        p
        for p in client.get("/api/projects", headers=ADMIN).json()
        if p["slug"] == "acme"
    ]
    assert acme["repository_url"] == url  # the REST view shows what MCP set
    unknown = tool(
        client, admin, "set_project_repository", project="nope", repository_url=url
    )
    assert "unknown project" in unknown["error"]
    refused = tool(
        client,
        admin,
        "set_project_repository",
        project="acme",
        repository_url="http://git.example/acme/api",
    )
    assert "error" in refused
    cleared = tool(
        client, admin, "set_project_repository", project="acme", repository_url=None
    )
    assert cleared["repository_url"] is None
    # Orchestrators do not even see the tool.
    token = agent_token(client, "orchestrator")
    assert "set_project_repository" not in {
        t["name"] for t in rpc(client, token, "tools/list")["tools"]
    }


def test_mcp_and_rest_create_the_same_default_worker_and_honour_overrides(
    client: TestClient, target: FakeTarget
) -> None:
    target.labeled = {"echo:1": ECHO}
    admin = ADMIN["Authorization"].removeprefix("Bearer ")
    via_mcp = tool(client, admin, "create_worker", template="argus-worker", name="m")
    via_rest = create(client, template="argus-worker", name="r").json()
    assert (
        via_mcp["pool"]["capabilities"]
        == via_rest["pool"]["capabilities"]
        == ["git", "python"]
    )
    narrowed = tool(
        client,
        admin,
        "create_worker",
        template="argus-worker",
        name="n",
        advanced={"capabilities": ["task-inputs"]},
    )
    assert narrowed["pool"]["capabilities"] == ["task-inputs"]


def test_default_capabilities_cover_every_capability_the_code_recognises() -> None:
    """The defaults are a closed list: a capability something checks for must be in
    it, or a new default worker silently cannot take that task."""
    from argus_api.tasks.continuation import INPUTS_CAPABILITY
    from argus_api.tasks.deliverable import REPOSITORY_WRITE
    from argus_core.fleet import WORKER_CAPABILITIES

    assert set(WORKER_CAPABILITIES) == {REPOSITORY_WRITE, INPUTS_CAPABILITY}
