"""Author detection and independent reviewer model/provider selection."""

from __future__ import annotations

import json
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from datetime import datetime
from typing import Any

import aiosqlite
from argus_core.accounts import NEVER_LEASED_PROVIDERS, LeaseRole
from argus_core.delivery import Delivery
from argus_core.difficulty import LEVELS
from argus_core.execution_chains import (
    Alternative,
    Chain,
    ExecutionSelection,
    PairedAlternative,
    Selector,
    alternative_uses_copilot,
    harness_cannot_delegate,
)
from argus_core.settings import ReviewMode
from argus_core.tasks import (
    ExecutorModel,
    HarnessModel,
)

from argus_api import model_policy
from argus_api.db import ts
from argus_api.tasks import execution_routes as routes
from argus_api.tasks.independent_review._shared import (
    _ENGINE_PROVIDER,
    FIX_PUSHED_EVENT,
)


async def _stored(conn: aiosqlite.Connection, task_id: str) -> Delivery | None:
    from argus_api.tasks import delivery_process

    return await delivery_process.stored_delivery(conn, task_id)


async def authors(
    conn: aiosqlite.Connection, task_id: str
) -> tuple[set[str], set[str]]:
    """(models, providers) recorded on the task across all attempts.

    Both `observed_model` and `configured_model` count: an unknown observation must
    not make two runs look different (settings.spec.md 3.5).
    """
    models: set[str] = set()
    providers: set[str] = set()
    async with conn.execute(
        "SELECT observed_model, configured_model, provider, engine, executor"
        " FROM model_executions WHERE task_id = ?",
        (task_id,),
    ) as cur:
        for r in await cur.fetchall():
            for col in ("observed_model", "configured_model"):
                if r[col]:
                    models.add(r[col])
            if r["provider"]:
                providers.add(r["provider"])
            else:
                for tool in (r["engine"], r["executor"]):
                    if tool and tool in _ENGINE_PROVIDER:
                        providers.add(_ENGINE_PROVIDER[tool])
    return models, providers


async def _accounts(conn: aiosqlite.Connection, task_id: str) -> set[str]:
    """Accounts that served the task, across all attempts."""
    async with conn.execute(
        "SELECT DISTINCT account_id FROM model_executions"
        " WHERE task_id = ? AND account_id IS NOT NULL",
        (task_id,),
    ) as cur:
        return {r[0] for r in await cur.fetchall()}


_ROUTER_PROVIDERS = frozenset({"custom", "local", "cursor", "copilot"})


_MODEL_FAMILY_VENDORS = (
    ("claude", "anthropic"),
    ("gpt-", "openai"),
    ("chatgpt", "openai"),
    ("codex", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("o4", "openai"),
    ("gemini", "google"),
)


def model_vendor(model: str, provider: str | None = None) -> str | None:
    """The vendor of a model: an OpenRouter `vendor/model` prefix, else the native
    family (claude-*, gpt-*, gemini-*), else the account's provider when that is a
    vendor and not a router. None when unknown; never derived from a router."""
    if "/" in model:
        return model.split("/", 1)[0].lower() or None
    lowered = model.lower()
    for prefix, vendor in _MODEL_FAMILY_VENDORS:
        if lowered.startswith(prefix):
            return vendor
    return provider if provider and provider not in _ROUTER_PROVIDERS else None


def author_vendors(models: set[str], providers: set[str]) -> set[str]:
    """Vendors of the models that wrote the task; routers are not vendors."""
    vendors = {v for m in models if (v := model_vendor(m))}
    return vendors | {p for p in providers if p not in _ROUTER_PROVIDERS}


async def _may_author(
    conn: aiosqlite.Connection,
    selector: Selector,
    pin: str | None,
    role: LeaseRole,
    *,
    mode: ReviewMode,
    models: set[str],
    providers: set[str],
    accounts: set[str],
) -> bool:
    """Whether this selector could run an author's model or an author's vendor.

    A reviewer must differ from the author in model and in model vendor, in both
    review modes (settings.spec.md 3.5). The vendor comes from the model, never from
    the router or account kind: a `custom` (OpenRouter) or `local` account is no
    vendor, and an unknown vendor is not excluded on provider alone. An
    account-sourced model is the account's configured one; where that is unknown
    until lease (a local account), the account is a possible author when it served
    the task. An unpinned selector may land on any account of its provider.
    """
    vendors = author_vendors(models, providers)
    if selector.model.source == "explicit":
        return selector.model.id in models or (
            model_vendor(selector.model.id, selector.provider) in vendors
        )
    if selector.provider in vendors:
        return True
    async with conn.execute(
        "SELECT * FROM accounts WHERE provider = ? AND (? IS NULL OR id = ?)",
        (selector.provider, pin, pin),
    ) as cur:
        rows = await cur.fetchall()
    from argus_api.accounts import service as accounts_svc

    for row in rows:
        if not accounts_svc._serves(row, role):
            continue
        settings = accounts_svc._settings(row, role)
        model = settings.model if settings is not None else None
        if model:
            if model in models or model_vendor(model, selector.provider) in vendors:
                return True
        elif row["id"] in accounts:
            return True
    return False


async def _authored(
    conn: aiosqlite.Connection, alternative: Alternative, **authors: Any
) -> bool:
    """Whether the model that actually reviews this alternative may be an author.

    A paired alternative's harness only coordinates; its executor is the reviewer,
    so only the executor is compared. A single alternative's harness is the reviewer.
    """
    harness_pin, executor_pin = routes.pins(alternative)
    if isinstance(alternative, PairedAlternative):
        return await _may_author(
            conn, alternative.executor, executor_pin, "executor", **authors
        )
    return await _may_author(
        conn, alternative.harness, harness_pin, "engine", **authors
    )


async def _selector_usable(
    conn: aiosqlite.Connection,
    now_iso: str,
    selector: Selector,
    pin: str | None,
    role: LeaseRole,
) -> bool:
    """True when at least one account serving `role` for `selector` is usable now."""
    from argus_api.accounts import service as accounts_svc

    if selector.provider in NEVER_LEASED_PROVIDERS:
        return False

    async with conn.execute(
        "SELECT * FROM accounts WHERE provider = ? AND (? IS NULL OR id = ?)"
        " AND state IN ('available', 'exhausted')",
        (selector.provider, pin, pin),
    ) as cur:
        rows = await cur.fetchall()
    for row in rows:
        if row["state"] == "exhausted" and (
            not row["exhausted_until"] or row["exhausted_until"] > now_iso
        ):
            continue
        if accounts_svc._serves(row, role):
            return True
    return False


async def _alternative_usable(
    conn: aiosqlite.Connection, now_iso: str, alternative: Alternative
) -> bool:
    harness_pin, executor_pin = routes.pins(alternative)
    if not await _selector_usable(
        conn, now_iso, alternative.harness, harness_pin, "engine"
    ):
        return False
    return not isinstance(alternative, PairedAlternative) or await _selector_usable(
        conn, now_iso, alternative.executor, executor_pin, "executor"
    )


def _selector_signature(alternative: Alternative) -> str:
    payload: dict[str, Any] = {"harness": alternative.harness.model_dump(mode="json")}
    if isinstance(alternative, PairedAlternative):
        payload["executor"] = alternative.executor.model_dump(mode="json")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


async def review_route(
    conn: aiosqlite.Connection,
    now: datetime,
    parent: aiosqlite.Row,
    *,
    mode: ReviewMode,
    models: set[str],
    providers: set[str],
    accounts: set[str],
    exclude_alternatives: AbstractSet[str] = frozenset(),
    exclude_accounts: AbstractSet[str] = frozenset(),
    narrow: Callable[[list[tuple[str, Alternative]]], list[tuple[str, Alternative]]]
    | None = None,
) -> tuple[list[Alternative], routes.ReviewRoute] | None:
    """The reviewer's route, walked from `execution.chains` (settings.spec.md 3.5).

    The walk starts at the parent's difficulty chain (chain order), then escalates
    through every level strictly above it, ascending (trivial < simple < standard <
    hard); it never uses a weaker level, so `ReviewRoute.difficulty` is never below
    the parent's. Each alternative that is not an author model, not excluded, and has a usable account and (when
    workers are registered) a compatible worker joins the route; the first one is
    selected. None when `execution.chains` configures no difficulty at all (the legacy
    policy-chain picker applies). `narrow` restricts (or supplies) the candidates
    for an operator reroute, before any of those checks, and always yields a route.
    """
    from pydantic import TypeAdapter

    setting = await routes.policy_setting(conn, parent["project"], routes.KEY)
    difficulty = parent["difficulty"]
    configured = setting.value["difficulties"]
    if not configured and narrow is None:
        return None
    levels = [str(d) for d in LEVELS]
    allowed = levels[levels.index(difficulty) :] if difficulty in levels else []
    candidates: list[tuple[str, Alternative]] = [
        (d, alt)
        for d in allowed
        if d in configured
        for alt in TypeAdapter(Chain).validate_python(configured[d])
    ]
    if narrow is not None:
        candidates = narrow(candidates)

    async with conn.execute(
        "SELECT capabilities, runtime_providers FROM agents WHERE state = 'active'"
    ) as cur:
        workers = list(await cur.fetchall())
    now_iso = ts(now)
    skipped = []
    eligible: list[Alternative] = []
    seen_sigs: set[str] = set()
    used_ids: set[str] = set()
    chosen_diff = difficulty
    for cand_diff, alternative in candidates:
        sig = _selector_signature(alternative)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        if alternative_uses_copilot(alternative) or harness_cannot_delegate(
            alternative
        ):
            skipped.append(
                routes.SkippedAlternative(id=alternative.id, reason="unavailable")
            )
            continue
        if alternative.id in exclude_alternatives or (
            exclude_accounts & {p for p in routes.pins(alternative) if p}
        ):
            skipped.append(
                routes.SkippedAlternative(id=alternative.id, reason="failed")
            )
            continue
        if await _authored(
            conn,
            alternative,
            mode=mode,
            models=models,
            providers=providers,
            accounts=accounts,
        ):
            skipped.append(
                routes.SkippedAlternative(
                    id=alternative.id,
                    reason="author",
                    selector="executor"
                    if isinstance(alternative, PairedAlternative)
                    else None,
                )
            )
            continue
        usable = await _alternative_usable(conn, now_iso, alternative)
        worker_ready = (
            any(
                [
                    await routes.alternative_eligible(
                        conn,
                        now,
                        alternative,
                        None,
                        json.loads(w["capabilities"]),
                        json.loads(w["runtime_providers"] or "[]"),
                    )
                    for w in workers
                ]
            )
            if workers
            else True
        )
        if not (usable and worker_ready):
            skipped.append(
                routes.SkippedAlternative(id=alternative.id, reason="unavailable")
            )
            continue
        alt_out = alternative
        if alt_out.id in used_ids:
            alt_out = alt_out.model_copy(update={"id": f"{alt_out.id}-{cand_diff}"})
        used_ids.add(alt_out.id)
        if not eligible:
            chosen_diff = cand_diff
        eligible.append(alt_out)

    return eligible, routes.ReviewRoute(
        parent_id=parent["id"],
        difficulty=chosen_diff,
        selected=eligible[0].id if eligible else "",
        skipped=skipped,
    )


async def usable_providers(conn: aiosqlite.Connection, now_iso: str) -> set[str]:
    """Account providers that can serve a lease right now."""
    async with conn.execute(
        "SELECT provider, state, exhausted_until FROM accounts"
        " WHERE state IN ('available', 'exhausted')"
    ) as cur:
        rows = await cur.fetchall()
    out: set[str] = set()
    for r in rows:
        if r["provider"] in NEVER_LEASED_PROVIDERS:
            continue
        if r["state"] == "available" or (
            r["exhausted_until"] and r["exhausted_until"] <= now_iso
        ):
            out.add(r["provider"])
    return out


def pick_reviewer(
    policy: model_policy.Policy,
    *,
    mode: ReviewMode,
    author_models: set[str],
    author_providers: set[str],
    usable: set[str],
    exclude_models: set[str] | None = None,
) -> tuple[HarnessModel | None, ExecutorModel | None]:
    """First non-author model in the effective chains with a usable account.

    Prefers a harness pin when the engine is claude/codex; also returns an executor
    pin for the same (or agent) engine so the child is fully pinned.
    """
    excluded = set(author_models) | (exclude_models or set())
    harness_pin: HarnessModel | None = None
    executor_pin: ExecutorModel | None = None
    for scope in ("harness", "implementation", "hard_harness", "hard_implementation"):
        for engine, chain in (policy.get(scope) or {}).items():
            provider = _ENGINE_PROVIDER.get(engine)
            if provider is None or provider not in usable:
                continue
            if mode == "different_provider" and provider in author_providers:
                continue
            for model in chain:
                if mode == "different_model" and model in excluded:
                    continue
                if engine in ("claude", "codex") and harness_pin is None:
                    harness_pin = HarnessModel(engine=engine, model=model)  # type: ignore[arg-type]
                if engine in ("claude", "codex", "agent") and executor_pin is None:
                    executor_pin = ExecutorModel(executor=engine, model=model)  # type: ignore[arg-type]
                if harness_pin is not None or executor_pin is not None:
                    # Prefer both pins when the engine can also execute.
                    if (
                        harness_pin is not None
                        and executor_pin is None
                        and engine in ("claude", "codex", "agent")
                    ):
                        executor_pin = ExecutorModel(
                            executor=engine,
                            model=model,  # type: ignore[arg-type]
                        )
                    return harness_pin, executor_pin
    return harness_pin, executor_pin


async def fixers(
    conn: aiosqlite.Connection, parent_id: str
) -> tuple[set[str], set[str]]:
    """(models, reviewer child ids) that pushed a fix to the parent's PR branch.

    A reviewer that changed the code is an author of it: its model (and session)
    may never approve, and the next reviewer must run another model."""
    models: set[str] = set()
    children: set[str] = set()
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ?",
        (parent_id, FIX_PUSHED_EVENT),
    ) as cur:
        for (raw,) in await cur.fetchall():
            data = json.loads(raw) if raw else {}
            if isinstance(data.get("child_id"), str):
                children.add(data["child_id"])
            models.update(m for m in data.get("fix_models") or [] if isinstance(m, str))
    return models, children


async def _paired_alternative(
    conn: aiosqlite.Connection, child: aiosqlite.Row
) -> PairedAlternative | None:
    """The paired alternative the review child ran on, when it ran on one."""
    async with conn.execute(
        "SELECT selection FROM task_execution_routes WHERE task_id = ?", (child["id"],)
    ) as cur:
        picked = await cur.fetchone()
    alternative: Alternative | None = None
    if picked and picked["selection"]:
        alternative = ExecutionSelection.model_validate_json(
            picked["selection"]
        ).alternative
    else:
        async with conn.execute(
            "SELECT execution_route FROM tasks WHERE id = ?", (child["id"],)
        ) as cur:
            row = await cur.fetchone()
        route = (
            json.loads(row["execution_route"]) if row and row["execution_route"] else {}
        )
        from pydantic import TypeAdapter

        selected = route.get("review", {}).get("selected")
        for raw in route.get("alternatives", []):
            if raw.get("id") == selected:
                alternative = TypeAdapter(Alternative).validate_python(raw)
    return alternative if isinstance(alternative, PairedAlternative) else None


async def executor_not_run(conn: aiosqlite.Connection, child: aiosqlite.Row) -> bool:
    """True when a paired reviewer's verdict is void: no succeeded `delegate` execution
    matches the alternative's executor (adapter, provider and, when explicit, model)
    in the child's current attempt; an earlier attempt's delegate run proves nothing.

    The harness of a paired alternative only coordinates; a verdict the harness
    produced itself was not given by the executor that was compared for independence.
    """
    paired = await _paired_alternative(conn, child)
    if paired is None:
        return False
    want = paired.executor
    async with conn.execute(
        "SELECT executor, provider, observed_model, configured_model"
        " FROM model_executions WHERE task_id = ? AND layer = 'delegate'"
        " AND state = 'succeeded' AND attempt = ?",
        (child["id"], child["attempt"]),
    ) as cur:
        rows = await cur.fetchall()
    for r in rows:
        if r["executor"] != want.adapter or r["provider"] != want.provider:
            continue
        if want.model.source == "explicit" and want.model.id not in (
            r["observed_model"],
            r["configured_model"],
        ):
            continue
        return False
    return True


async def child_models_clean(
    conn: aiosqlite.Connection,
    child_id: str,
    *,
    mode: ReviewMode,
    author_models: set[str],
    author_providers: set[str],
    parent_id: str | None = None,
) -> bool:
    """True when the child's executions prove it used no author model/provider.

    With `parent_id`, the models and sessions of the reviewers that fixed the
    parent's code count as authors too, in every mode."""
    child_models, child_providers = await authors(conn, child_id)
    if parent_id is not None:
        fix_models, fix_children = await fixers(conn, parent_id)
        if child_id in fix_children or not child_models.isdisjoint(fix_models):
            return False
    if not child_models and not child_providers:
        # No execution recorded: cannot prove independence when authors exist.
        return not author_models and not author_providers
    if mode == "different_provider":
        return child_providers.isdisjoint(author_providers)
    return child_models.isdisjoint(author_models)


_PAIRED_GUIDANCE = (
    "\n\nThis review runs on a delegated executor. You must perform the review"
    " through it with `argus-delegate` and must not review the code yourself: do not"
    " read the diff to form a verdict, and do not decide on your own. Pass the"
    " executor's findings and verdict on in your COMPLETE. A verdict given without a"
    " succeeded delegate execution is void and the review is repeated."
)


def _paired_route(
    route: tuple[list[Alternative], routes.ReviewRoute] | None,
) -> bool:
    return (
        route is not None
        and bool(route[0])
        and isinstance(route[0][0], PairedAlternative)
    )
