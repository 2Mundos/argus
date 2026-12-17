"""Finding verification state machine and refuted-finding release."""

from __future__ import annotations

import json
from typing import Any

import aiosqlite
from argus_core.decisions import (
    FINDINGS_REFUTED_GATE,
    REVIEW_OPTIONS,
    Audience,
    DecisionKind,
)
from argus_core.settings import IndependentReviewSetting
from argus_core.tasks import (
    Deliverable,
    ExecutorModel,
    HarnessModel,
    Review,
    TaskCreate,
    TaskResult,
    TaskState,
)

from argus_api import model_policy
from argus_api.db import Tx, ts
from argus_api.decisions import store as decisions
from argus_api.events import record
from argus_api.tasks import execution_routes as routes
from argus_api.tasks.independent_review._shared import (
    CODE_REVIEW_KIND,
    REFUTED_EVENT,
    VERIFICATION_KIND,
    VERIFIED_EVENT,
    VERIFY_REQUESTED_EVENT,
    VERIFY_SKIPPED_EVENT,
    _child_already_processed,
    _event_data,
    _result_data,
    _send_findings,
    _structured,
    responses_by_child,
    review_rounds,
)
from argus_api.tasks.independent_review.routing import (
    _PAIRED_GUIDANCE,
    _accounts,
    _paired_route,
    authors,
    executor_not_run,
    fixers,
    pick_reviewer,
    review_route,
    usable_providers,
)


async def _skip_verification(
    tx: Tx,
    parent_id: str,
    review_id: str,
    verifier_id: str | None,
    reason: str,
    actor: str,
) -> None:
    await record(
        tx,
        actor,
        "task",
        parent_id,
        VERIFY_SKIPPED_EVENT,
        {"review_child_id": review_id, "verifier_id": verifier_id, "reason": reason},
    )


async def spawn_verifier(
    tx: Tx,
    parent: aiosqlite.Row,
    review: aiosqlite.Row,
    findings: list[dict[str, Any]],
    review_input: dict[str, Any],
    *,
    setting: IndependentReviewSetting,
    policy: model_policy.Policy,
    actor: str,
) -> str | None:
    """Create the read-only `review_verification` child of a request_changes verdict
    (review finding verification spec 3.4); None, with a skipped event, when no
    verifier is eligible. Its model is neither an author's nor the reviewer's."""
    from argus_api.tasks import service as tasks_svc

    head_sha = review_input.get("head_sha")
    if not findings or not head_sha:
        await _skip_verification(
            tx, parent["id"], review["id"], None, "no_findings", actor
        )
        return None
    author_models, author_providers = await authors(tx.conn, parent["id"])
    fix_models, _ = await fixers(tx.conn, parent["id"])
    reviewer_models, _ = await authors(tx.conn, review["id"])
    excluded = author_models | fix_models | reviewer_models
    route = await review_route(
        tx.conn,
        tx.now,
        parent,
        mode=setting.mode,
        models=excluded,
        providers=author_providers,
        accounts=await _accounts(tx.conn, parent["id"]),
    )
    harness: HarnessModel | None = None
    executor: ExecutorModel | None = None
    if route is not None:
        alternatives, _ = route
        if not alternatives:
            await _skip_verification(
                tx, parent["id"], review["id"], None, "no_eligible_verifier", actor
            )
            return None
    else:
        harness, executor = pick_reviewer(
            policy,
            mode=setting.mode,
            author_models=excluded,
            author_providers=author_providers,
            usable=await usable_providers(tx.conn, ts(tx.now)),
        )
        if harness is None and executor is None:
            await _skip_verification(
                tx, parent["id"], review["id"], None, "no_eligible_verifier", actor
            )
            return None
    responses = await responses_by_child(tx.conn, parent["id"])
    disputes = []
    for f in findings:
        child_id, _, fid = str(f.get("repeat_of") or "").partition(":")
        earlier = responses.get(child_id, {}).get(fid)
        if earlier and earlier["status"] == "disputed":
            disputes.append(
                f"- `{f.get('id')}` repeats `{child_id}:{fid}`, which the implementer"
                f" disputed: {earlier['evidence']}"
            )
    # P1 findings with only `reading` evidence are checked first (spec 3.1).
    ordered = sorted(
        findings,
        key=lambda f: (
            not (
                f.get("priority") == "P1"
                and (f.get("evidence") or {}).get("kind") == "reading"
            )
        ),
    )
    body = TaskCreate(
        title=f"Verification of review findings of {parent['title']!r}"[:200],
        spec=(
            f"Verify the findings of independent review `{review['id']}` of task"
            f" `{parent['id']}` (head `{head_sha}`). You are read-only: change,"
            " commit and push nothing. Try to refute each finding: run its evidence,"
            " read the code, and say what you ran or read and what you saw. Check"
            " the findings in the order given.\n\nFinish with `COMPLETE:` and one JSON"
            " object as your final reply (there is no send_message tool):\n"
            '`COMPLETE: {"summary":"<one line>","data":{"verifications":'
            '[{"id":"f1","status":"confirmed","evidence":"<what you ran or read>"}]}}`\n'
            "`status` is `confirmed` (you could not refute it), `refuted` (it is"
            " wrong; the evidence shows why) or `unclear` (you could not decide)."
            " Return one entry per finding id.\n\nFindings:\n"
            + json.dumps(ordered, ensure_ascii=False, indent=1)
            + ("\n\nDisputes:\n" + "\n".join(disputes) if disputes else "")
            + (_PAIRED_GUIDANCE if _paired_route(route) else "")
        ),
        kind=VERIFICATION_KIND,
        project=parent["project"],
        parent_id=parent["id"],
        input={
            "review_child_id": review["id"],
            "pr": review_input.get("pr"),
            "head_sha": head_sha,
            "findings": ordered,
        },
        review=Review.NONE,
        harness_model=harness,
        executor_model=executor,
        required_capabilities=[],  # read-only: never repository:write
        deliverable=Deliverable.RESPONSE,
    )
    child = await tasks_svc.create_task(tx, body, actor)
    if route is not None:
        alternatives, review_route_ = route
        await tx.conn.execute(
            "UPDATE tasks SET execution_route = ? WHERE id = ?",
            (routes.explicit_route(alternatives, review_route_), child.id),
        )
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        VERIFY_REQUESTED_EVENT,
        {
            "review_child_id": review["id"],
            "verifier_id": child.id,
            "mode": setting.verify_findings,
        },
    )
    return child.id


async def _held_for(
    conn: aiosqlite.Connection, parent: aiosqlite.Row, review_id: str, verifier_id: str
) -> bool:
    """True while an `enforce` verdict still waits for this verifier."""
    if parent["state"] != TaskState.IN_REVIEW:
        return False
    mode = None
    for _, data in await _event_data(conn, parent["id"], VERIFY_REQUESTED_EVENT):
        if data.get("verifier_id") == verifier_id:
            mode = data.get("mode")
    if mode != "enforce":
        return False
    async with conn.execute(
        "SELECT id FROM tasks WHERE parent_id = ? AND kind = ? ORDER BY rowid DESC LIMIT 1",
        (parent["id"], CODE_REVIEW_KIND),
    ) as cur:
        latest = await cur.fetchone()
    return (
        latest is not None
        and latest["id"] == review_id
        and not await _child_already_processed(conn, parent["id"], review_id)
    )


async def _verifier_clean(
    conn: aiosqlite.Connection,
    parent: aiosqlite.Row,
    verifier: aiosqlite.Row,
    review_id: str,
) -> bool:
    """True when the verifier's runs prove it used neither an author's nor the
    reviewer's model."""
    models, _ = await authors(conn, verifier["id"])
    author_models, _ = await authors(conn, parent["id"])
    fix_models, _ = await fixers(conn, parent["id"])
    reviewer_models, _ = await authors(conn, review_id)
    return models.isdisjoint(author_models | fix_models | reviewer_models) and (
        bool(models) or not author_models
    )


async def _apply_verdict(
    tx: Tx,
    parent: aiosqlite.Row,
    review: aiosqlite.Row,
    findings: list[dict[str, Any]],
    actor: str,
    *,
    refuted: dict[str, str] | None = None,
    verifier_id: str | None = None,
) -> None:
    """Resolve a held `enforce` verdict: confirmed and unclear findings go to the
    implementer; when every finding is refuted a person decides (spec 3.4)."""
    rounds = await review_rounds(tx.conn, parent["id"])
    refuted = refuted or {}
    send = [f for f in findings if f.get("id") not in refuted]
    if send:
        await _send_findings(
            tx,
            parent,
            review,
            send,
            rounds,
            actor,
            refuted=[(f, refuted[f["id"]]) for f in findings if f.get("id") in refuted],
        )
        return
    both = "\n".join(
        f"- [{f.get('id')}] {f.get('priority', '?')} {f.get('title', '')}\n"
        f"  Reviewer ({(f.get('evidence') or {}).get('kind')}):"
        f" {(f.get('evidence') or {}).get('detail')}\n"
        f"  Verifier (refuted): {refuted[f['id']]}"
        for f in findings
    )
    await decisions.open_decision(
        tx,
        subject_type="task",
        subject_id=parent["id"],
        kind=DecisionKind.REVIEW,
        question=(
            f"The verifier refuted every finding of the independent review of"
            f" {parent['title']!r}. Reject sends the findings to the implementer"
            " anyway; accept_with_deviation waives the independent review; accept"
            f" needs an approval at this head.\n\n{both}"
        ),
        options=list(REVIEW_OPTIONS),
        audience=Audience.HUMAN,
        requested_by=actor,
        payload={
            "gate": FINDINGS_REFUTED_GATE,
            "review_child_id": review["id"],
            "verifier_id": verifier_id,
        },
    )
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        REFUTED_EVENT,
        {"child_id": review["id"], "verifier_id": verifier_id},
    )


async def _review_row(
    conn: aiosqlite.Connection, review_id: Any
) -> aiosqlite.Row | None:
    if not isinstance(review_id, str):
        return None
    async with conn.execute(
        "SELECT * FROM tasks WHERE id = ? AND kind = ?", (review_id, CODE_REVIEW_KIND)
    ) as cur:
        return await cur.fetchone()


async def on_verification_complete(
    tx: Tx, child: aiosqlite.Row, result: TaskResult, actor: str
) -> None:
    """The verifier answered: record each verdict on a finding (`observe` and `enforce`);
    in `enforce` also apply the held verdict. An unusable answer leaves the original
    verdict as it was and records why (spec 3.4)."""
    from argus_api.tasks import service as tasks_svc

    parent_id = child["parent_id"]
    inp = json.loads(child["input"] or "{}")
    review = await _review_row(tx.conn, inp.get("review_child_id"))
    if not parent_id or review is None:
        return
    parent = await tasks_svc._row(tx.conn, parent_id)
    if parent["state"] != TaskState.IN_REVIEW:
        return
    held = await _held_for(tx.conn, parent, review["id"], child["id"])
    findings = [f for f in inp.get("findings") or [] if isinstance(f, dict)]
    by_id = {f.get("id"): f for f in findings}
    answers: dict[str, dict[str, Any]] = {}
    for a in (result.data or {}).get("verifications") or []:
        if isinstance(a, dict) and a.get("id") in by_id and a["id"] not in answers:
            answers[a["id"]] = a
    reason = None
    if not answers:
        reason = "no_answer"
    elif not await _verifier_clean(tx.conn, parent, child, review["id"]):
        reason = "same_model"
    elif await executor_not_run(tx.conn, child):
        reason = "executor_not_run"
    if reason:
        await _skip_verification(
            tx, parent_id, review["id"], child["id"], reason, actor
        )
        if held:
            await _apply_verdict(
                tx, parent, review, _structured(_result_data(review["result"])), actor
            )
        return
    for f in findings:
        if f.get("id") in answers:
            await record(
                tx,
                actor,
                "task",
                parent_id,
                VERIFIED_EVENT,
                {
                    "review_child_id": review["id"],
                    "verifier_id": child["id"],
                    "id": f["id"],
                    "priority": f.get("priority"),
                    "status": answers[f["id"]]["status"],
                },
            )
    if held:
        await _apply_verdict(
            tx,
            parent,
            review,
            findings,
            actor,
            refuted={
                i: str(a["evidence"])
                for i, a in answers.items()
                if a["status"] == "refuted"
            },
            verifier_id=child["id"],
        )


async def on_verification_ended(tx: Tx, child: aiosqlite.Row, actor: str) -> None:
    """The verifier failed or was cancelled without an answer: the original verdict
    applies unchanged and the skip is recorded (spec 3.4)."""
    from argus_api.tasks import service as tasks_svc

    parent_id = child["parent_id"]
    inp = json.loads(child["input"] or "{}")
    review = await _review_row(tx.conn, inp.get("review_child_id"))
    if not parent_id or review is None:
        return
    parent = await tasks_svc._row(tx.conn, parent_id)
    if parent["state"] != TaskState.IN_REVIEW:
        return
    held = await _held_for(tx.conn, parent, review["id"], child["id"])
    await _skip_verification(
        tx, parent_id, review["id"], child["id"], "verifier_failed", actor
    )
    if held:
        await _apply_verdict(
            tx, parent, review, _structured(_result_data(review["result"])), actor
        )


async def release_refuted(
    tx: Tx, parent_id: str, review_child_id: str, actor: str
) -> None:
    """`reject` on a findings_refuted decision: the findings go to the implementer
    anyway (spec 3.4)."""
    from argus_api.tasks import service as tasks_svc

    parent = await tasks_svc._row(tx.conn, parent_id)
    review = await _review_row(tx.conn, review_child_id)
    if review is None or parent["state"] != TaskState.IN_REVIEW:
        return
    await _send_findings(
        tx,
        parent,
        review,
        _structured(_result_data(review["result"])),
        await review_rounds(tx.conn, parent_id),
        actor,
    )
