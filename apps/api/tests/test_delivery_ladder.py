"""End-to-end and negative regression harness for the delivery ladder
(docs/specs/task-delivery-process.spec.md 3.8).

One fake worker drives the real API; the dispatch outbox reconciles against the same
stateful fake forge, and every stage asserts the persisted process step. Everything is
offline and disposable: Argus never merges, the test plays the worker holding the
scoped merge authorization and flips the PR on the fake forge.
"""

from __future__ import annotations

from typing import Any

import pytest
from argus_api import main as _main  # noqa: F401 - loads packages in order
from argus_api.tasks import (
    delivery_dispatch,
    delivery_handoff,
    delivery_process,
    merge_resume,
    steward,
)
from argus_api.tasks import service as tasks_svc
from argus_core.delivery_dispatch import DispatchAction, HandoffPlan
from fastapi.testclient import TestClient
from test_delivery_handoff import Handoff
from test_execution_routes import fleet as _fleet_fixture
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

SATISFIED = {"done", "waived"}


class Ladder(Handoff):
    def start_as(self, deliverable: str, *, review: bool = True) -> None:
        """Like `start`, for any PR deliverable; `review=False` turns independent
        review off first."""
        if not review:
            self.put("review.independent", {"mode": "off", "max_rounds": 3})
        created = self.client.post(
            "/api/tasks",
            json={
                "title": "Ship feature",
                "project": "demo",
                "spec": "implement",
                "difficulty": "standard",
                "deliverable": deliverable,
                "review": "none",
                "required_capabilities": ["repository:write"],
            },
        )
        assert created.status_code == 201, created.text
        self.parent_id = created.json()["id"]
        self.ref = f"argus/task-{self.parent_id[:8]}"
        self.impl = _claim(self.client, self.headers)
        self.forge.set_pr(PR_450_NUM, head_sha=HEAD_1, head_ref=self.ref)
        self.forge.set_ci(HEAD_1, "success")
        for kind, data in (
            ("commit_created", {"branch": self.ref, "sha": HEAD_1}),
            ("pr_opened", {"number": PR_450_NUM, "url": PR_450_URL}),
        ):
            res = self.client.post(
                f"/api/tasks/{self.parent_id}/progress",
                json={"attempt": 1, "message": kind, "kind": kind, "data": data},
                headers=self.headers,
            )
            assert res.status_code == 200, res.text
        _record_model(
            self.client, self.headers, self.impl,
            engine="claude", provider="anthropic", model="claude-opus-5-5",
        )  # fmt: skip

    def bind(self) -> None:
        """The server records the PR with its exact head, as the dispatch requires."""
        res = self.client.post(
            f"/api/tasks/{self.parent_id}/reconcile-pr",
            json={
                "repository": "https://github.com/acme/widget",
                "number": PR_450_NUM,
                "head_sha": HEAD_1,
                "reason": "ladder harness",
            },
        )
        assert res.status_code == 200, res.text

    def put(self, key: str, value: Any) -> None:
        res = self.client.put(f"/api/settings/{key}", json={"value": value})
        assert res.status_code == 200, res.text

    def complete(self, attempt: int, summary: str = "done") -> Any:
        self.checker._cache.clear()
        return self.client.post(
            f"/api/tasks/{self.parent_id}/complete",
            json={"attempt": attempt, "result": {"summary": summary}},
            headers=self.headers,
        )

    def _call(self, fn: Any, *args: Any) -> Any:
        assert self.client.portal is not None
        return self.client.portal.call(fn, *args)

    def steps(self) -> dict[str, str]:
        """The persisted process, after a forge event refreshed it."""
        self.checker._cache.clear()
        self._call(delivery_process.refresh_task, self.db, self.checker, self.parent_id)
        res = self.client.get(f"/api/tasks/{self.parent_id}/process")
        assert res.status_code == 200, res.text
        return {s["kind"]: s["status"] for s in res.json()["steps"]}

    def reconcile(self) -> list[dict[str, Any]]:
        self.checker._cache.clear()
        res = self.client.post(
            f"/api/tasks/{self.parent_id}/reconcile-delivery-handoff"
        )
        assert res.status_code == 200, res.text
        return res.json()["outcomes"]

    def dispatches(self) -> list[tuple[str, str]]:
        async def rows() -> list[tuple[str, str]]:
            async with (
                self.db.read() as conn,
                conn.execute(
                    "SELECT action, state FROM task_delivery_dispatches"
                    " WHERE task_id = ? ORDER BY created_at, dedupe_key",
                    (self.parent_id,),
                ) as cur,
            ):
                return [(r[0], r[1]) for r in await cur.fetchall()]

        return self._call(rows)

    def enqueue_handoff(self) -> None:
        """The outbox row for the review handoff, as a run end enqueues it."""

        async def go() -> None:
            async with self.db.write() as tx:
                row = await tasks_svc.task_row(tx.conn, self.parent_id)
                plan = HandoffPlan(
                    action=DispatchAction.REVIEW_HANDOFF,
                    reason="independent_review_after_worker_run",
                    pr=PR_450_URL,
                    head_sha=HEAD_1,
                )
                assert await delivery_dispatch._enqueue(
                    tx, row, row["attempt"], plan, "ladder-harness"
                )

        self._call(go)

    def enqueue_merge(self) -> None:
        """The outbox row for the merge dispatch, as an approval enqueues it."""

        async def go() -> None:
            self.checker._cache.clear()
            async with self.db.read() as conn:
                task = await tasks_svc.get_task(conn, self.parent_id)
                seen = await delivery_process.read_forge(conn, self.checker, task)
            async with self.db.write() as tx:
                process = await delivery_process.refresh(tx, self.parent_id, seen)
                row = await tasks_svc.task_row(tx.conn, self.parent_id)
                assert await delivery_dispatch.plan_and_enqueue_approval(
                    tx, row, process, approved_pr=PR_450_URL, approved_head=HEAD_1
                )

        self._call(go)

    def reopen_dispatches(self) -> None:
        """A crash after the effect but before its ack: the row is pending again."""

        async def go() -> None:
            async with self.db.write() as tx:
                await tx.conn.execute(
                    "UPDATE task_delivery_dispatches SET state = 'pending'"
                    " WHERE task_id = ?",
                    (self.parent_id,),
                )

        self._call(go)

    def open_decisions(self) -> int:
        async def count() -> int:
            async with (
                self.db.read() as conn,
                conn.execute(
                    "SELECT COUNT(*) FROM decisions"
                    " WHERE subject_id = ? AND state = 'open'",
                    (self.parent_id,),
                ) as cur,
            ):
                return (await cur.fetchone())[0]

        return self._call(count)

    def forge_merge(self) -> None:
        self.forge.set_pr(PR_450_NUM, head_sha=HEAD_1, merged=True, head_ref=self.ref)
        self.checker._cache.clear()

    def resume_merge_attempt(self) -> dict[str, Any]:
        assert self.settle() is False
        assert self.task()["state"] == "ready"
        merge_attempt = _claim(self.client, self.headers)
        assert merge_attempt["id"] == self.parent_id and merge_attempt["attempt"] == 2
        return merge_attempt


def test_pr_merged_ladder_persists_each_step_from_worker_to_forge_merge(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Ladder(api_client)
    flow.start()
    assert flow.steps() == {
        "branch": "done", "pr_open": "done", "ci": "done",
        "completion": "pending", "code_review": "pending",
        "forge_review": "skipped", "merge": "pending", "acceptance": "skipped",
    }  # fmt: skip

    flow.hand_off()
    steps = flow.steps()
    assert steps["completion"] == "done" and steps["code_review"] == "waiting"
    assert steps["merge"] not in SATISFIED
    # The run end is also the durable dispatch; replaying it spawns nothing more.
    flow.reconcile()
    flow.reconcile()
    assert flow.reviewers() == 1

    flow.approve()
    steps = flow.steps()
    assert steps["code_review"] == "done" and steps["merge"] == "pending"
    assert flow.forge.prs[PR_450_NUM]["merged"] is False

    flow.resume_merge_attempt()
    assert flow.steps()["completion"] == "pending"
    flow.forge_merge()
    steps = flow.steps()
    assert steps["merge"] == "done" and steps["pr_open"] == "done"
    assert flow.complete(2, "merged").status_code == 200
    assert flow.task()["state"] == "succeeded"
    assert set(flow.steps().values()) <= SATISFIED | {"skipped"}
    assert flow.reviewers() == 1
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == 1


@pytest.mark.parametrize("deliverable", ["pr_open", "pr_green"])
def test_pr_open_and_pr_green_complete_without_a_merge_step(
    api_client: TestClient,  # noqa: F811 - fixture
    deliverable: str,
) -> None:
    flow = Ladder(api_client)
    flow.start_as(deliverable, review=False)  # review skipped
    steps = flow.steps()
    assert steps["merge"] == "skipped" and steps["code_review"] == "skipped"
    assert steps["pr_open"] == "done"
    assert steps["ci"] == ("done" if deliverable == "pr_green" else "skipped")
    assert flow.complete(1).status_code == 200
    assert flow.task()["state"] == "succeeded"
    assert flow.reviewers() == 0
    assert flow.forge.prs[PR_450_NUM]["merged"] is False
    assert flow.settle() is False
    assert flow.events(merge_resume.RESUMED_EVENT) == []


def test_pr_green_with_red_checks_never_succeeds(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Ladder(api_client)
    flow.start_as("pr_green", review=False)
    flow.forge.set_ci(HEAD_1, "failure")
    assert flow.steps()["ci"] == "failed"
    flow.complete(1)
    assert flow.task()["state"] != "succeeded"


@pytest.mark.parametrize(
    "review", [True, False], ids=["review_required", "review_skipped"]
)
def test_pr_merged_without_auto_merge_never_merges(
    api_client: TestClient,  # noqa: F811 - fixture
    review: bool,
) -> None:
    flow = Ladder(api_client)
    flow.put("delivery.auto_merge", False)
    flow.start_as("pr_merged", review=review)
    assert flow.steps()["merge"] not in SATISFIED
    if review:
        flow.hand_off()
        flow.approve()
    else:
        assert flow.run_ended().json()["refusal"] == "review_off"
    assert flow.settle() is False
    assert flow.steps()["merge"] not in SATISFIED
    assert flow.task()["state"] != "succeeded"
    assert flow.events(merge_resume.RESUMED_EVENT) == []
    assert "argus-task merge" not in flow.task()["spec"]
    assert flow.forge.prs[PR_450_NUM]["merged"] is False


@pytest.mark.parametrize(
    "change",
    [
        "ci_red",
        "ci_unknown",
        "required_skipped",
        "head_moved",
        "wrong_repository",
        "open_findings",
        "revoked_authorization",
        "no_merge",
    ],
)
def test_negative_cases_fail_closed_on_the_persisted_process(
    api_client: TestClient,  # noqa: F811 - fixture
    change: str,
) -> None:
    flow = Ladder(api_client)
    flow.start(
        task_input={"delivery": {"deny_merge": True}} if change == "no_merge" else None
    )
    flow.hand_off()
    if change == "open_findings":
        flow.request_changes()
    else:
        flow.approve()
    if change == "ci_red":
        flow.forge.set_ci(HEAD_1, "failure")
    elif change == "ci_unknown":
        flow.forge.set_ci(HEAD_1, "weird")
    elif change == "required_skipped":
        flow.forge.check_runs[HEAD_1] = [
            {"name": "ci/required", "status": "completed", "conclusion": "skipped"}
        ]
        flow.forge.required = ["ci/test", "ci/required"]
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
    elif change == "revoked_authorization":
        flow.put("delivery.auto_merge", False)
    flow.never_merged()
    flow.reconcile()
    flow.never_merged()
    # Findings send the work back to the worker; every other case holds in review.
    assert flow.task()["state"] == (
        "ready" if change == "open_findings" else "in_review"
    )
    assert flow.steps()["merge"] not in SATISFIED
    assert flow.forge.prs[PR_450_NUM]["merged"] is False


def test_late_and_cross_attempt_completion_leave_one_review_and_one_merge(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Ladder(api_client)
    flow.start()
    flow.hand_off()
    flow.approve()
    flow.resume_merge_attempt()
    # Attempt 1 reports late, after attempt 2 holds the claim: refused, nothing changes.
    late = flow.complete(1)
    assert late.status_code == 409, late.text
    assert flow.run_ended(1).status_code == 409
    assert flow.task()["state"] == "claimed" and flow.task()["attempt"] == 2
    flow.forge_merge()
    assert flow.complete(2, "merged").status_code == 200
    assert flow.task()["state"] == "succeeded"
    # Duplicate and cross-attempt completions after settlement change nothing.
    for attempt in (1, 2):
        assert flow.complete(attempt).status_code == 409
    assert flow.run_ended(2).status_code == 409
    assert flow.settle() is False
    flow.reconcile()
    assert flow.task()["state"] == "succeeded"
    assert flow.reviewers() == 1
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == 1
    assert len(flow.events(delivery_handoff.RUN_ENDED_EVENT)) == 1


def test_crash_between_dispatch_and_ack_repeats_no_review_or_merge(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Ladder(api_client)
    flow.start()
    flow.bind()
    assert flow.complete(1, "ready").status_code == 200
    assert flow.reviewers() == 1  # the run end already spawned the reviewer
    flow.reconcile()
    assert flow.reviewers() == 1
    assert flow.dispatches() == [("review_handoff", "done")]
    # The effect committed but its ack was lost: the row reads pending after a restart.
    flow.reopen_dispatches()
    flow.reconcile()
    flow.reconcile()
    assert flow.reviewers() == 1
    assert flow.dispatches() == [("review_handoff", "done")]

    flow.rev = _claim(api_client, flow.headers)
    flow.approve()
    flow.resume_merge_attempt()
    flow.reopen_dispatches()
    flow.reconcile()
    assert flow.settle() is False
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == 1
    flow.forge_merge()
    assert flow.complete(2, "merged").status_code == 200
    flow.reopen_dispatches()
    flow.reconcile()
    assert flow.task()["state"] == "succeeded"
    assert flow.reviewers() == 1
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == 1


def test_repeated_noncompliant_runs_stay_bounded(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Ladder(api_client)
    flow.start()
    flow.forge.set_ci(HEAD_1, "failure")
    for _ in range(5):
        res = flow.run_ended()
        assert res.status_code == 200 and res.json()["handed_off"] is False
    assert flow.task()["state"] == "claimed"
    assert flow.reviewers() == 0
    assert (
        len(flow.events(delivery_handoff.REFUSED_EVENT)) == 5
    )  # one reason per run end
    assert flow.open_decisions() == 0
    flow.never_merged()


def test_repeated_dispatch_failure_ends_in_one_blocker_and_no_effect(
    api_client: TestClient,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flow = Ladder(api_client)
    flow.start()
    flow.bind()
    assert flow.complete(1, "ready").status_code == 200
    # The run end enqueued the handoff; the forge is down for every reconcile.

    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("forge down")

    monkeypatch.setattr(delivery_dispatch, "reconcile_task", down)
    for _ in range(delivery_dispatch.MAX_TRIES + 3):
        flow._call(delivery_dispatch.sweep, flow.db, flow.checker)
    assert flow.dispatches() == [("review_handoff", "failed")]
    assert flow.open_decisions() == 1  # one blocker, not one per sweep
    assert flow.reviewers() == 1
    assert flow.settle() is False
    assert flow.events(merge_resume.RESUMED_EVENT) == []
    assert flow.forge.prs[PR_450_NUM]["merged"] is False


def test_approval_reaches_the_merge_decision_once_through_the_dispatcher(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Ladder(api_client)
    flow.start()
    flow.hand_off()
    flow.approve()
    flow.enqueue_merge()
    # The dispatcher and the settle sweep both run for the same approval.
    assert [o.get("done") for o in flow.reconcile()] == ["merge_dispatch"]
    assert flow.settle() is False
    assert flow.reconcile() == []
    assert flow.task()["state"] == "ready"
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == 1
    assert flow.dispatches() == [("merge_dispatch", "done")]
    assert flow.events(merge_resume.BLOCKED_EVENT) == []


def test_sweep_first_then_dispatcher_does_not_decide_the_merge_twice(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = Ladder(api_client)
    flow.start()
    flow.hand_off()
    flow.approve()
    flow.enqueue_merge()
    assert flow.settle() is False
    assert flow.task()["state"] == "ready"
    assert flow.reconcile()[0].get("skipped") == "task_not_in_review"
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == 1


@pytest.mark.parametrize("forge_merged", [False, True])
def test_approval_and_forge_observed_merge_settle_through_one_entry_point(
    api_client: TestClient,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
    forge_merged: bool,
) -> None:
    entered: list[bool] = []
    real = delivery_dispatch.settle_after_approval

    async def spy(*args: Any, **kwargs: Any) -> bool:
        entered.append(True)
        return await real(*args, **kwargs)

    monkeypatch.setattr(delivery_dispatch, "settle_after_approval", spy)
    flow = Ladder(api_client)
    flow.start()
    flow.hand_off()
    flow.approve()
    if forge_merged:
        flow.forge_merge()  # the forge shows the approved head merged
    assert flow.settle() is forge_merged
    assert entered == [True]
    assert flow.task()["state"] == ("succeeded" if forge_merged else "ready")
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == (0 if forge_merged else 1)


def _approved_and_enqueued(api_client: TestClient) -> Ladder:  # noqa: F811 - fixture
    flow = Ladder(api_client)
    flow.start()
    flow.hand_off()
    flow.approve()
    flow.enqueue_merge()
    return flow


def _dispatched(flow: Ladder) -> list[dict[str, Any]]:
    return flow.events(delivery_dispatch.DISPATCHED_EVENT)


def test_dispatcher_first_requeue_is_acknowledged_through_settlement(
    api_client: TestClient,  # noqa: F811 - fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered: list[delivery_dispatch.Settlement] = []
    real = delivery_dispatch.settle_after_approval

    async def spy(*args: Any, **kwargs: Any) -> delivery_dispatch.Settlement:
        entered.append(await real(*args, **kwargs))
        return entered[-1]

    monkeypatch.setattr(delivery_dispatch, "settle_after_approval", spy)
    flow = _approved_and_enqueued(api_client)
    assert [o.get("done") for o in flow.reconcile()] == ["merge_dispatch"]
    assert entered == [delivery_dispatch.Settlement.HANDED_OVER]
    assert flow.dispatches() == [("merge_dispatch", "done")]
    assert flow.task()["state"] == "ready"
    assert len(flow.events(merge_resume.RESUMED_EVENT)) == 1
    assert len(_dispatched(flow)) == 1


def test_dispatcher_first_already_merged_pr_is_settled_not_left_waiting(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = _approved_and_enqueued(api_client)
    flow.forge_merge()  # merged on the forge before the dispatcher ran
    assert [o.get("done") for o in flow.reconcile()] == ["merge_dispatch"]
    assert flow.task()["state"] == "succeeded"
    assert flow.dispatches() == [("merge_dispatch", "done")]
    assert flow.events(merge_resume.RESUMED_EVENT) == []
    assert flow.settle() is False  # nothing left for the sweep to accept again
    assert flow.reconcile() == []
    assert len(_dispatched(flow)) == 1


@pytest.mark.parametrize("change", ["pr_closed", "ci_failed"])
def test_dispatcher_first_closed_or_broken_pr_reaches_the_steward(
    api_client: TestClient,  # noqa: F811 - fixture
    change: str,
) -> None:
    flow = _approved_and_enqueued(api_client)
    if change == "pr_closed":
        flow.forge.set_pr(
            PR_450_NUM, head_sha=HEAD_1, state="closed", head_ref=flow.ref
        )
    else:
        flow.forge.set_ci(HEAD_1, "failure")
    flow.checker._cache.clear()
    assert [o.get("done") for o in flow.reconcile()] == ["merge_dispatch"]
    stewarded = flow.events(steward.STOPPED_EVENT) + flow.events(
        steward.REQUESTED_EVENT
    )
    assert len(stewarded) == 1
    assert flow.events(merge_resume.RESUMED_EVENT) == []
    assert flow.task()["state"] != "succeeded"
    assert flow.dispatches() == [("merge_dispatch", "done")]
    # The sweep then reads the same approval: no second repair, decision or dispatch.
    assert flow.settle() is False
    assert flow.reconcile() == []
    assert (
        len(flow.events(steward.STOPPED_EVENT) + flow.events(steward.REQUESTED_EVENT))
        == 1
    )
    assert flow.open_decisions() <= 1
    assert len(_dispatched(flow)) == 1


def test_dispatcher_first_unready_pr_is_not_acknowledged(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = _approved_and_enqueued(api_client)
    flow.forge.set_ci(HEAD_1, "pending")
    flow.checker._cache.clear()
    assert flow.reconcile()[0].get("done") is None
    assert flow.dispatches() == [("merge_dispatch", "pending")]
    assert _dispatched(flow) == []
    assert flow.events(merge_resume.RESUMED_EVENT) == []


def test_dispatcher_refuses_a_moved_head_without_settling(
    api_client: TestClient,  # noqa: F811 - fixture
) -> None:
    flow = _approved_and_enqueued(api_client)
    flow.forge.set_pr(PR_450_NUM, head_sha=HEAD_2, head_ref=flow.ref)
    flow.forge.set_ci(HEAD_2, "success")
    flow.checker._cache.clear()
    assert flow.reconcile()[0].get("done") is None
    assert flow.events(merge_resume.RESUMED_EVENT) == []
    assert flow.task()["state"] != "succeeded"
