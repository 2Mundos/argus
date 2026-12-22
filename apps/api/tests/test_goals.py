# ruff: noqa: F811  (the `client` fixture is imported from test_mcp)
"""Goals lifecycle, forge spec reader, verification gates, revisions, Inbox,
task-graph anchor, task back-links, and compact MCP tools (goals spec)."""

import httpx2 as httpx
import pytest
from argus_api.db import Database
from argus_api.secrets import MemorySecretStore
from argus_api.tasks import delivery as delivery_mod
from argus_core.goals import SPEC_MAX_BYTES
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_mcp import ADMIN_TOKEN, client, register, tool  # noqa: F401  (fixtures)

ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


def _db(client: TestClient) -> Database:
    assert isinstance(client.app, FastAPI)
    return client.app.state.db


def _run(client: TestClient, fn):
    assert client.portal is not None
    return client.portal.call(fn)


def _create_project(
    client: TestClient, slug: str = "demo", repo_url: str | None = None
) -> None:
    if slug == "demo" and repo_url is None:
        return  # already seeded by conftest

    async def _seed() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "INSERT OR REPLACE INTO projects"
                " (slug, name, description, repository_url, created_at, updated_at)"
                " VALUES (?, ?, '', ?, '2026-12-22T00:00:00Z', '2026-12-22T00:00:00Z')",
                (slug, slug.title(), repo_url),
            )

    _run(client, _seed)


def _make_task(
    client: TestClient,
    title: str = "Goal task",
    project: str = "demo",
    depends_on: list[str] | None = None,
) -> str:
    res = client.post(
        "/api/tasks",
        headers=ADMIN,
        json={
            "project": project,
            "title": title,
            "depends_on": depends_on or [],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _create_goal(
    client: TestClient,
    headers: dict[str, str] = ADMIN,
    *,
    project: str = "demo",
    title: str = "Ship payments",
    mode: str = "track_only",
    criteria: list[dict] | None = None,
    confirm_criteria: bool = False,
) -> dict:
    res = client.post(
        f"/api/projects/{project}/goals",
        headers=headers,
        json={
            "title": title,
            "source": {"kind": "text", "objective": "Deliver verified payments."},
            "criteria": criteria
            or [
                {
                    "outcome": "Checkout endpoint returns 200",
                    "evidence_requirement": "Integration test artifact",
                }
            ],
            "mode": mode,
            "cycle_budget": 6,
            "confirm_criteria": confirm_criteria,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


# -- Scope & project boundaries --------------------------------------------------


def test_global_project_refused_and_worker_forbidden(client: TestClient) -> None:
    _create_project(client, "demo")
    worker = register(client, "worker")
    w_hdr = {"Authorization": f"Bearer {worker}"}

    # Global project refused with 422
    assert client.get("/api/projects/global/goals", headers=ADMIN).status_code == 422
    assert (
        client.post(
            "/api/projects/global/goals",
            headers=ADMIN,
            json={
                "title": "Bad",
                "source": {"kind": "text", "objective": "Nope"},
                "criteria": [{"outcome": "x", "evidence_requirement": "y"}],
            },
        ).status_code
        == 422
    )

    # Worker refused with 403 on list, create, get, and task-graph?goal_id=...
    goal = _create_goal(client)
    assert client.get("/api/projects/demo/goals", headers=w_hdr).status_code == 403
    assert client.get(f"/api/goals/{goal['id']}", headers=w_hdr).status_code == 403
    assert (
        client.get(
            f"/api/projects/demo/task-graph?goal_id={goal['id']}", headers=w_hdr
        ).status_code
        == 403
    )


# -- Bounded forge spec reader & Markdown extraction -----------------------------


def test_validate_spec_path_rejects_traversal_absolute_and_non_md() -> None:
    norm, err = delivery_mod.validate_spec_path("docs/specs/goals.spec.md")
    assert err is None
    assert norm == "docs/specs/goals.spec.md"
    for bad in ("../secret.md", "/etc/passwd.md", "docs/foo.py", "a/../b.md", ""):
        _, bad_err = delivery_mod.validate_spec_path(bad)
        assert bad_err is not None, f"expected error for {bad!r}"


def test_preview_spec_and_compare_with_latest_and_fallback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create_project(client, "specproj", "https://github.com/acme/specproj")

    spec_v1 = (
        "# Payments Spec\n\n"
        "## Functional requirements\n"
        "- [ ] Charge card via Stripe\n"
        "- [ ] Record ledger row\n\n"
        "## Non-goals\n"
        "- Crypto payouts\n"
    )
    spec_v2 = (
        "# Payments Spec\n\n"
        "## Functional requirements\n"
        "- [ ] Charge card via Stripe\n"
        "- [ ] Record ledger row\n"
        "- [ ] Emit receipt webhook\n\n"
        "## Non-goals\n"
        "- Crypto payouts\n"
    )
    state = {"sha": "a" * 40, "body": spec_v1, "ok": True}

    async def fake_read_md(
        self,
        conn,
        repo,
        path: str,
        *,
        ref: str | None = None,
        max_bytes: int = 256 * 1024,
    ) -> delivery_mod.ForgeFileResult:
        if not state["ok"]:
            return delivery_mod.ForgeFileResult(
                ok=False,
                path=path,
                error="repository token unavailable",
                can_request_inspection_task=True,
            )
        return delivery_mod.ForgeFileResult(
            ok=True,
            path=path,
            commit_sha=state["sha"],
            ref=ref or "main",
            content=state["body"],
        )

    monkeypatch.setattr(delivery_mod.PrChecker, "read_markdown_file", fake_read_md)

    # Preview succeeds deterministically without any model call
    prev = client.post(
        "/api/projects/specproj/goals/preview-spec",
        headers=ADMIN,
        json={
            "path": "docs/specs/payments.spec.md",
            "section": "Functional requirements",
        },
    )
    assert prev.status_code == 200, prev.text
    p = prev.json()
    assert p["ok"] is True
    assert p["commit_sha"] == "a" * 40
    assert len(p["proposed_criteria"]) == 2
    assert "Non-goals" in p["excluded_sections"]

    # Create goal pinned to commit v1
    created = client.post(
        "/api/projects/specproj/goals",
        headers=ADMIN,
        json={
            "title": "Payments v1",
            "source": {
                "kind": "spec",
                "path": "docs/specs/payments.spec.md",
                "ref": "main",
                "commit_sha": p["commit_sha"],
                "section": "Functional requirements",
                "excerpt": p["excerpt"],
                "excluded_sections": p["excluded_sections"],
            },
            "criteria": p["proposed_criteria"],
            "mode": "track_only",
        },
    )
    assert created.status_code == 201, created.text
    goal = created.json()

    # Compare against updated commit v2 returns a unified diff
    state["sha"] = "b" * 40
    state["body"] = spec_v2
    cmp_res = client.get(f"/api/goals/{goal['id']}/compare", headers=ADMIN)
    assert cmp_res.status_code == 200, cmp_res.text
    cmp = cmp_res.json()
    assert cmp["changed"] is True
    assert cmp["latest_commit"] == "b" * 40
    assert "+- [ ] Emit receipt webhook" in cmp["diff"]

    # When forge reader is unavailable, preview returns fallback flag & inspection task works
    state["ok"] = False
    fail_prev = client.post(
        "/api/projects/specproj/goals/preview-spec",
        headers=ADMIN,
        json={"path": "docs/specs/payments.spec.md"},
    )
    assert fail_prev.status_code == 200
    assert fail_prev.json()["ok"] is False
    assert fail_prev.json()["can_request_inspection_task"] is True

    insp = client.post(
        "/api/projects/specproj/goals/inspection-task",
        headers=ADMIN,
        json={"path": "docs/specs/payments.spec.md"},
    )
    assert insp.status_code == 201, insp.text
    assert insp.json()["kind"] == "generic"


async def test_forge_reader_rejects_oversized_file(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "x" * (SPEC_MAX_BYTES + 10)

    def handler(req: httpx.Request) -> httpx.Response:
        if "/contents/" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "size": len(big),
                    "encoding": "base64",
                    "content": "",
                },
            )
        return httpx.Response(
            200,
            json={
                "default_branch": "main",
                "sha": "c" * 40,
                "commit": {"sha": "c" * 40},
                "object": {"sha": "c" * 40},
            },
        )

    checker = delivery_mod.PrChecker(
        MemorySecretStore(), transport=httpx.MockTransport(handler)
    )

    async def fake_login(conn, ref):
        return ("ghp_test_token", "pat")

    monkeypatch.setattr(checker, "login", fake_login)
    async with db.read() as conn:
        res = await checker.read_markdown_file(
            conn, ("github", "acme", "repo"), "docs/big.md"
        )
    assert res.ok is False
    assert "256" in (res.error or "") or "large" in (res.error or "").lower()


async def test_forge_tree_listing_filters_markdown_and_reports_truncation(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "d" * 40

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/git/trees/" in url:
            return httpx.Response(
                200,
                json={
                    "sha": sha,
                    "truncated": True,
                    "tree": [
                        {
                            "path": "docs/specs/payments.spec.md",
                            "type": "blob",
                            "mode": "100644",
                            "size": 123,
                        },
                        {"path": "src/main.py", "type": "blob", "mode": "100644"},
                        {"path": "docs", "type": "tree", "mode": "040000"},
                        {
                            "path": "README.md",
                            "type": "blob",
                            "mode": "100644",
                            "size": 10,
                        },
                        {
                            "path": "link.md",
                            "type": "blob",
                            "mode": "120000",
                            "size": 5,
                        },
                        {"path": "../evil.md", "type": "blob", "mode": "100644"},
                    ],
                },
            )
        if "/branches/" in url:
            return httpx.Response(200, json={"commit": {"sha": sha}})
        return httpx.Response(200, json={"default_branch": "main"})

    checker = delivery_mod.PrChecker(
        MemorySecretStore(), transport=httpx.MockTransport(handler)
    )

    async def fake_login(conn, ref):
        return ("ghp_test_token", "pat")

    monkeypatch.setattr(checker, "login", fake_login)
    async with db.read() as conn:
        res = await checker.list_markdown_files(conn, ("github", "acme", "repo"))
    assert res.ok is True
    assert res.commit_sha == sha
    assert res.truncated is True
    assert [e.path for e in res.entries] == [
        "docs/specs/payments.spec.md",
        "README.md",
    ]
    assert res.entries[0].size == 123


async def test_forge_tree_listing_finds_markdown_after_many_non_md_blobs(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Markdown must not be missed when many non-markdown blobs precede it in the tree."""
    sha = "c" * 40
    tree = [
        {"path": f"src/module{i}.py", "type": "blob", "mode": "100644"}
        for i in range(12_000)
    ]
    tree.append(
        {
            "path": "docs/specs/late.spec.md",
            "type": "blob",
            "mode": "100644",
            "size": 9,
        }
    )

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/git/trees/" in url:
            return httpx.Response(
                200, json={"sha": sha, "truncated": False, "tree": tree}
            )
        if "/branches/" in url:
            return httpx.Response(200, json={"commit": {"sha": sha}})
        return httpx.Response(200, json={"default_branch": "main"})

    checker = delivery_mod.PrChecker(
        MemorySecretStore(), transport=httpx.MockTransport(handler)
    )

    async def fake_login(conn, ref):
        return ("ghp_test_token", "pat")

    monkeypatch.setattr(checker, "login", fake_login)
    async with db.read() as conn:
        res = await checker.list_markdown_files(conn, ("github", "acme", "repo"))
    assert res.ok is True
    assert [e.path for e in res.entries] == ["docs/specs/late.spec.md"]


def test_list_project_specs_links_goals_and_refuses_worker_and_global(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create_project(client, "speclist", "https://github.com/acme/speclist")

    async def fake_list(self, conn, repo, *, ref=None, max_items=500):
        return delivery_mod.ForgeTreeResult(
            ok=True,
            ref="main",
            commit_sha="e" * 40,
            entries=[
                delivery_mod.ForgeTreeEntry(path="README.md", size=10),
                delivery_mod.ForgeTreeEntry(
                    path="docs/specs/payments.spec.md", size=42
                ),
            ],
            truncated=False,
        )

    monkeypatch.setattr(delivery_mod.PrChecker, "list_markdown_files", fake_list)

    created = client.post(
        "/api/projects/speclist/goals",
        headers=ADMIN,
        json={
            "title": "Payments v1",
            "source": {
                "kind": "spec",
                "path": "docs/specs/payments.spec.md",
                "ref": "main",
                "commit_sha": "e" * 40,
            },
            "criteria": [
                {
                    "outcome": "Charge card via Stripe",
                    "evidence_requirement": "pytest artifact",
                }
            ],
            "mode": "track_only",
        },
    )
    assert created.status_code == 201, created.text
    goal_id = created.json()["id"]

    listed = client.get("/api/projects/speclist/specs", headers=ADMIN)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["ok"] is True
    assert body["commit_sha"] == "e" * 40
    # *.spec.md sorts before other Markdown.
    assert [i["path"] for i in body["items"]] == [
        "docs/specs/payments.spec.md",
        "README.md",
    ]
    linked = body["items"][0]["goals"]
    assert len(linked) == 1
    assert linked[0]["id"] == goal_id
    assert linked[0]["state"] == "draft"

    # Goal summaries carry the pinned source for list rendering.
    goals = client.get("/api/projects/speclist/goals", headers=ADMIN)
    assert goals.status_code == 200, goals.text
    summary = goals.json()["items"][0]
    assert summary["source_kind"] == "spec"
    assert summary["source_path"] == "docs/specs/payments.spec.md"

    worker = register(client, "worker")
    denied = client.get(
        "/api/projects/speclist/specs",
        headers={"Authorization": f"Bearer {worker}"},
    )
    assert denied.status_code == 403

    global_res = client.get("/api/projects/global/specs", headers=ADMIN)
    assert global_res.status_code == 422

    _create_project(client, "norepo")
    norepo = client.get("/api/projects/norepo/specs", headers=ADMIN)
    assert norepo.status_code == 200, norepo.text
    assert norepo.json()["ok"] is False
    assert "no configured repository" in norepo.json()["error"]


# -- Evidence, Verdicts, Human-only, Complete, Reopen, Revisions -----------------


def test_evidence_verdict_gates_complete_and_reopen(client: TestClient) -> None:
    _create_project(client, "demo")
    orch = register(client, "orchestrator")
    o_hdr = {"Authorization": f"Bearer {orch}"}

    goal = _create_goal(
        client,
        criteria=[
            {
                "outcome": "Tests pass",
                "evidence_requirement": "pytest log artifact",
                "human_only": False,
            },
            {
                "outcome": "Visual polish approved",
                "evidence_requirement": "Human signoff",
                "human_only": True,
            },
        ],
    )
    c_auto, c_human = goal["criteria"][0]["id"], goal["criteria"][1]["id"]

    # Orchestrator cannot confirm criteria (admin-only)
    r = client.post(
        f"/api/goals/{goal['id']}/confirm-criteria",
        headers=o_hdr,
        json={"confirmed": True, "expected_version": goal["version"]},
    )
    assert r.status_code == 403

    # Admin confirms criteria and activates
    r = client.post(
        f"/api/goals/{goal['id']}/confirm-criteria",
        headers=ADMIN,
        json={"confirmed": True, "expected_version": goal["version"]},
    )
    assert r.status_code == 200
    goal = r.json()
    assert goal["criteria_confirmed"] is True

    r = client.post(
        f"/api/goals/{goal['id']}/activate",
        headers=ADMIN,
        json={"expected_version": goal["version"]},
    )
    assert r.status_code == 200
    goal = r.json()

    # Create a task, link it as launched_by_goal, attach a bare `response` artifact and a `log` artifact
    task_id = _make_task(client, "Run tests")
    r = client.post(
        f"/api/goals/{goal['id']}/tasks",
        headers=ADMIN,
        json={
            "task_id": task_id,
            "criterion_ids": [c_auto],
            "provenance": "launched_by_goal",
        },
    )
    assert r.status_code == 200

    art_log_id = "art-log-1"

    async def _seed_artifacts() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "INSERT INTO artifacts"
                " (id, task_id, attempt, name, media_type, size, sha256, role, created_by, created_at)"
                " VALUES (?, ?, 1, 'pytest.log', 'text/plain', 20, '11', 'report', 'worker:1', '2026-12-22T00:00:00Z')",
                (art_log_id, task_id),
            )

    _run(client, _seed_artifacts)

    # Bare summary on a response-deliverable task is refused as task_delivery evidence
    resp_task_id = client.post(
        "/api/tasks",
        headers=ADMIN,
        json={"project": "demo", "title": "Summary only", "deliverable": "response"},
    ).json()["id"]
    bad_ev = client.post(
        f"/api/goals/{goal['id']}/evidence",
        headers=o_hdr,
        json={
            "kind": "task_delivery",
            "criterion_ids": [c_auto],
            "task_id": resp_task_id,
            "summary": "Worker said it worked",
        },
    )
    assert bad_ev.status_code == 422
    assert bad_ev.json()["detail"]["code"] == "summary_not_evidence"

    # Orchestrator cannot submit human_observation evidence
    bad_ho = client.post(
        f"/api/goals/{goal['id']}/evidence",
        headers=o_hdr,
        json={
            "kind": "human_observation",
            "criterion_ids": [c_human],
            "summary": "Looks good",
        },
    )
    assert bad_ho.status_code == 403

    # Valid log artifact attached while task is still `ready`
    good_ev = client.post(
        f"/api/goals/{goal['id']}/evidence",
        headers=o_hdr,
        json={
            "kind": "task_artifact",
            "criterion_ids": [c_auto],
            "task_id": task_id,
            "artifact_id": art_log_id,
            "summary": "pytest 42 passed",
        },
    )
    assert good_ev.status_code == 201, good_ev.text
    ev_id = good_ev.json()["id"]

    # Verifying against a non-succeeded task is refused (409)
    bad_ver = client.post(
        f"/api/goals/{goal['id']}/criteria/{c_auto}/verdict",
        headers=o_hdr,
        json={"verdict": "verify", "evidence_id": ev_id, "rationale": "premature"},
    )
    assert bad_ver.status_code == 409

    # Mark task succeeded -> verify now succeeds!
    async def _succeed_task() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = 'succeeded' WHERE id = ?", (task_id,)
            )

    _run(client, _succeed_task)

    ok_ver = client.post(
        f"/api/goals/{goal['id']}/criteria/{c_auto}/verdict",
        headers=o_hdr,
        json={
            "verdict": "verify",
            "evidence_id": ev_id,
            "rationale": "log confirms green",
        },
    )
    assert ok_ver.status_code == 200, ok_ver.text

    # Complete is refused while human_only criterion is still open
    g_now = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    bad_comp = client.post(
        f"/api/goals/{goal['id']}/complete",
        headers=ADMIN,
        json={"expected_version": g_now["version"]},
    )
    assert bad_comp.status_code == 409

    # Admin attaches human_observation, orchestrator still cannot verify human_only criterion
    ho_ev = client.post(
        f"/api/goals/{goal['id']}/evidence",
        headers=ADMIN,
        json={
            "kind": "human_observation",
            "criterion_ids": [c_human],
            "summary": "Checked UI in browser",
        },
    )
    assert ho_ev.status_code == 201
    ho_ev_id = ho_ev.json()["id"]

    orch_ho = client.post(
        f"/api/goals/{goal['id']}/criteria/{c_human}/verdict",
        headers=o_hdr,
        json={"verdict": "verify", "evidence_id": ho_ev_id, "rationale": "looks fine"},
    )
    assert orch_ho.status_code == 403

    # Admin verifies human_only criterion, then revokes, then re-verifies (history preserved)
    r = client.post(
        f"/api/goals/{goal['id']}/criteria/{c_human}/verdict",
        headers=ADMIN,
        json={"verdict": "verify", "evidence_id": ho_ev_id, "rationale": "verified"},
    )
    assert r.status_code == 200
    r = client.post(
        f"/api/goals/{goal['id']}/criteria/{c_human}/verdict",
        headers=ADMIN,
        json={"verdict": "revoke", "rationale": "found regression"},
    )
    assert r.status_code == 200
    r = client.post(
        f"/api/goals/{goal['id']}/criteria/{c_human}/verdict",
        headers=ADMIN,
        json={
            "verdict": "verify",
            "evidence_id": ho_ev_id,
            "rationale": "regression fixed",
        },
    )
    assert r.status_code == 200

    # Complete now succeeds and stores immutable final_report
    g_now = r.json()
    assert len([v for v in g_now["verdicts"] if v["criterion_id"] == c_human]) == 3
    comp = client.post(
        f"/api/goals/{goal['id']}/complete",
        headers=ADMIN,
        json={"expected_version": g_now["version"]},
    )
    assert comp.status_code == 200, comp.text
    done = comp.json()
    assert done["state"] == "completed"
    assert done["final_report"] is not None
    assert len(done["final_report"]["criteria"]) == 2

    # Reopen completed goal resets named criterion and moves state to paused
    reopen = client.post(
        f"/api/goals/{goal['id']}/reopen",
        headers=ADMIN,
        json={
            "criterion_ids": [c_auto],
            "reason": "Flaky test reappeared",
            "expected_version": done["version"],
        },
    )
    assert reopen.status_code == 200, reopen.text
    reopened = reopen.json()
    assert reopened["state"] == "paused"
    statuses = {c["id"]: c["status"] for c in reopened["criteria"]}
    assert statuses[c_auto] == "open"
    assert statuses[c_human] == "verified"


def test_scope_revision_carry_forward_and_inbox_decision(client: TestClient) -> None:
    _create_project(client, "demo")
    goal = _create_goal(
        client,
        mode="automatic",
        criteria=[
            {"outcome": "Keep me verified", "evidence_requirement": "CI link"},
            {"outcome": "Change me", "evidence_requirement": "Old req"},
        ],
    )
    c1, c2 = goal["criteria"][0]["id"], goal["criteria"][1]["id"]
    goal = client.post(
        f"/api/goals/{goal['id']}/activate",
        headers=ADMIN,
        json={"expected_version": goal["version"]},
    ).json()

    # Verify both with external_check (pre-existing proof, task_id=None)
    for cid in (c1, c2):
        ev = client.post(
            f"/api/goals/{goal['id']}/evidence",
            headers=ADMIN,
            json={
                "kind": "external_check",
                "criterion_ids": [cid],
                "reference": "https://ci.example/run/1",
                "summary": "Green run",
            },
        ).json()
        goal = client.post(
            f"/api/goals/{goal['id']}/criteria/{cid}/verdict",
            headers=ADMIN,
            json={"verdict": "verify", "evidence_id": ev["id"], "rationale": "ok"},
        ).json()

    # Escalate creates a human decision in Inbox under goal:<project>
    esc = client.post(
        f"/api/goals/{goal['id']}/escalate",
        headers=ADMIN,
        json={"question": "Should we ship v2 scope?", "criterion_ids": [c2]},
    )
    assert esc.status_code == 201, esc.text
    dec_id = esc.json()["id"]

    inbox = client.get("/api/inbox", headers=ADMIN).json()
    goal_groups = [g for g in inbox["groups"] if g["key"].startswith("goal:")]
    assert goal_groups, inbox

    # Goal shows idle_reason='blocked' while decision is open
    detail = client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()
    assert detail["idle_reason"] == "blocked"
    assert dec_id in detail["blocking"]["decision_ids"]

    # Pause goal (cancels open goal decision) and adopt a revision changing only c2
    paused = client.post(
        f"/api/goals/{goal['id']}/pause",
        headers=ADMIN,
        json={"reason": "Revising scope", "expected_version": detail["version"]},
    ).json()
    assert paused["open_decisions"] == []

    rev = client.post(
        f"/api/goals/{goal['id']}/revisions",
        headers=ADMIN,
        json={
            "criteria": [
                {
                    "id": c1,
                    "outcome": "Keep me verified",
                    "evidence_requirement": "CI link",
                },
                {
                    "id": c2,
                    "outcome": "Change me",
                    "evidence_requirement": "Stricter req",
                },
            ],
            "note": "Tightened criterion 2",
            "expected_version": paused["version"],
        },
    )
    assert rev.status_code == 200, rev.text
    revised = rev.json()
    assert revised["revision"] == 2
    by_id = {c["id"]: c["status"] for c in revised["criteria"]}
    assert by_id[c1] == "verified"  # carried forward!
    assert (
        by_id[c2] == "open"
    )  # lost verification because evidence_requirement changed!


# -- Task Graph goal_id anchor, Task back-links, and Compact MCP tools -----------


def test_task_graph_goal_anchor_task_backlinks_and_mcp_tools(
    client: TestClient,
) -> None:
    _create_project(client, "demo")
    # Create an old succeeded task (>7 days old) as dependency of a goal-linked task
    dep_id = _make_task(client, "Old prerequisite")

    async def _age_dep() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "UPDATE tasks SET state = 'succeeded', updated_at = ? WHERE id = ?",
                ("2020-01-01T00:00:00+00:00", dep_id),
            )

    _run(client, _age_dep)
    goal_task_id = _make_task(client, "Goal work", depends_on=[dep_id])
    unrelated_id = _make_task(client, "Unrelated task")

    goal = _create_goal(client, title="Anchored Goal")
    client.post(
        f"/api/goals/{goal['id']}/tasks",
        headers=ADMIN,
        json={
            "task_id": goal_task_id,
            "criterion_ids": [goal["criteria"][0]["id"]],
        },
    )

    # Task graph with goal_id includes goal task (in_goal=True) + >7d dep (in_goal=False), excludes unrelated
    g_res = client.get(
        f"/api/projects/demo/task-graph?goal_id={goal['id']}", headers=ADMIN
    )
    assert g_res.status_code == 200, g_res.text
    nodes = {n["id"]: n for n in g_res.json()["nodes"]}
    assert goal_task_id in nodes and nodes[goal_task_id]["in_goal"] is True
    assert dep_id in nodes and nodes[dep_id]["in_goal"] is False
    assert unrelated_id not in nodes

    # Task detail exposes goal_links for admin, hidden for worker (even when claimed)
    worker = register(client, "worker")
    claimed = client.post(
        "/api/tasks/claim",
        headers={"Authorization": f"Bearer {worker}"},
        json={"task_id": goal_task_id},
    )
    assert claimed.status_code == 200, claimed.text

    t_admin = client.get(f"/api/tasks/{goal_task_id}", headers=ADMIN).json()
    assert len(t_admin["goal_links"]) == 1
    assert t_admin["goal_links"][0]["goal_id"] == goal["id"]

    t_worker_res = client.get(
        f"/api/tasks/{goal_task_id}",
        headers={"Authorization": f"Bearer {worker}"},
    )
    assert t_worker_res.status_code == 200, t_worker_res.text
    assert t_worker_res.json()["goal_links"] == []

    # Compact MCP tools work for admin
    listed = tool(client, ADMIN_TOKEN, "list_goals", project="demo")
    assert any(g["id"] == goal["id"] for g in listed["items"])

    fetched = tool(
        client, ADMIN_TOKEN, "get_goal", goal_id=goal["id"], include_history=True
    )
    assert fetched["id"] == goal["id"]
    assert "history" in fetched

    graph_mcp = tool(
        client, ADMIN_TOKEN, "get_task_graph", project="demo", goal_id=goal["id"]
    )
    assert {n["id"] for n in graph_mcp["nodes"]} == {goal_task_id, dep_id}
