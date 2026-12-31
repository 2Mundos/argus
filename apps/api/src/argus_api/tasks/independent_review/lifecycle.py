"""Reviewer spawning, parent completion, retries, escalation, and waivers."""

from __future__ import annotations

import json
from typing import Any

import aiosqlite
from argus_core.decisions import (
    GATE_DISABLED_GATE,
    NO_REVIEWER_GATE,
    REVIEW_FAILED_GATE,
    REVIEW_FAILED_OPTIONS,
    REVIEWER_FAILED_GATE,
    ROUNDS_EXHAUSTED_GATE,
    Audience,
    Decision,
    DecisionKind,
)
from argus_core.quota import failure_class, sanitize_notice
from argus_core.settings import IndependentReviewSetting
from argus_core.tasks import (
    Action,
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
from argus_api.tasks import deliverable, review_policy
from argus_api.tasks import execution_routes as routes
from argus_api.tasks.independent_review._shared import (
    _GATE_BLOCKS,
    AWAITING_FORGE,
    CHILD_FAILED_EVENT,
    CODE_REVIEW_KIND,
    FINDING_SHAPE,
    NO_INDEPENDENT_REVIEWER,
    RETRY_EVENT,
    REVIEW_FAILED,
    _block,
    _child_facts,
    _current_target,
    _forge_head,
    _gate_events,
    _load_settings,
    _manual_unless_escalating,
    _no_head,
    _prior_rounds_text,
    _same_pr,
    _same_sha,
    clear_gate_block,
    delivery_branch,
    failed_reviewers,
    has_code_delivery,
    open_manual_review,
)
from argus_api.tasks.independent_review.routing import (
    _PAIRED_GUIDANCE,
    _accounts,
    _paired_route,
    authors,
    fixers,
    pick_reviewer,
    review_route,
    usable_providers,
)
from argus_api.tasks.independent_review.settlement import (
    _after_approval,
    reviewed_approval_of,
    settle_or_wait,
)


async def _policy_skip(
    tx: Tx,
    parent: aiosqlite.Row,
    active_children: list[aiosqlite.Row],
    tier: review_policy.Decision,
    pr: str | None,
    sha: str,
    forge: deliverable.ForgeRead | None,
    actor: str,
) -> None:
    """Enforced `skip`: no reviewer for this head. Older active reviewers are
    superseded, and the skip stands as the approval of exactly this (pr, head)."""
    from argus_api.tasks import manage

    for stale in active_children:
        await manage.cancel(tx, stale["id"], actor)
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        review_policy.SKIPPED_EVENT,
        {"pr": pr, "head_sha": sha, "rules": tier.rules},
    )
    from argus_api.tasks import service as tasks_svc

    await _after_approval(
        tx, await tasks_svc._row(tx.conn, parent["id"]), forge, sha, pr, actor
    )


async def spawn_reviewer(
    tx: Tx,
    parent: aiosqlite.Row,
    *,
    pr: str | None,
    head_sha: str | None,
    setting: IndependentReviewSetting,
    policy: model_policy.Policy,
    actor: str,
    exclude_models: set[str] | None = None,
    exclude_accounts: set[str] | None = None,
    exclude_alternatives: set[str] | None = None,
    none_eligible: str = NO_INDEPENDENT_REVIEWER,
    replace_child_id: str | None = None,
    forge: deliverable.ForgeRead | None = None,
) -> str | None:
    """Create a code_review child, or set block_reason when none is eligible
    (`none_eligible`: the reason when no alternative remains).

    With `review.policy` enforced, a head the policy sorts as `skip` gets no reviewer:
    its `review.policy_skipped` stands as the approval of that head. `forge` carries
    the changed paths read before the write; without them the tier is the default.

    Idempotent for an already-active reviewer targeting the same (pr, head_sha).
    Supersedes and cancels any older active reviewer targeting a stale PR or head.
    Returns the child task id, or None when blocked for want of a reviewer.
    """
    from argus_api.tasks import manage
    from argus_api.tasks import service as tasks_svc

    if head_sha is None:
        # The reviewer's input must name the commit it reviews; without one the
        # parent waits on one operator decision rather than inventing a head.
        await _no_head(tx, parent, pr, actor)
        return None
    sha = head_sha.lower()
    async with tx.conn.execute(
        "SELECT id, input FROM tasks WHERE parent_id = ? AND kind = ?"
        " AND state NOT IN (?, ?, ?) ORDER BY rowid DESC",
        (
            parent["id"],
            CODE_REVIEW_KIND,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        ),
    ) as cur:
        active_children = [
            r for r in await cur.fetchall() if r["id"] != replace_child_id
        ]
    for active in active_children:
        ainp = json.loads(active["input"] or "{}")
        same_head = _same_sha(ainp.get("head_sha"), sha)
        same_pr = (
            True if (not pr and not ainp.get("pr")) else _same_pr(ainp.get("pr"), pr)
        )
        if same_head and same_pr:
            return str(active["id"])
    tier = await review_policy.decide(
        tx, parent, pr=pr, head=sha, forge=forge, actor=actor
    )
    if tier is not None and tier.skip:
        await _policy_skip(tx, parent, active_children, tier, pr, sha, forge, actor)
        return None
    # A permitted person may already have reviewed the delivered PR. Only the
    # queue can use this approval and it will read it again before merging.
    from argus_api.merge_queue_land import can_take_approval

    seen = forge.delivery if forge else None
    if (
        seen
        and seen.head
        and seen.review
        and seen.review.approved_by
        and _same_pr(pr, seen.pr)
        and _same_sha(sha, seen.head.sha)
        and not (tier and tier.mode == "enforce" and tier.tier == "human")
        and await can_take_approval(tx, parent, seen)
        and not await decisions.open_ids(tx.conn, "task", parent["id"])
    ):
        await settle_or_wait(tx, parent, forge, sha, actor, reviewed_pr=pr)
        return None
    author_models, author_providers = await authors(tx.conn, parent["id"])
    fix_models, _ = await fixers(tx.conn, parent["id"])
    author_models |= fix_models
    route = await review_route(
        tx.conn,
        tx.now,
        parent,
        mode=setting.mode,
        models=author_models | (exclude_models or set()),
        providers=author_providers,
        accounts=await _accounts(tx.conn, parent["id"]) | (exclude_accounts or set()),
        exclude_alternatives=exclude_alternatives or set(),
        exclude_accounts=exclude_accounts or set(),
    )
    harness: HarnessModel | None = None
    executor: ExecutorModel | None = None
    if route is not None:
        alternatives, review = route
        if not alternatives:
            # Never fall back to an author: the operator decides from the inbox.
            skipped = [s.model_dump(exclude_none=True) for s in review.skipped]
            await _block(tx, parent, none_eligible, actor, skipped=skipped)
            await _manual_unless_escalating(tx, parent, none_eligible, actor, skipped)
            return None
    else:
        usable = await usable_providers(tx.conn, ts(tx.now))
        harness, executor = pick_reviewer(
            policy,
            mode=setting.mode,
            author_models=author_models,
            author_providers=author_providers,
            usable=usable,
            exclude_models=exclude_models,
        )
        if harness is None and executor is None:
            await _block(tx, parent, none_eligible, actor)
            await _manual_unless_escalating(tx, parent, none_eligible, actor)
            return None
    # Clear a prior gate block if we found a reviewer this time.
    if parent["block_reason"] in _GATE_BLOCKS:
        await tx.conn.execute(
            "UPDATE tasks SET block_reason = NULL WHERE id = ?", (parent["id"],)
        )
    title = f"Independent review of {parent['title']!r}"
    # A branch held without a PR (`review.before_pr`) is reviewed on the branch itself.
    branch = None if pr else delivery_branch(parent)
    body = TaskCreate(
        title=title[:200],
        spec=(
            f"Review the code delivered by task `{parent['id']}`"
            f" (head `{sha}`"
            + (f" on branch `{branch}`, which has no PR yet" if branch else "")
            + ").\n\n"
            "Finish with `COMPLETE:` and one JSON object as your final reply (there is"
            " no send_message tool), in exactly this shape:\n"
            '`COMPLETE: {"summary":"<one line>","data":{"verdict":"approve",'
            '"findings":[<finding objects>],"head_sha":"<the full sha you reviewed>"}}`\n'
            "`verdict` is `approve`, `request_changes` or `fixed`. `data` takes only"
            " verdict, findings, head_sha, fixed_head_sha and tests; do not put them at"
            " the top level.\n\n"
            "If you find actionable problems you can safely fix, fix them on the PR's"
            " own branch: add tests, run the gates, and push one normal new commit"
            " (fast-forward only; never force-push, never rewrite history, never"
            " touch another branch or merge). Push with `argus-task deliver --undo-note"
            ' "<what you fixed>"` so the PR records how to undo it. Then finish with'
            " verdict `fixed`,"
            " `head_sha` the head you reviewed, `fixed_head_sha` the full new head,"
            " `findings` what you fixed and `tests` what you ran. You cannot approve"
            " your own fix: Argus schedules a fresh review of the new head with"
            " another model. If you cannot fix safely, return `request_changes` and"
            " change nothing. With no findings, return `approve` and change nothing."
            f"\n\n{FINDING_SHAPE} When findings may be checked by a verifier, P1"
            " findings with only `reading` evidence are checked first: run a test or"
            " reproduce the problem whenever you can."
            + await _prior_rounds_text(tx.conn, parent["id"])
            + (_PAIRED_GUIDANCE if _paired_route(route) else "")
        ),
        kind=CODE_REVIEW_KIND,
        project=parent["project"],
        parent_id=parent["id"],
        input={
            "task_id": parent["id"],
            "pr": pr,
            "head_sha": sha,
            **({"branch": branch} if branch else {}),
            # Scoped write: push to this PR's branch, fast-forward only, no merge.
            "fix": {"pr": pr, "base_head_sha": sha, "force_push": False},
        },
        review=Review.NONE,
        harness_model=harness,
        executor_model=executor,
        # Fixed shape: the reviewer may push a fix to the PR branch and nothing else
        # (no merge grant: the deliverable is a response, `allow_merge` is not set).
        required_capabilities=["repository:write"],
        deliverable=Deliverable.RESPONSE,
    )
    child = await tasks_svc.create_task(tx, body, actor)
    if route is not None:
        await tx.conn.execute(
            "UPDATE tasks SET execution_route = ? WHERE id = ?",
            (routes.explicit_route(alternatives, review), child.id),
        )
        await record(
            tx,
            actor,
            "task",
            parent["id"],
            "review.independent_selected",
            {
                "child_id": child.id,
                "selected": review.selected,
                "fallbacks": [a.id for a in alternatives[1:]],
                "skipped": [s.model_dump(exclude_none=True) for s in review.skipped],
                "chain_source": review.chain_source,
                "difficulty": review.difficulty,
            },
        )
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        "review.independent_requested",
        {
            "child_id": child.id,
            "pr": pr,
            "head_sha": sha,
            "harness_model": harness.model_dump() if harness else None,
            "executor_model": executor.model_dump() if executor else None,
            "mode": setting.mode,
        },
    )
    # Cancel any stale active reviewers for older PRs/heads after the new child exists
    # so `on_review_child_ended` recognizes them as superseded and ignores them.
    for stale in active_children:
        await manage.cancel(tx, stale["id"], actor)
    return child.id


async def on_parent_complete(
    tx: Tx,
    row: aiosqlite.Row,
    result: TaskResult,
    *,
    setting: IndependentReviewSetting,
    policy: model_policy.Policy,
    actor: str,
    forge: deliverable.ForgeRead | None = None,
) -> bool:
    """If the gate applies, move the parent to in_review and spawn a reviewer.

    Returns True when the independent-review path handled completion (caller must
    not run the normal COMPLETE transition). Returns False when the gate is off
    or the task delivers no code (and a skip event may have been recorded).

    A PR that is already merged is reviewed too, at the head that merged: the review
    is never skipped for it, so the parent always gets a reviewer or a decision.
    """
    from argus_api.tasks import service as tasks_svc

    if setting.mode == "off" or row["kind"] == CODE_REVIEW_KIND:
        return False
    # An accepted no-op delivered nothing: a PR or commit its text cites is not its own.
    refs = (
        None
        if deliverable.claims_noop(row, result)
        else await has_code_delivery(tx.conn, row, result, forge)
    )
    if refs is None:
        await record(
            tx,
            actor,
            "task",
            row["id"],
            "review.independent_skipped",
            {"reason": "no_delivery"},
        )
        return False
    pr, head_sha = refs
    from argus_api import merge_queue_land
    from argus_api.tasks import delivery_dispatch, merge_resume, steward

    approved_pr, approved_head = await reviewed_approval_of(tx.conn, row["id"])
    if (
        approved_head
        and _same_pr(approved_pr, pr)
        and _same_sha(approved_head, head_sha)
        and await merge_resume.resumed_for_approval(tx.conn, row["id"], pr, head_sha)
    ):
        # The merge attempt of an approved head ended: never review the same head
        # again; the forge's word settles it (pre-merge review spec 3.6).
        await tasks_svc._apply(
            tx,
            row,
            Action.COMPLETE,
            actor,
            set_={"result": result.model_dump_json(exclude_none=True)},
            review=Review.ORCHESTRATOR,
            open_review_decision=False,
        )
        parent = await tasks_svc._row(tx.conn, row["id"])
        if not await settle_or_wait(tx, parent, forge, head_sha, actor, reviewed_pr=pr):
            parent = await tasks_svc._row(tx.conn, row["id"])
            if not await steward.step(tx, parent, forge, pr, head_sha, actor):
                # Landing may have been turned on under the attempt, which could then
                # not merge: the queue takes it, else someone decides.
                queued = await delivery_dispatch.dispatch_merge(
                    tx, parent, forge, pr, head_sha, actor
                ) and await merge_queue_land.has_request(tx.conn, row["id"])
                if not queued:
                    await merge_resume.open_unmerged_decision(tx, parent, forge, actor)
        return True
    # A steward repair that moved the head: note it, then review the new head below.
    await steward.record_pushed(tx, row["id"], pr, head_sha, actor)
    # Persist the result, then force in_review without opening a human decision yet.
    await tasks_svc._apply(
        tx,
        row,
        Action.COMPLETE,
        actor,
        set_={"result": result.model_dump_json(exclude_none=True)},
        review=Review.ORCHESTRATOR,  # force in_review even when review=none
        open_review_decision=False,
    )
    # Re-read after transition.
    from argus_api.tasks import independent_review

    parent = await tasks_svc._row(tx.conn, row["id"])
    await independent_review.spawn_reviewer(
        tx,
        parent,
        pr=pr,
        head_sha=head_sha,
        setting=setting,
        policy=policy,
        actor=actor,
        forge=forge,
    )
    return True


async def _escalate(
    tx: Tx,
    parent: aiosqlite.Row,
    attempts: list[dict[str, Any]],
    actor: str,
    *,
    blocked: bool,
) -> None:
    """Block the parent as `review_failed` and leave exactly one operator decision.
    `blocked` is true when the selector already set the block."""
    failed = [
        {k: v for k, v in a.items() if k in ("child_id", "state", "error_class")}
        | {"alternative": a.get("alternative")}
        for a in attempts
    ]
    if not blocked:
        await _block(tx, parent, REVIEW_FAILED, actor, failed=failed)
    if await decisions.open_ids(tx.conn, "task", parent["id"], (DecisionKind.REVIEW,)):
        return
    await decisions.open_decision(
        tx,
        subject_type="task",
        subject_id=parent["id"],
        kind=DecisionKind.REVIEW,
        question=(
            f"No independent reviewer delivered a verdict for {parent['title']!r}"
            f" ({len(attempts)} reviewer attempt(s) failed). Retry the reviewer,"
            " approve without independent review, or cancel?"
        ),
        options=list(REVIEW_FAILED_OPTIONS),
        audience=Audience.HUMAN,
        requested_by=actor,
        payload={"gate": REVIEW_FAILED_GATE, "failed": failed},
    )


async def on_review_child_ended(
    tx: Tx, child: aiosqlite.Row, state: TaskState, actor: str
) -> None:
    """A `code_review` child reached `failed` or `cancelled` without a verdict.

    Records `review.independent_child_failed` on the parent, then selects again with
    the child's route and account excluded, until `max_reviewer_failures` is spent or
    no alternative remains; then the parent is blocked `review_failed` and an operator
    decides. Idempotent per child; a child that is not the parent's latest is ignored.
    """
    from argus_api.tasks import service as tasks_svc

    parent_id = child["parent_id"]
    if not parent_id or child["kind"] != CODE_REVIEW_KIND:
        return
    parent = await tasks_svc._row(tx.conn, parent_id)
    if parent["state"] != TaskState.IN_REVIEW:
        return
    async with tx.conn.execute(
        "SELECT id FROM tasks WHERE parent_id = ? AND kind = ?"
        " ORDER BY rowid DESC LIMIT 1",
        (parent_id, CODE_REVIEW_KIND),
    ) as cur:
        latest = await cur.fetchone()
    if latest is None or latest["id"] != child["id"]:
        return
    if any(
        json.loads(r["data"]).get("child_id") == child["id"]
        for r in await _gate_events(tx.conn, parent_id)
        if r["kind"] == CHILD_FAILED_EVENT
    ):
        return
    error = sanitize_notice(child["error"]) if child["error"] else None
    attempt = {
        "child_id": child["id"],
        "state": str(state),
        "error_class": failure_class(child["error"], child["block_reason"] or "")
        if child["error"]
        else None,
        "error": error,
    } | await _child_facts(tx.conn, child)
    await record(tx, actor, "task", parent_id, CHILD_FAILED_EVENT, attempt)
    attempts = await failed_reviewers(tx.conn, parent_id)
    setting, policy = await _load_settings(tx.conn, parent["project"])
    if setting.mode == "off":
        await open_manual_review(tx, parent, GATE_DISABLED_GATE, actor)
        return
    if len(attempts) > setting.max_reviewer_failures:
        await _escalate(tx, parent, attempts, actor, blocked=False)
        return
    child_input = json.loads(child["input"] or "{}")
    target_pr, target_sha = await _current_target(tx.conn, parent, child_input)
    from argus_api.tasks import independent_review

    spawned = await independent_review.spawn_reviewer(
        tx,
        parent,
        pr=target_pr,
        head_sha=target_sha,
        setting=setting,
        policy=policy,
        actor=actor,
        exclude_models={a["model"] for a in attempts if a.get("model")},
        exclude_accounts={a["account"] for a in attempts if a.get("account")},
        exclude_alternatives={
            a["alternative"] for a in attempts if a.get("alternative")
        },
        none_eligible=REVIEW_FAILED,
    )
    if spawned is None:
        await _escalate(
            tx,
            await tasks_svc._row(tx.conn, parent_id),
            attempts,
            actor,
            blocked=True,
        )


async def retry_reviewer(
    tx: Tx,
    parent_id: str,
    actor: str,
    forge: deliverable.ForgeRead | None = None,
) -> str | None:
    """The operator's `retry_reviewer`: select again with the failures forgotten
    (authors stay excluded). A head the last reviewer never got (or when no prior
    reviewer existed) is taken from the parent's delivery record or the forge read
    made before the write (`forge`). Idempotent when an active reviewer exists.
    Returns the child id; None leaves the parent blocked with a fresh decision."""
    from argus_api.tasks import service as tasks_svc

    parent = await tasks_svc._row(tx.conn, parent_id)
    if parent["state"] != TaskState.IN_REVIEW:
        return None
    async with tx.conn.execute(
        "SELECT id FROM tasks WHERE parent_id = ? AND kind = ?"
        " AND state NOT IN (?, ?, ?) ORDER BY rowid DESC LIMIT 1",
        (
            parent_id,
            CODE_REVIEW_KIND,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        ),
    ) as cur:
        active = await cur.fetchone()
    if active is not None:
        return str(active["id"])
    async with tx.conn.execute(
        "SELECT input FROM tasks WHERE parent_id = ? AND kind = ?"
        " ORDER BY rowid DESC LIMIT 1",
        (parent_id, CODE_REVIEW_KIND),
    ) as cur:
        last = await cur.fetchone()
    child_input = json.loads(last["input"] or "{}") if last else {}
    pr, head_sha = await _current_target(tx.conn, parent, child_input)
    if head_sha is None and forge is not None and forge.delivery is not None:
        pr = forge.delivery.pr
        head_sha = _forge_head(pr, forge)
    if head_sha is None:
        parent_result = (
            TaskResult.model_validate_json(parent["result"])
            if parent["result"]
            else TaskResult(summary=".")
        )
        refs = await has_code_delivery(tx.conn, parent, parent_result, forge)
        if refs is not None:
            pr = pr or refs[0]
            head_sha = refs[1]
    await record(tx, actor, "task", parent_id, RETRY_EVENT, {})
    setting, policy = await _load_settings(tx.conn, parent["project"])
    from argus_api.tasks import independent_review

    child_id = await independent_review.spawn_reviewer(
        tx,
        parent,
        pr=pr,
        head_sha=head_sha,
        setting=setting,
        policy=policy,
        actor=actor,
        none_eligible=REVIEW_FAILED,
    )
    if child_id is None:
        await _escalate(
            tx,
            await tasks_svc._row(tx.conn, parent_id),
            await failed_reviewers(tx.conn, parent_id),
            actor,
            blocked=True,
        )
    return child_id


async def approve_without_review(
    tx: Tx,
    parent_id: str,
    actor: str,
    reviewer: Any,
    *,
    decision_id: str,
    notes: str,
    forge: Any = None,
) -> None:
    """The operator's `approve_without_review`: the parent is accepted with no
    independent verdict, recorded as `review.independent_waived`."""
    from argus_api.tasks import service as tasks_svc

    await record(
        tx,
        actor,
        "task",
        parent_id,
        "review.independent_waived",
        {
            "decision_id": decision_id,
            "notes": notes,
            "failed": await failed_reviewers(tx.conn, parent_id),
        },
    )
    await tasks_svc.review(
        tx,
        parent_id,
        actor,
        reviewer,
        accept=True,
        notes=notes or "approved without independent review",
        forge=forge,
        waive_independent_review=True,
    )
    await clear_gate_block(tx, parent_id)


async def exhausted_child_of(
    conn: aiosqlite.Connection, decision: Decision
) -> str | None:
    """The unresolved review child when `decision` was opened because independent
    review exhausted its rounds, else None. Decisions opened before the payload
    existed are matched to the `review.independent_escalated` event recorded in
    the same transaction."""
    if decision.kind is not DecisionKind.REVIEW or decision.subject_type != "task":
        return None
    payload = decision.payload or {}
    if payload.get("gate") == ROUNDS_EXHAUSTED_GATE:
        child_id = payload.get("child_id")
        return child_id if isinstance(child_id, str) else ""
    if payload:
        return None
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = 'review.independent_escalated' AND at = ? ORDER BY id DESC",
        (decision.subject_id, ts(decision.created_at)),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    child_id = json.loads(row["data"]).get("child_id")
    return child_id if isinstance(child_id, str) else ""


async def waive_exhausted(
    tx: Tx,
    parent_id: str,
    actor: str,
    *,
    decision_id: str,
    notes: str,
    child_id: str,
    reason: str = "rounds_exhausted",
) -> None:
    """`accept_with_deviation` on an exhausted-rounds or findings-refuted decision: the
    independent review requirement is waived and the waiver is audited."""
    await record(
        tx,
        actor,
        "task",
        parent_id,
        "review.independent_waived",
        {
            "decision_id": decision_id,
            "notes": notes,
            "child_id": child_id,
            "reason": reason,
        },
    )


async def on_gate_changed(tx: Tx, actor: str) -> None:
    """`review.independent` changed: a parent still waiting on a reviewer in a project
    where the gate is now off loses that reviewer (cancelled), which opens its manual
    review decision through `on_review_child_ended`."""
    from argus_api.tasks import manage

    async with tx.conn.execute(
        "SELECT c.id AS child_id, p.project AS project FROM tasks c"
        " JOIN tasks p ON p.id = c.parent_id"
        " WHERE c.kind = ? AND p.state = ? AND c.state NOT IN (?, ?, ?)",
        (
            CODE_REVIEW_KIND,
            TaskState.IN_REVIEW,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        ),
    ) as cur:
        waiting = list(await cur.fetchall())
    for row in waiting:
        setting, _ = await _load_settings(tx.conn, row["project"])
        if setting.mode == "off":
            await manage.cancel(tx, row["child_id"], actor)


async def backfill_manual_reviews(tx: Tx) -> list[str]:
    """Startup repair: every `in_review` task with neither an open review decision nor
    an active reviewer gets the manual review decision (`reviewer_failed` when a
    reviewer child ever existed, else `no_reviewer`) and a `review.decision_backfilled`
    event. State is untouched; a second run finds nothing. Returns the task ids."""
    from argus_api.tasks import service as tasks_svc

    async with tx.conn.execute(
        "SELECT id FROM tasks WHERE state = ? AND coalesce(block_reason, '') != ?"
        " ORDER BY rowid",
        (TaskState.IN_REVIEW, AWAITING_FORGE),
    ) as cur:
        ids = [r["id"] for r in await cur.fetchall()]
    repaired: list[str] = []
    for task_id in ids:
        async with tx.conn.execute(
            "SELECT 1 FROM tasks WHERE parent_id = ? AND kind = ? LIMIT 1",
            (task_id, CODE_REVIEW_KIND),
        ) as cur:
            had_reviewer = await cur.fetchone() is not None
        gate = REVIEWER_FAILED_GATE if had_reviewer else NO_REVIEWER_GATE
        parent = await tasks_svc._row(tx.conn, task_id)
        if decision_id := await open_manual_review(tx, parent, gate, "system"):
            await record(
                tx,
                "system",
                "task",
                task_id,
                "review.decision_backfilled",
                {"decision_id": decision_id, "gate": gate},
            )
            repaired.append(task_id)
    return repaired
