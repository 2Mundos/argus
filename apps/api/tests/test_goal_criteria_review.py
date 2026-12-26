# ruff: noqa: F811  (the `client` fixture is imported from test_mcp)
"""Sorting a spec into criteria and context, and the agent review a spec goal needs
before an admin confirms and activates it (goals spec 3.1.1, 3.1.2)."""

import json
import sqlite3

import pytest
from argus_api.db import Database
from argus_api.db.migrate import load_migrations
from argus_api.goals.markdown import (
    body_first_line,
    context_kind,
    extract_criteria,
    slice_spec,
)
from argus_api.tasks import service as tasks
from argus_core.goals import MAX_EXCLUDED_ITEMS, MAX_GOAL_CRITERIA
from fastapi.testclient import TestClient
from goal_spec_fixtures import GOVERNANCE_SPEC, RESOURCE_PLAN
from test_goals import ADMIN, _db, _make_task, _run
from test_mcp import ADMIN_TOKEN, client, tool  # noqa: F401  (fixtures)

SHA = "a" * 40

# -- Deterministic sorting -------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "criteria", "excluded"),
    [
        (
            RESOURCE_PLAN,
            {
                "3. Goals": 2,
                "6.1 Images": 2,
                "6.3 Budgets": 1,
            },
            {
                "current_state": 4,
                "non_goal": 2,
                "constraint": 2,
                "rationale": 1,
                "open_question": 2,
            },
        ),
        (
            GOVERNANCE_SPEC,  # its requirements start after 29 context bullets
            {
                "4.2 Policy loading": 2,
                "4.3 Reporting": 1,
                "6. Implementation Consequences": 2,
            },
            {
                "glossary": 12,
                "non_goal": 9,
                "rationale": 8,
                "constraint": 1,
                "open_question": 1,
                "prose_section": 2,
            },
        ),
    ],
)
def test_context_sections_are_excluded_and_later_requirements_kept(
    spec: str, criteria: dict[str, int], excluded: dict[str, int]
) -> None:
    sliced = slice_spec(spec)
    by_section: dict[str, int] = {}
    for c in sliced.proposed_criteria:
        section = (c.source_ref or "").rsplit(" (L", 1)[0]
        by_section[section] = by_section.get(section, 0) + 1
    assert by_section == criteria
    by_kind: dict[str, int] = {}
    for item in sliced.excluded_items:
        by_kind[item.kind.value] = by_kind.get(item.kind.value, 0) + 1
        assert item.reason and item.source_ref
    assert by_kind == excluded
    assert sliced.omitted_items == 0


def test_a_wrapped_bullet_is_one_whole_outcome() -> None:
    outcomes = [c.outcome for c in slice_spec(RESOURCE_PLAN).proposed_criteria]
    assert outcomes[1].endswith("and back to one within thirty seconds.")


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("2. Non-Goals", "non_goal"),
        ("**Out of scope:**", "non_goal"),
        ("Glossary and Terms", "glossary"),
        ("Current state of the app", "current_state"),
        ("Technical constraints (v1)", "constraint"),
        ("Why a plugin", "rationale"),
        ("Constraint solver", None),
        ("Terms of service page", None),
        ("Non-goals and rollout", None),
        ("Context menu", None),
        ("Goals", None),
    ],
)
def test_only_a_whole_context_title_excludes(title: str, kind: str | None) -> None:
    assert context_kind(title) == kind


def test_a_chosen_context_section_is_not_excluded_by_its_own_title() -> None:
    sliced = slice_spec(RESOURCE_PLAN, "Constraints")
    assert len(sliced.proposed_criteria) == 2


def test_a_checklist_wins_and_its_limit_loses_nothing() -> None:
    checks = "\n".join(f"- [ ] Deliver outcome number {n}" for n in range(1, 104))
    found = extract_criteria(
        f"# Spec\n\n## Work\n\n{checks}\n- [x] Deliver the finished outcome\n\n"
        "## Notes\n\n- A bullet outside the checklist\n"
    )
    assert len(found.criteria) == MAX_GOAL_CRITERIA
    assert [e.kind.value for e in found.excluded] == [
        *["over_limit"] * 4,
        "outside_checklist",
    ]
    assert found.excluded[0].text == "Deliver outcome number 101"

    context = "\n".join(f"- Excluded item number {n}" for n in range(305))
    found = extract_criteria(f"# Spec\n\n## Non-goals\n\n{context}\n")
    assert len(found.excluded) == MAX_EXCLUDED_ITEMS
    assert found.omitted == 5


def test_a_prose_spec_proposes_its_requirement_sections() -> None:
    found = extract_criteria(
        "# Spec\n\n## Background\n\nIt is slow.\n\n## Import\n\nIt reads CSV files.\n"
    )
    assert [c.outcome for c in found.criteria] == ["Satisfy section: Import"]
    assert [(e.text, e.kind.value) for e in found.excluded] == [
        ("It is slow.", "current_state")
    ]


def test_prose_and_tables_beside_a_list_are_shown_with_file_line_numbers() -> None:
    body = (
        "\n# Import\n\nThe importer must accept CSV.\n\n## Formats\n\n"
        "| Format | Limit |\n\nIt supports:\n\n- Compressed CSV uploads\n"
    )
    text = f"---\nstatus: draft\n---\n{body}"
    sliced = slice_spec(body, first_line=body_first_line(text, body))
    assert sliced.section_label is None  # the whole file, not its first heading
    [criterion] = sliced.proposed_criteria
    assert criterion.source_ref == "Formats (L15)"
    assert text.splitlines()[14] == "- Compressed CSV uploads"
    assert [(e.text, e.kind.value) for e in sliced.excluded_items] == [
        ("The importer must accept CSV.", "prose_section"),
        ("| Format | Limit |", "prose_section"),
    ]


def test_text_in_context_bold_lines_and_code_blocks_is_listed() -> None:
    found = extract_criteria(
        "# Spec\n\n## Constraints\n\nOne region only.\n\n- No new vendor\n\n"
        "## Export\n\n**Exports must be encrypted.**\n\n- Write one file per day\n\n"
        "```gherkin\nThen the file is signed\n```\n"
    )
    assert [c.outcome for c in found.criteria] == ["Write one file per day"]
    assert [(e.text, e.kind.value) for e in found.excluded] == [
        ("No new vendor", "constraint"),
        ("One region only.", "constraint"),
        ("Exports must be encrypted. Then the file is signed", "prose_section"),
    ]


# -- Review, confirmation and activation -----------------------------------------


def _account(client: TestClient, kind: str) -> None:
    async def _insert() -> None:
        async with _db(client).write() as tx:
            await tx.conn.execute(
                "INSERT INTO accounts (id, name, provider, kind, secret_ref, state,"
                " created_at, updated_at) VALUES (?, ?, 'anthropic', ?, 'sops:x',"
                " 'available', '2026-12-26T00:00:00Z', '2026-12-26T00:00:00Z')",
                (kind, kind, kind),
            )

    _run(client, _insert)


def _register(client: TestClient, role: str) -> tuple[str, dict[str, str]]:
    boot = client.post(
        "/api/agents/bootstrap-tokens", json={"role": role}, headers=ADMIN
    ).json()
    agent = client.post(
        "/api/agents/register", json={"bootstrap_token": boot["token"]}
    ).json()
    return agent["agent"]["id"], {"Authorization": f"Bearer {agent['token']}"}


def _spec_draft(client: TestClient, **extra) -> dict:
    sliced = slice_spec(RESOURCE_PLAN)
    res = client.post(
        "/api/projects/demo/goals",
        headers=ADMIN,
        json={
            "title": "Optimize resources",
            "source": {
                "kind": "spec",
                "path": "docs/plans/resources.draft.md",
                "commit_sha": SHA,
                "excerpt": sliced.excerpt,
                "excluded_items": [
                    i.model_dump(mode="json") for i in sliced.excluded_items
                ],
            },
            "criteria": [c.model_dump(mode="json") for c in sliced.proposed_criteria],
            **extra,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def _act(client: TestClient, goal: dict, action: str, headers=ADMIN, **body):
    return client.post(
        f"/api/goals/{goal['id']}/{action}",
        headers=headers,
        json={"expected_version": goal["version"], **body},
    )


def _get(client: TestClient, goal: dict) -> dict:
    return client.get(f"/api/goals/{goal['id']}", headers=ADMIN).json()


def _finish_review(client: TestClient, task_id: str, data: dict):
    """Claim the review as a worker on a subscription account and complete it."""
    agent_id, headers = _register(client, "worker")
    db: Database = _db(client)

    async def _claim() -> int:
        async with db.write() as tx:
            task = await tasks.claim(tx, agent_id, [], runtime_providers=["anthropic"])
        assert task is not None and task.id == task_id
        return task.attempt

    attempt = _run(client, _claim)
    return lambda payload=data: client.post(
        f"/api/tasks/{task_id}/complete",
        headers=headers,
        json={
            "attempt": attempt,
            "result": {"summary": "One already met", "data": payload},
        },
    )


MET = {"reference": "deploy/api.yaml:12", "summary": "Limits match the measured p95."}
REVIEW = {
    "checked_commit": SHA,
    "criteria": [
        {
            "outcome": "API requests and limits follow the measured p95 usage",
            "evidence_requirement": "Manifest and usage report",
            "item_ids": ["c1"],
            "status": "already_met",
            "evidence": [MET],
        },
        {
            "outcome": "The worker scales to zero and back within thirty seconds",
            "evidence_requirement": "Load test",
            "item_ids": ["c2"],
            "status": "open",
        },
    ],
    # c3 and every extracted exclusion are left out on purpose.
    "excluded": [
        {"item_id": "c4", "kind": "rationale", "reason": "Says why images are small"},
        {"item_id": "c5", "kind": "duplicate", "reason": "Covered by the quota spec"},
        {"item_id": "c1", "kind": "other", "reason": "Already a criterion"},
        {"item_id": "c99", "kind": "other", "reason": "No such item"},
    ],
}


def test_a_spec_goal_activates_only_after_review_and_confirmation(
    client: TestClient,
) -> None:
    _account(client, "subscription")
    _, orch = _register(client, "orchestrator")
    goal = _spec_draft(client)
    assert goal["criteria_review_state"] == "required"
    assert (goal["open_count"], goal["next_action"]) == (0, "Start the criteria review")
    assert {c["status"] for c in goal["criteria"]} == {"proposed"}

    # Neither step can be skipped, and a proposal takes no work or evidence.
    for action, body in (("activate", {}), ("confirm-criteria", {"confirmed": True})):
        refused = _act(client, goal, action, **body)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "criteria_review_required"
    evidence = {
        "kind": "external_check",
        "criterion_ids": ["c1"],
        "reference": "x",
        "summary": "y",
    }
    task = {"project": "demo", "title": "Work", "goal_id": goal["id"]}
    other = _make_task(client)
    client.post(f"/api/tasks/{other}/cancel", headers=ADMIN, json={})
    for path, body in (
        (f"/api/goals/{goal['id']}/evidence", evidence),
        ("/api/tasks", {**task, "goal_criterion_ids": ["c1"]}),
        (
            f"/api/goals/{goal['id']}/tasks",
            {"task_id": other, "criterion_ids": ["c1"]},
        ),
    ):
        refused = client.post(path, headers=ADMIN, json=body)
        assert refused.json()["detail"]["code"] == "criteria_review_required"

    started = tool(
        client,
        orch["Authorization"].removeprefix("Bearer "),
        "manage_goal",
        action="review_criteria",
        goal_id=goal["id"],
        payload={"expected_version": goal["version"]},
    )
    assert started["criteria_review_state"] == "running"
    review_task = started["criteria_review"]["task_id"]
    assert [t["task_id"] for t in started["tasks"]] == [review_task]
    assert (
        _act(client, started, "criteria-review").json()["detail"]["code"]
        == "criteria_review_running"
    )
    # Confirming would overwrite an edit made now.
    edit = {
        "criteria": [{"outcome": "New", "evidence_requirement": "e"}],
        "expected_version": started["version"],
    }
    refused = client.patch(f"/api/goals/{goal['id']}", headers=ADMIN, json=edit)
    assert refused.json()["detail"]["code"] == "criteria_review_running"
    edit = {
        "source": {**started["source"], "excluded_items": []},
        "expected_version": started["version"],
    }
    refused = client.patch(f"/api/goals/{goal['id']}", headers=ADMIN, json=edit)
    assert refused.json()["detail"]["code"] == "criteria_review_running"
    task = client.get(f"/api/tasks/{review_task}", headers=ADMIN).json()
    assert task["required_capabilities"] == [] and task["deliverable"] == "response"
    assert '"id": "c5"' in task["spec"] and '"id": "x11"' in task["spec"]

    complete = _finish_review(client, review_task, REVIEW)
    unproven = {**REVIEW["criteria"][0], "evidence": []}
    refused = complete({**REVIEW, "criteria": [unproven]})
    assert refused.status_code == 422, refused.text  # already met needs a citation
    assert complete().status_code == 200

    proposed = _get(client, goal)
    review = proposed["criteria_review"]
    assert review["state"] == proposed["criteria_review_state"] == "proposed"
    assert review["summary"] == "One already met"
    edit["expected_version"] = proposed["version"]
    refused = client.patch(f"/api/goals/{goal['id']}", headers=ADMIN, json=edit)
    assert refused.json()["detail"]["code"] == "criteria_review_open"
    assert len(proposed["criteria"]) == 5  # the draft changes only on confirmation
    excluded = {i["text"][:20]: i for i in review["excluded_items"]}
    assert len(review["excluded_items"]) == 3 + 11
    assert excluded["Build the API image "]["kind"] == "not_reviewed"
    assert excluded["Alert when a namespa"]["reason"] == "Covered by the quota spec"

    assert _act(client, started, "confirm-criteria", confirmed=True).status_code == 409
    assert (
        _act(client, proposed, "confirm-criteria", orch, confirmed=True).status_code
        == 403
    )
    confirmed = _act(client, proposed, "confirm-criteria", confirmed=True)
    assert confirmed.status_code == 200, confirmed.text
    goal = confirmed.json()
    assert [c["status"] for c in goal["criteria"]] == ["needs_review", "open"]
    assert goal["verified_count"] == 0
    [ev] = goal["evidence"]
    assert (ev["reference"], ev["tested_revision"]) == (MET["reference"], SHA)
    assert ev["task_id"] == review_task and ev["criterion_ids"] == ["c1"]
    assert goal["source"]["excluded_items"] == review["excluded_items"]

    active = _act(client, goal, "activate")
    assert active.status_code == 200, active.text
    verified = client.post(
        f"/api/goals/{goal['id']}/criteria/c1/verdict",
        headers=orch,
        json={"verdict": "verify", "evidence_id": ev["id"], "rationale": "Read it"},
    )
    assert verified.json()["criteria"][0]["status"] == "verified"


def test_the_admin_restores_an_item_and_edits_survive_reconfirmation(
    client: TestClient,
) -> None:
    _account(client, "subscription")
    goal = _act(client, _spec_draft(client), "criteria-review").json()
    task_id = goal["criteria_review"]["task_id"]
    assert _finish_review(client, task_id, REVIEW)().status_code == 200
    goal = _get(client, goal)
    review = goal["criteria_review"]
    restored, *kept = review["excluded_items"]
    criteria = [
        *review["criteria"],
        {
            "outcome": restored["text"],
            "evidence_requirement": "Image size check",
            "source_ref": restored["source_ref"],
        },
    ]
    alone = _act(client, goal, "confirm-criteria", confirmed=True, criteria=criteria)
    assert alone.status_code == 422  # one list without the other would hide items
    goal = _act(
        client,
        goal,
        "confirm-criteria",
        confirmed=True,
        criteria=criteria,
        excluded_items=kept,
    ).json()
    assert [c["id"] for c in goal["criteria"]] == ["c1", "c2", "c3"]
    assert goal["criteria"][2]["outcome"] == restored["text"]
    assert goal["source"]["excluded_items"] == kept

    # Editing the draft withdraws the confirmation but not the review or the evidence.
    fields = ("id", "outcome", "evidence_requirement", "source_ref", "human_only")
    edited = client.patch(
        f"/api/goals/{goal['id']}",
        headers=ADMIN,
        json={
            "criteria": [{k: c[k] for k in fields} for c in goal["criteria"][:2]],
            "expected_version": goal["version"],
        },
    ).json()
    assert _act(client, edited, "activate").status_code == 409
    again = _act(client, edited, "confirm-criteria", confirmed=True).json()
    assert [c["status"] for c in again["criteria"]] == ["needs_review", "open"]

    # The same outcomes keep their ids and evidence without ids or in another order.
    swapped = client.patch(
        f"/api/goals/{goal['id']}",
        headers=ADMIN,
        json={
            "criteria": [
                {k: c[k] for k in fields if k != "id"}
                for c in reversed(again["criteria"])
            ],
            "expected_version": again["version"],
        },
    ).json()
    again = _act(client, swapped, "confirm-criteria", confirmed=True).json()
    assert {c["outcome"]: c["status"] for c in again["criteria"]} == {
        c["outcome"]: c["status"] for c in goal["criteria"][:2]
    }
    assert again["criteria"][1]["id"] == "c1"

    # A second review that rewords c1 or c2 must not hand it the first one's evidence
    # or linked work.
    linked = client.post(
        f"/api/goals/{goal['id']}/tasks",
        headers=ADMIN,
        json={"task_id": task_id, "criterion_ids": [again["criteria"][0]["id"]]},
    )
    again = linked.json()
    rerun = _act(client, again, "criteria-review").json()
    assert rerun["criteria_confirmed"] is False
    reworded = {**REVIEW["criteria"][1], "outcome": "A different outcome entirely"}
    task_id = rerun["criteria_review"]["task_id"]
    done = _finish_review(client, task_id, {**REVIEW, "criteria": [reworded]})()
    assert done.status_code == 200, done.text
    final = _act(client, _get(client, goal), "confirm-criteria", confirmed=True).json()
    assert [(c["id"], c["status"]) for c in final["criteria"]] == [("c3", "open")]
    assert final["criteria"][0]["linked_task_ids"] == []

    # A changed source needs a new review.
    moved = client.patch(
        f"/api/goals/{goal['id']}",
        headers=ADMIN,
        json={
            "source": {**final["source"], "commit_sha": "b" * 40},
            "expected_version": final["version"],
        },
    ).json()
    assert moved["criteria_review_state"] == "required"
    assert _act(client, moved, "confirm-criteria", confirmed=True).status_code == 409


def test_a_review_that_cannot_run_leaves_a_draft_that_says_why(
    client: TestClient,
) -> None:
    refused = client.post(
        "/api/projects/demo/goals",
        headers=ADMIN,
        json={
            "title": "Skip the review",
            "source": {"kind": "spec", "path": "docs/a.md"},
            "criteria": [{"outcome": "x", "evidence_requirement": "y"}],
            "confirm_criteria": True,
        },
    )
    assert refused.json()["detail"]["code"] == "criteria_review_required"

    # Cancelling a draft is no way around the review.
    goal = _act(client, _spec_draft(client), "cancel").json()
    assert _act(client, goal, "confirm-criteria", confirmed=True).status_code == 409

    _account(client, "api_key")  # a paid key never serves the review
    goal = _spec_draft(client)
    refused = _act(client, goal, "criteria-review")
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "no_subscription_account"
    assert _get(client, goal) == goal

    _account(client, "subscription")
    goal = _act(client, goal, "criteria-review").json()
    task_id = goal["criteria_review"]["task_id"]
    assert (
        client.post(f"/api/tasks/{task_id}/cancel", headers=ADMIN, json={}).status_code
        == 200
    )
    goal = _get(client, goal)
    assert (goal["state"], goal["criteria_review_state"]) == ("draft", "failed")
    assert goal["next_action"] == (
        "Start the criteria review again: the review task was cancelled"
    )
    assert _act(client, goal, "activate").status_code == 409
    assert _act(client, goal, "criteria-review").status_code == 200


def test_migration_0115_sends_spec_drafts_to_review() -> None:
    conn = sqlite3.connect(":memory:")
    for migration in load_migrations()[:114]:
        conn.executescript(migration.sql)
    conn.execute("PRAGMA foreign_keys = OFF")
    source = {"kind": "spec", "section": "1. Why", "excluded_sections": []}
    whole = json.dumps({**source, "excerpt": "# 1. Why\n\nText\n\n# 2. What\n\n- X"})
    nested = json.dumps({**source, "excerpt": "## 1. Why\n\nText\n\n# 2. What\n\n- X"})
    part = json.dumps({**source, "excerpt": "# 1. Why\n\nText\n\n## 1.1 More\n\n- X"})
    rows = [
        ("whole", "draft", None, "spec", whole),
        ("nested", "draft", None, "spec", nested),
        ("part", "cancelled", "draft", "spec", part),
        ("active", "active", None, "spec", whole),
        ("text", "draft", None, "text", "{}"),
    ]
    for goal_id, state, previous, kind, source in rows:
        conn.execute(
            "INSERT INTO goals (id, project, title, state, previous_state, mode,"
            " source_kind, source_json, criteria_confirmed, created_by, created_at,"
            " updated_at) VALUES (?, 'p', 't', ?, ?, 'track_only', ?, ?, 1, 'a', '', '')",
            (goal_id, state, previous, kind, source),
        )
        conn.execute(
            "INSERT INTO goal_revisions (id, goal_id, revision, source_json,"
            " criteria_json, criteria_confirmed, created_by, created_at)"
            " VALUES (?, ?, 1, ?, '[]', 1, 'a', '')",
            (goal_id, goal_id, source),
        )
    conn.executescript(load_migrations()[114].sql)
    for table in ("goals", "goal_revisions"):
        assert conn.execute(
            "SELECT id, criteria_confirmed, json_extract(source_json, '$.section')"
            f" FROM {table} ORDER BY rowid"
        ).fetchall() == [
            ("whole", 0, None),
            ("nested", 0, None),
            ("part", 0, "1. Why"),
            ("active", 1, "1. Why"),
            ("text", 1, None),
        ]
