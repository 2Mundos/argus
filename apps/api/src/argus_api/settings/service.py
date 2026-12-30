"""Settings store: registry, validation, resolution (docs/specs/settings.spec.md)."""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import aiosqlite
from argus_core.delivery_process import resolve_field
from argus_core.difficulty import as_jsonable, parse_difficulty_executors
from argus_core.execution_chains import ExecutionChains
from argus_core.settings import (
    IndependentReviewSetting,
    MergeQueueSetting,
    ReviewPolicySetting,
    SettingDefinition,
    SettingsResponse,
    SettingValue,
)
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError

from argus_api import model_policy
from argus_api.config import is_dsh_enabled
from argus_api.db import Tx, ts
from argus_api.errors import NotFoundError, ValidationFailedError
from argus_api.events import record
from argus_api.knowledge import service as knowledge
from argus_api.settings import registry

log = logging.getLogger(__name__)

GLOBAL = "global"
MODELS_KEY = "models"
REVIEW_KEY = "review.independent"
DIFFICULTY_EXECUTORS_KEY = "difficulty.executors"
GIT_IDENTITY_KEY = "git.identity"
TASK_DEFAULT_PREFIX = "task_default_"
COMMAND_GUARD_KEY = "command_guard.enabled"
AUTO_MERGE_KEY = "delivery.auto_merge"
FORGE_AGENTIC_KEY = "review.forge_agentic"
ACCEPTANCE_KEY = "review.acceptance"
REVIEW_BEFORE_PR_KEY = "review.before_pr"
PR_BODY_REFS_ONLY_KEY = "delivery.pr_body_refs_only"
POLICY_KEY = "review.policy"
MERGE_QUEUE_KEY = "delivery.merge_queue"
# Keys whose model checks more than their JSON Schema can say.
_MODELS: dict[str, type[BaseModel]] = {
    POLICY_KEY: ReviewPolicySetting,
    MERGE_QUEUE_KEY: MergeQueueSetting,
}
CHAIN_KEYS = frozenset({"execution.chains"})


class GitIdentity(NamedTuple):
    name: str
    email: str


def _check_schema(defn: SettingDefinition, value: Any) -> None:
    errors = sorted(
        Draft202012Validator(defn.schema_).iter_errors(value),
        key=lambda e: list(e.path),
    )
    if errors:
        raise ValidationFailedError(
            f"invalid value for {defn.key}",
            details=[
                f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errors
            ],
        )


def _normalize(key: str, value: Any) -> Any:
    """Validate and normalise a write. `models` uses the model-policy rules."""
    defn = registry.definition(key)
    if defn is None:
        raise ValidationFailedError(f"unknown setting key: {key}", code="unknown_key")
    if key == MODELS_KEY:
        # A full policy (global) needs both required maps; a project override is partial.
        return value  # caller picks validate vs validate_partial
    _check_schema(defn, value)
    if key in CHAIN_KEYS:
        try:
            return ExecutionChains.model_validate(value).model_dump(mode="json")
        except ValueError as exc:
            raise ValidationFailedError(str(exc)) from exc
    if key == REVIEW_KEY:
        return IndependentReviewSetting.model_validate(value).model_dump()
    if model := _MODELS.get(key):
        try:
            return model.model_validate(value).model_dump(mode="json")
        except ValidationError as exc:
            raise ValidationFailedError(
                f"invalid value for {key}",
                details=[
                    f"{'/'.join(map(str, e['loc'])) or '<root>'}: {e['msg']}"
                    for e in exc.errors()
                ],
            ) from exc
    if key == DIFFICULTY_EXECUTORS_KEY:
        try:
            return as_jsonable(parse_difficulty_executors(value))
        except ValueError as exc:
            raise ValidationFailedError(str(exc)) from exc
    return value


async def _row(
    conn: aiosqlite.Connection, scope: str, key: str
) -> aiosqlite.Row | None:
    async with conn.execute(
        "SELECT scope, key, value, updated_at, updated_by FROM settings"
        " WHERE scope = ? AND key = ?",
        (scope, key),
    ) as cur:
        return await cur.fetchone()


async def _require_project(conn: aiosqlite.Connection, slug: str) -> None:
    if slug == GLOBAL:
        return
    await knowledge.get_project(conn, slug)  # raises unknown_project


def _models_from_file(path: Path) -> SettingValue:
    """The effective global model policy as a setting (settings.spec.md 3.4)."""
    policy = model_policy._read(path)
    plain: model_policy.Policy = {
        "harness": policy.harness,
        "implementation": policy.implementation,
    }
    for scope in model_policy.OPTIONAL_SCOPES:
        if (chains := getattr(policy, scope)) is not None:
            plain[scope] = chains
    # Map model_policy sources onto setting sources: file → global.
    source = {"env": "env", "file": "global", "defaults": "default"}[policy.source]
    return SettingValue(
        key=MODELS_KEY,
        value=plain,
        source=source,  # type: ignore[arg-type]
        revision=policy.revision,
        notice=policy.notice,
    )


async def _models_for_project(
    conn: aiosqlite.Connection, path: Path, project: str
) -> SettingValue:
    """Effective (merged) policy for a project, with source of the winning layer."""
    base = _models_from_file(path)
    if base.source == "env":
        # ARGUS_MODEL_POLICY wins over project overrides (settings.spec.md 3.4).
        return base
    override_row = await _row(conn, project, MODELS_KEY)
    if override_row is None:
        return base
    override = model_policy.validate_partial(json.loads(override_row["value"]))
    merged = model_policy.merge_policy(base.value, override)
    return SettingValue(
        key=MODELS_KEY,
        value=merged,
        source="project",
        revision=model_policy.revision(merged),
        updated_at=datetime.fromisoformat(override_row["updated_at"]),
        updated_by=override_row["updated_by"],
    )


async def _setting(
    conn: aiosqlite.Connection,
    path: Path,
    scope: str,
    key: str,
    *,
    env_difficulty_executors: dict[str, tuple[str, ...]] | None = None,
) -> SettingValue:
    defn = registry.definition(key)
    if defn is None:
        raise ValidationFailedError(f"unknown setting key: {key}", code="unknown_key")
    if key == MODELS_KEY:
        if scope == GLOBAL:
            return _models_from_file(path)
        return await _models_for_project(conn, path, scope)
    if key in CHAIN_KEYS:
        from argus_api.tasks.execution_routes import policy_setting

        return await policy_setting(conn, scope, key)
    if (
        key == DIFFICULTY_EXECUTORS_KEY
        and os.environ.get("ARGUS_DIFFICULTY_EXECUTORS", "").strip()
    ):
        # ARGUS_DIFFICULTY_EXECUTORS wins over the store (settings.spec.md 3.7).
        return SettingValue(
            key=key,
            value=as_jsonable(env_difficulty_executors or {}),
            source="env",
            notice=(
                "ARGUS_DIFFICULTY_EXECUTORS is set in the service environment and wins "
                "over saved settings. Edits here have no effect until that variable "
                "is removed."
            ),
        )

    source, row = resolve_field(await _layer_rows(conn, scope, key))
    if row is None or source == "task" or source == "default":
        return SettingValue(key=key, value=defn.default, source="default")
    value = json.loads(row["value"])
    # Loader tolerance: pre-migration backups storing `orchestrator.runtime = "nanoclaw"`
    # read as `builtin` without failing (native-worker spec 3.6 item 7).
    if key == "orchestrator.runtime" and value == "nanoclaw":
        value = "builtin"
    return SettingValue(
        key=key,
        value=value,
        source=source,
        updated_at=datetime.fromisoformat(row["updated_at"]),
        updated_by=row["updated_by"],
    )


async def _layer_rows(
    conn: aiosqlite.Connection, scope: str, key: str
) -> dict[str, aiosqlite.Row | None]:
    """The stored layers of a plain key that are set, and the default (as None)."""
    rows: dict[str, aiosqlite.Row | None] = {}
    if scope != GLOBAL and (row := await _row(conn, scope, key)) is not None:
        rows["project"] = row
    if (row := await _row(conn, GLOBAL, key)) is not None:
        rows["global"] = row
    rows["default"] = None
    return rows


async def setting_layers(
    conn: aiosqlite.Connection, scope: str, key: str
) -> dict[str, Any]:
    """Every set layer of a plain key with its value, for `resolve_field`."""
    defn = registry.definition(key)
    if defn is None:
        raise ValidationFailedError(f"unknown setting key: {key}", code="unknown_key")
    return {
        source: defn.default if row is None else json.loads(row["value"])
        for source, row in (await _layer_rows(conn, scope, key)).items()
    }


async def global_value(conn: aiosqlite.Connection, key: str) -> Any:
    """The effective global value of a setting that has no file-backed source."""
    return (await _setting(conn, Path(), GLOBAL, key)).value


async def list_settings(
    conn: aiosqlite.Connection,
    path: Path,
    scope: str,
    *,
    env_difficulty_executors: dict[str, tuple[str, ...]] | None = None,
) -> SettingsResponse:
    await _require_project(conn, scope)
    values = [
        await _setting(
            conn,
            path,
            scope,
            defn.key,
            env_difficulty_executors=env_difficulty_executors,
        )
        for defn in registry.all_definitions()
    ]
    return SettingsResponse(scope=scope, settings=values)


async def get_setting(
    conn: aiosqlite.Connection,
    path: Path,
    scope: str,
    key: str,
    *,
    env_difficulty_executors: dict[str, tuple[str, ...]] | None = None,
) -> SettingValue:
    await _require_project(conn, scope)
    return await _setting(
        conn,
        path,
        scope,
        key,
        env_difficulty_executors=env_difficulty_executors,
    )


async def effective_difficulty_executors(
    conn: aiosqlite.Connection,
    path: Path,
    project: str,
    *,
    env_difficulty_executors: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Override map for difficulty → executor chain (may be partial; empty tuple =
    no executor). Env lock replaces the store entirely when set."""
    setting = await _setting(
        conn,
        path,
        project,
        DIFFICULTY_EXECUTORS_KEY,
        env_difficulty_executors=env_difficulty_executors,
    )
    return parse_difficulty_executors(setting.value)


async def project_override(
    conn: aiosqlite.Connection, project: str, key: str
) -> Any | None:
    """The stored project override value, or None when inheriting. Used by the
    dashboard when editing a partial `models` override."""
    row = await _row(conn, project, key)
    return json.loads(row["value"]) if row else None


def effective_review(value: Any) -> IndependentReviewSetting:
    return IndependentReviewSetting.model_validate(value)


async def get_review(
    conn: aiosqlite.Connection, path: Path, project: str
) -> IndependentReviewSetting:
    setting = await _setting(conn, path, project, REVIEW_KEY)
    return effective_review(setting.value)


async def get_review_policy(
    conn: aiosqlite.Connection, project: str
) -> ReviewPolicySetting:
    """`review.policy` for a project: its override, else global, else off."""
    return ReviewPolicySetting.model_validate(
        (await _setting(conn, Path(), project, POLICY_KEY)).value
    )


async def merge_queues(conn: aiosqlite.Connection) -> dict[str, MergeQueueSetting]:
    """The projects whose merge queue is on, with their setting. A stored value this
    version cannot read (after a downgrade, say) turns off that project's queue only."""
    async with conn.execute(
        "SELECT scope, value FROM settings WHERE key = ? ORDER BY scope",
        (MERGE_QUEUE_KEY,),
    ) as cur:
        rows = await cur.fetchall()
    found = {}
    for r in rows:
        try:
            setting = MergeQueueSetting.model_validate_json(r["value"])
        except ValidationError:
            log.warning("invalid %s of project %s", MERGE_QUEUE_KEY, r["scope"])
            continue
        if setting.mode != "off":
            found[r["scope"]] = setting
    return found


async def effective_model_policy(
    conn: aiosqlite.Connection, path: Path, project: str
) -> tuple[model_policy.Policy, str]:
    """(merged policy, revision) for a task's project at claim time."""
    setting = await _models_for_project(conn, path, project)
    policy = model_policy.validate(setting.value)
    return policy, setting.revision or model_policy.revision(policy)


def resolve_git_identity(project: Any, global_: Any) -> GitIdentity:
    """Project override wins over global; neither set fails closed."""
    for value in (project, global_):
        if value:
            return GitIdentity(value["name"], value["email"])
    raise ValidationFailedError(
        "git author identity is not configured; set the git.identity setting "
        "(global or project)",
        code="git_identity_unset",
    )


async def effective_git_identity(
    conn: aiosqlite.Connection, path: Path, project: str
) -> GitIdentity:
    override = await project_override(conn, project, GIT_IDENTITY_KEY)
    return resolve_git_identity(override, await global_value(conn, GIT_IDENTITY_KEY))


async def claim_git_identity(
    conn: aiosqlite.Connection, project: str
) -> dict[str, str] | None:
    """The identity delivered with a claim, or None (fail closed) when unset."""
    try:
        identity = await effective_git_identity(conn, Path(), project)
    except ValidationFailedError:
        return None
    return identity._asdict()


async def claim_command_guard_enabled(conn: aiosqlite.Connection, project: str) -> bool:
    """Whether the command guard is on for a claim: project override, else global."""
    return bool((await _setting(conn, Path(), project, COMMAND_GUARD_KEY)).value)


async def auto_merge_setting(conn: aiosqlite.Connection, project: str) -> SettingValue:
    """`delivery.auto_merge` for a project with the layer that decided it."""
    return await _setting(conn, Path(), project, AUTO_MERGE_KEY)


async def auto_merge_enabled(conn: aiosqlite.Connection, project: str) -> bool:
    """Whether `delivery.auto_merge` is on for a project: override, else global."""
    return bool((await auto_merge_setting(conn, project)).value)


async def forge_agentic_review_required(
    conn: aiosqlite.Connection, project: str
) -> bool:
    """Whether the project requires the forge's agentic review (`review.forge_agentic`).

    Independent of `review.independent`, which gates a backend `code_review` child."""
    return bool((await _setting(conn, Path(), project, FORGE_AGENTIC_KEY)).value)


async def review_before_pr_enabled(conn: aiosqlite.Connection, project: str) -> bool:
    """Whether the PR waits for independent review approval (`review.before_pr`)."""
    return bool((await _setting(conn, Path(), project, REVIEW_BEFORE_PR_KEY)).value)


async def pr_body_refs_only_enabled(conn: aiosqlite.Connection, project: str) -> bool:
    """Whether PR bodies may not use closing keywords (`delivery.pr_body_refs_only`)."""
    return bool((await _setting(conn, Path(), project, PR_BODY_REFS_ONLY_KEY)).value)


async def acceptance_enabled(conn: aiosqlite.Connection, project: str) -> bool:
    """Whether completed tasks wait for acceptance in `in_review`: override, else global."""
    return bool((await _setting(conn, Path(), project, ACCEPTANCE_KEY)).value)


async def task_defaults(
    conn: aiosqlite.Connection, project: str | None
) -> dict[str, SettingValue]:
    """Every `task_default_*` key for a new task in `project` (task defaults 3.1)."""
    scope = GLOBAL if project is None else project
    return {
        key: await _setting(conn, Path(), scope, key)
        for key in registry.REGISTRY
        if key.startswith(TASK_DEFAULT_PREFIX)
    }


def _check_scope(defn: SettingDefinition, scope: str) -> None:
    allowed = "global" if scope == GLOBAL else "project"
    if allowed not in defn.scopes:
        raise ValidationFailedError(
            f"{defn.key} cannot be set at {allowed} scope",
            code="scope_not_allowed",
        )


def _check_still_lands(before: dict[str, Any], after: dict[str, Any]) -> None:
    """A write keeps `land` but never turns it on, and keeps what shadow showed the
    evidence for (merge queue spec 3.8)."""
    if before.get("mode") != "land":
        raise ValidationFailedError(
            "delivery.merge_queue: land is turned on with"
            " POST /projects/{slug}/merge-queue/landing",
            code="landing_not_a_setting",
        )
    if any(before.get(k) != after[k] for k in ("base", "checks")):
        raise ValidationFailedError(
            "delivery.merge_queue: base and checks cannot change while the queue lands;"
            " go back to shadow first",
            code="landing_checks_fixed",
        )


async def put_setting(
    tx: Tx,
    path: Path,
    scope: str,
    key: str,
    value: Any,
    actor: str,
    *,
    dsh_enabled: bool | None = None,
    landing: bool = False,
) -> SettingValue:
    """`landing`: the merge queue's own switch may change the mode to or from `land`."""
    defn = registry.definition(key)
    if defn is None:
        raise ValidationFailedError(f"unknown setting key: {key}", code="unknown_key")
    _check_scope(defn, scope)
    await _require_project(tx.conn, scope)

    if key == MODELS_KEY and scope == GLOBAL:
        # Global models still live in data/model-policy.json (settings.spec.md 3.4).
        policy = model_policy.validate(value)
        model_policy._env()  # fail closed on a malformed lock
        before = _models_from_file(path).value
        model_policy._write(path, policy)
        after = _models_from_file(path)
        await record(
            tx,
            actor,
            "settings",
            f"{scope}:{key}",
            "settings.changed",
            {"scope": scope, "key": key, "from": before, "to": after.value},
        )
        return after

    if key == MODELS_KEY:
        normalised = model_policy.validate_partial(value)
        _check_schema(defn, normalised)
    else:
        normalised = _normalize(key, value)

    row = await _row(tx.conn, scope, key)
    previous_value = json.loads(row["value"]) if row else None
    if key == MERGE_QUEUE_KEY and normalised["mode"] == "land" and not landing:
        _check_still_lands(previous_value or {}, normalised)
    if key in CHAIN_KEYS:
        from argus_api.tasks.execution_routes import validate_references

        await validate_references(
            tx.conn,
            ExecutionChains.model_validate(normalised),
            dsh_enabled=dsh_enabled,
        )
    if (
        key == DIFFICULTY_EXECUTORS_KEY
        and any("dsh" in chain for chain in normalised.values())
        and not is_dsh_enabled(dsh_enabled)
    ):
        raise ValidationFailedError(
            "dsh executor is disabled (set ARGUS_DSH_ENABLED=true on the API to enable)",
            code="dsh_disabled",
            details=[
                "difficulty.executors: dsh executor is disabled (ARGUS_DSH_ENABLED is not true)"
            ],
        )

    await tx.conn.execute(
        "INSERT INTO settings (scope, key, value, updated_at, updated_by)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT (scope, key) DO UPDATE SET value = excluded.value,"
        " updated_at = excluded.updated_at, updated_by = excluded.updated_by",
        (scope, key, json.dumps(normalised), ts(tx.now), actor),
    )
    await record(
        tx,
        actor,
        "settings",
        f"{scope}:{key}",
        "settings.changed",
        {"scope": scope, "key": key, "from": previous_value, "to": normalised},
    )
    if key == REVIEW_KEY:
        from argus_api.tasks import independent_review

        await independent_review.on_gate_changed(tx, actor)
    return await _setting(tx.conn, path, scope, key)


async def reset_setting(
    tx: Tx, path: Path, scope: str, key: str, actor: str
) -> SettingValue:
    defn = registry.definition(key)
    if defn is None:
        raise ValidationFailedError(f"unknown setting key: {key}", code="unknown_key")
    _check_scope(defn, scope)
    await _require_project(tx.conn, scope)

    if key == MODELS_KEY and scope == GLOBAL:
        model_policy._env()
        before = _models_from_file(path).value
        path.unlink(missing_ok=True)  # noqa: ASYNC240 - same as model_policy.restore_models
        after = _models_from_file(path)
        await record(
            tx,
            actor,
            "settings",
            f"{scope}:{key}",
            "settings.changed",
            {"scope": scope, "key": key, "from": before, "to": after.value},
        )
        return after

    row = await _row(tx.conn, scope, key)
    if row is None:
        # Already inheriting; still return the effective value.
        return await _setting(tx.conn, path, scope, key)
    previous = json.loads(row["value"])
    await tx.conn.execute(
        "DELETE FROM settings WHERE scope = ? AND key = ?", (scope, key)
    )
    after = await _setting(tx.conn, path, scope, key)
    await record(
        tx,
        actor,
        "settings",
        f"{scope}:{key}",
        "settings.changed",
        {"scope": scope, "key": key, "from": previous, "to": after.value},
    )
    if key == REVIEW_KEY:
        from argus_api.tasks import independent_review

        await independent_review.on_gate_changed(tx, actor)
    return after


async def ensure_project_exists(conn: aiosqlite.Connection, slug: str) -> None:
    """Raise NotFoundError when the project is missing (for route 404s)."""
    try:
        await _require_project(conn, slug)
    except NotFoundError:
        raise
