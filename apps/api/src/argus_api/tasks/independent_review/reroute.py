"""Operator reroute of an existing independent review (pre-merge independent review 3.9).

The reviewer's route is a snapshot taken at spawn, so the task's route fields are
inert against it. An operator edit of those fields, or a route reset, rebuilds the
snapshot here: same child, same head, same independence checks.
"""

from __future__ import annotations

import json
from typing import Any

from argus_core.execution_chains import Alternative, PairedAlternative, Selector
from argus_core.tasks import ExecutorModel, HarnessModel
from pydantic import TypeAdapter, ValidationError

from argus_api.db import Tx
from argus_api.errors import ConflictError
from argus_api.events import record
from argus_api.tasks import execution_routes as routes
from argus_api.tasks.independent_review._shared import (
    CODE_REVIEW_KIND,
    _load_settings,
    failed_reviewers,
)
from argus_api.tasks.independent_review.routing import (
    _PAIRED_GUIDANCE,
    _accounts,
    _paired_route,
    authors,
    fixers,
    review_route,
)

# The task fields that name a reviewer lane.
ROUTE_FIELDS = frozenset(
    {"account_providers", "harness_account", "harness_model", "executor_model"}
)
REROUTED_EVENT = "review.independent_rerouted"
UNAVAILABLE_CODE = "review_reroute_unavailable"
_SKIP_WHY = {
    "author": "conflicts with author independence",
    "failed": "already failed this review",
    "unavailable": "no usable account or active worker can run it",
}


def _runs(selector: Selector, adapter: str, provider: str, model: str) -> bool:
    return (
        selector.adapter == adapter
        and selector.provider == provider
        and selector.model.source == "explicit"
        and selector.model.id == model
    )


def _valid(value: dict[str, Any]) -> Alternative | None:
    """The alternative `value` describes; None when no worker could be asked for it."""
    try:
        return TypeAdapter(Alternative).validate_python(value)
    except ValidationError:
        return None


def _on_account(alternative: Alternative, account: str) -> Alternative | None:
    value = alternative.model_dump(mode="json")
    value["harness"]["account_id"] = account
    return _valid(value)


def _pinned_alternative(
    harness: HarnessModel, executor: ExecutorModel | None
) -> Alternative | None:
    """The lane the pins name when no chain alternative does; None if unsupported."""

    def lane(adapter: str, provider: str, model: str) -> dict[str, object]:
        return {
            "adapter": adapter,
            "provider": provider,
            "model": {"source": "explicit", "id": model},
        }

    value = {
        "id": "task-pin",
        "mode": "single",
        "runtime": "worker",
        "harness": lane(harness.engine, harness.provider, harness.model),
    }
    if executor is not None:
        value["mode"] = "paired"
        value["executor"] = lane(executor.executor, executor.provider, executor.model)
    return _valid(value)


async def reroute_review(tx: Tx, task_id: str, actor: str) -> bool:
    """Rebuild a review child's explicit route from the current `execution.chains`
    and its own route fields. False when the task has no review route to rebuild.

    Raises `review_reroute_unavailable` (the caller's transaction rolls back) when
    the requested lane cannot review this task: there is no other fallback."""
    from argus_api.tasks import service as tasks_svc

    row = await tasks_svc._row(tx.conn, task_id)
    if row["kind"] != CODE_REVIEW_KIND or not row["execution_route"]:
        return False
    if json.loads(row["execution_route"]).get("source") != "review":
        return False
    parent = await tasks_svc._row(tx.conn, row["parent_id"])

    harness = (
        HarnessModel.model_validate_json(row["harness_model"])
        if row["harness_model"]
        else None
    )
    executor = (
        ExecutorModel.model_validate_json(row["executor_model"])
        if row["executor_model"]
        else None
    )
    restriction = (
        json.loads(row["account_providers"]) if row["account_providers"] else None
    )
    account = row["harness_account"]
    account_provider = None
    if account:
        async with tx.conn.execute(
            "SELECT provider FROM accounts WHERE id = ?", (account,)
        ) as cur:
            found = await cur.fetchone()
        account_provider = found["provider"] if found else ""
    requested = {
        "account_providers": restriction,
        "harness_account": account,
        "harness_model": harness and f"{harness.engine}/{harness.model}",
        "executor_model": executor and f"{executor.executor}/{executor.model}",
    }
    asked = ", ".join(f"{k}={v}" for k, v in requested.items() if v)

    def narrow(
        candidates: list[tuple[str, Alternative]],
    ) -> list[tuple[str, Alternative]]:
        lanes: list[tuple[str, Alternative]] = candidates
        if harness is not None:
            lanes = [
                (d, a)
                for d, a in lanes
                if _runs(a.harness, harness.engine, harness.provider, harness.model)
                and isinstance(a, PairedAlternative) == (executor is not None)
            ]
        if executor is not None:
            lanes = [
                (d, a)
                for d, a in lanes
                if isinstance(a, PairedAlternative)
                and _runs(
                    a.executor, executor.executor, executor.provider, executor.model
                )
            ]
        if harness is not None and not lanes:
            pinned = _pinned_alternative(harness, executor)
            lanes = [(parent["difficulty"], pinned)] if pinned else []
        if restriction is not None:
            lanes = [(d, a) for d, a in lanes if a.harness.provider in restriction]
        if account:
            lanes = [
                (d, pinned_to)
                for d, a in lanes
                if a.harness.provider == account_provider
                and (pinned_to := _on_account(a, account))
            ]
        return lanes

    setting, _ = await _load_settings(tx.conn, parent["project"])
    author_models, author_providers = await authors(tx.conn, parent["id"])
    fix_models, _ = await fixers(tx.conn, parent["id"])
    # A plain reset keeps skipping the reviewers that already failed this gate;
    # a lane the operator names is tried even if an earlier reviewer failed on it.
    failed = [] if asked else await failed_reviewers(tx.conn, parent["id"])
    failed_accounts = {f["account"] for f in failed if f.get("account")}
    route = await review_route(
        tx.conn,
        tx.now,
        parent,
        mode=setting.mode,
        models=author_models
        | fix_models
        | {f["model"] for f in failed if f.get("model")},
        providers=author_providers,
        accounts=await _accounts(tx.conn, parent["id"]) | failed_accounts,
        exclude_alternatives={f["alternative"] for f in failed if f.get("alternative")},
        exclude_accounts=failed_accounts,
        narrow=narrow if asked else None,
    )
    if route is None:
        return False  # no chain configured and nothing requested: keep the snapshot
    alternatives, review = route
    if not alternatives:
        details = [f"{s.id}: {_SKIP_WHY[s.reason]}" for s in review.skipped] or [
            "no alternative in execution.chains matches"
        ]
        raise ConflictError(
            f"cannot reroute review {task_id}"
            f" ({asked or 'current execution.chains'}): " + "; ".join(details),
            code=UNAVAILABLE_CODE,
            details=details,
        )
    spec = row["spec"].replace(_PAIRED_GUIDANCE, "")
    if _paired_route(route):
        spec += _PAIRED_GUIDANCE
    await tx.conn.execute(
        "UPDATE tasks SET execution_route = ?, spec = ? WHERE id = ?",
        (routes.explicit_route(alternatives, review), spec, task_id),
    )
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        REROUTED_EVENT,
        {
            "child_id": task_id,
            "selected": review.selected,
            "fallbacks": [a.id for a in alternatives[1:]],
            "skipped": [s.model_dump(exclude_none=True) for s in review.skipped],
            "chain_source": review.chain_source,
            "difficulty": review.difficulty,
        },
    )
    return True
