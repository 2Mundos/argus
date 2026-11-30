"""A worker run that ends without COMPLETE enters the pre-merge review on the server
(docs/specs/task-delivery-process.spec.md 3.8), then the authorized merge resumes
(pre-merge independent review spec 3.6).

The forge is a stateful mock; Argus never merges, the test plays the worker that holds
the scoped merge authorization and flips the PR to merged on the mock forge.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import httpx2 as httpx
import pytest
from argus_api import main as _main  # noqa: F401 - loads packages in order
from argus_api.tasks import delivery_handoff, merge_resume
from fastapi.testclient import TestClient
from test_execution_routes import fleet as _fleet_fixture
from test_merge_resume import Flow
from test_pre_merge_independent_review import (
    HEAD_1,
    HEAD_2,
    PR_450_NUM,
    PR_450_URL,
    _claim,
    _record_model,
    api_client,  # noqa: F401 - fixture
)

fleet = _fleet_fixture


class Handoff(Flow):
    def start(
        self, *, task_input: dict[str, Any] | None = None, opened: bool = True
    ) -> None:
        """Attempt 1 commits HEAD_1 and opens PR 450 (green), then its run ends.
        Without `opened` the run ends after the commit: no PR on the forge or task."""
        created = self.client.post(
            "/api/tasks",
            json={
                "title": "Ship feature",
                "project": "demo",
                "spec": "implement",
                "difficulty": "standard",
                "deliverable": "pr_merged",
                "review": "none",
                "required_capabilities": ["repository:write"],
                **({"input": task_input} if task_input else {}),
            },
        )
        assert created.status_code == 201, created.text
        self.parent_id = created.json()["id"]
        self.ref = f"argus/task-{self.parent_id[:8]}"
        impl = _claim(self.client, self.headers)
        milestones: list[tuple[str, dict[str, Any]]] = [
            ("commit_created", {"branch": self.ref, "sha": HEAD_1})
        ]
        if opened:
            self.forge.set_pr(PR_450_NUM, head_sha=HEAD_1, head_ref=self.ref)
            milestones.append(("pr_opened", {"number": PR_450_NUM, "url": PR_450_URL}))
        self.forge.set_ci(HEAD_1, "success")
        for kind, data in milestones:
            res = self.client.post(
                f"/api/tasks/{self.parent_id}/progress",
                json={"attempt": 1, "message": kind, "kind": kind, "data": data},
                headers=self.headers,
            )
            assert res.status_code == 200, res.text
        _record_model(
            self.client, self.headers, impl,
            engine="claude", provider="anthropic", model="claude-opus-5-5",
        )  # fmt: skip

    def run_ended(self, attempt: int = 1) -> httpx.Response:
        self.checker._cache.clear()
        return self.client.post(
            f"/api/tasks/{self.parent_id}/run-ended",
            json={"attempt": attempt},
            headers=self.headers,
        )

    def hand_off(self) -> None:
        res = self.run_ended()
        assert res.status_code == 200, res.text
        assert res.json()["handed_off"] is True, res.json()
        assert self.task()["state"] == "in_review"
        self.rev = _claim(self.client, self.headers)
        assert self.rev["kind"] == "code_review"

    def refuse(self, reason: str) -> None:
        res = self.run_ended()
        assert res.status_code == 200, res.text
        assert res.json() == {**res.json(), "handed_off": False, "refusal": reason}
        assert self.task()["state"] == "claimed"  # the run ends the way it does today
        assert self.reviewers() == 0

    def request_changes(self) -> None:
        _record_model(
            self.client, self.headers, self.rev,
            engine="codex", provider="openai", model="gpt-5.5",
        )  # fmt: skip
        finding = {
            "id": "f1",
            "priority": "P2",
            "file": "app.py",
            "title": "unchecked input",
            "description": "the handler trusts a client field",
            "evidence": {"kind": "reading", "detail": "app.py:3"},
        }
        res = self.client.post(
            f"/api/tasks/{self.rev['id']}/complete",
            json={
                "attempt": self.rev["attempt"],
                "result": {
                    "summary": "needs work",
                    "data": {
                        "verdict": "request_changes",
                        "findings": [finding],
                        "head_sha": HEAD_1,
                    },
                },
            },
            headers=self.headers,
        )
        assert res.status_code == 200, res.text

    def never_merged(self) -> None:
        assert self.settle() is False
        assert self.task()["state"] != "succeeded"
        assert self.events(merge_resume.RESUMED_EVENT) == []
        assert "argus-task merge" not in self.task()["spec"]


def test_run_end_without_complete_reviews_and_resumes_the_authorized_merge(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Handoff(api_client)
    flow.start()
    flow.hand_off()
    (handoff,) = flow.events("task.handoff")
    assert handoff["pr"] == PR_450_URL and handoff["head_sha"] == HEAD_1
    assert len(flow.events(delivery_handoff.RUN_ENDED_EVENT)) == 1
    # No worker result was fabricated: the parent never completed.
    assert flow.task()["result"] is None
    assert flow.events("task.complete") == []
    # A repeated run end finds the task no longer claimed and does nothing.
    assert flow.run_ended().status_code == 409
    assert flow.reviewers() == 1

    flow.approve()
    assert flow.settle() is False
    resumed = flow.task()
    assert resumed["state"] == "ready" and "argus-task merge" in resumed["spec"]
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == 1

    merge_attempt = _claim(api_client, flow.headers)
    assert merge_attempt["id"] == flow.parent_id and merge_attempt["attempt"] == 2
    assert merge_attempt["independent_review_approved_head"] == HEAD_1
    assert flow.forge.prs[PR_450_NUM]["merged"] is False
    flow.forge.set_pr(PR_450_NUM, head_sha=HEAD_1, merged=True, head_ref=flow.ref)
    flow.checker._cache.clear()
    done = api_client.post(
        f"/api/tasks/{flow.parent_id}/complete",
        json={"attempt": 2, "result": {"summary": "merged"}},
        headers=flow.headers,
    )
    assert done.status_code == 200, done.text
    final = flow.task()
    assert final["state"] == "succeeded" and final["block_reason"] is None
    assert flow.reviewers() == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("ci_failed", "checks_failed"),
        ("head_moved", "head_moved"),
        ("wrong_repository", "wrong_pr"),
        ("pr_closed", "pr_not_open"),
        ("review_off", "review_off"),
        ("no_pr", "no_pr_identity"),  # no PR to read is not an unread forge
    ],
)
def test_run_end_that_cannot_be_verified_names_one_reason_and_stays_claimed(
    api_client: TestClient,  # noqa: F811 - fixture
    change: str,
    reason: str,
) -> None:
    flow = Handoff(api_client)
    flow.start(opened=change != "no_pr")
    if change == "no_pr":
        pass
    elif change == "ci_failed":
        flow.forge.set_ci(HEAD_1, "failure")
    elif change == "head_moved":
        flow.forge.set_pr(PR_450_NUM, head_sha=HEAD_2, head_ref=flow.ref)
        flow.forge.set_ci(HEAD_2, "success")
    elif change == "wrong_repository":
        res = api_client.put(
            "/api/projects/demo",
            json={
                "name": "Demo",
                "description": "demo project",
                "repository_url": "https://github.com/other/elsewhere",
            },
        )
        assert res.status_code == 200, res.text
    elif change == "pr_closed":
        flow.forge.set_pr(
            PR_450_NUM, head_sha=HEAD_1, state="closed", head_ref=flow.ref
        )
    else:
        res = api_client.put(
            "/api/settings/review.independent",
            json={"value": {"mode": "off", "max_rounds": 3}},
        )
        assert res.status_code == 200, res.text
    flow.refuse(reason)
    (refused,) = flow.events(delivery_handoff.REFUSED_EVENT)
    assert refused["reason"] == reason
    flow.never_merged()


@pytest.mark.parametrize("forge_state", ["missing", "stale", "headless"])
def test_no_pr_identity_is_named_before_an_unread_forge(
    api_client: TestClient,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
    forge_state: str,
) -> None:
    """A task holding no structured PR identity refuses as no_pr_identity whatever the
    forge snapshot is: missing, stale or headless (never forge_unread)."""
    flow = Handoff(api_client)
    flow.start(opened=False)  # the PR exists on the forge, the task never reported it
    flow.forge.set_pr(PR_450_NUM, head_sha=HEAD_1, head_ref=flow.ref)
    real = delivery_handoff.forge_read

    async def read(*args: Any, **kwargs: Any) -> Any:
        seen = await real(*args, **kwargs)
        if forge_state == "missing" or seen is None or seen.delivery is None:
            return None
        if forge_state == "stale":
            old = seen.delivery.checked_at - timedelta(hours=1)
            return replace(seen, delivery=replace(seen.delivery, checked_at=old))
        return replace(seen, delivery=replace(seen.delivery, head=None))

    monkeypatch.setattr(delivery_handoff, "forge_read", read)
    flow.refuse("no_pr_identity")
    flow.never_merged()


@pytest.mark.parametrize(
    "change", ["auto_merge_off", "auto_merge_revoked", "deny_merge"]
)
def test_missing_revoked_or_denied_merge_blocks_once_and_never_merges(
    api_client: TestClient,  # noqa: F811 - fixture
    change: str,
) -> None:
    flow = Handoff(api_client)
    if change == "auto_merge_off":
        res = api_client.put("/api/settings/delivery.auto_merge", json={"value": False})
        assert res.status_code == 200, res.text
    flow.start(
        task_input={"delivery": {"deny_merge": True}}
        if change == "deny_merge"
        else None
    )
    flow.hand_off()
    flow.approve()
    if change == "auto_merge_revoked":
        res = api_client.put("/api/settings/delivery.auto_merge", json={"value": False})
        assert res.status_code == 200, res.text
    flow.never_merged()
    assert flow.task()["state"] == "in_review"
    (blocked,) = flow.events(merge_resume.BLOCKED_EVENT)
    assert blocked["reason"] == "merge_not_authorized"
    assert flow.settle() is False
    assert len(flow.events(merge_resume.BLOCKED_EVENT)) == 1  # one precise blocker


@pytest.mark.parametrize("change", ["ci_unknown", "required_skipped"])
def test_unknown_or_skipped_required_checks_never_resume_the_merge(
    api_client: TestClient,  # noqa: F811 - fixture
    change: str,
) -> None:
    flow = Handoff(api_client)
    flow.start()
    flow.hand_off()
    flow.approve()
    if change == "ci_unknown":
        flow.forge.set_ci(HEAD_1, "weird")
    else:
        flow.forge.check_runs[HEAD_1] = [
            {"name": "ci/required", "status": "completed", "conclusion": "skipped"}
        ]
        flow.forge.required = ["ci/test", "ci/required"]
    flow.never_merged()
    assert flow.task()["state"] == "in_review"


def test_open_review_findings_never_merge(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Handoff(api_client)
    flow.start()
    flow.hand_off()
    flow.request_changes()
    assert flow.task()["block_reason"] != "awaiting_forge"
    flow.never_merged()
