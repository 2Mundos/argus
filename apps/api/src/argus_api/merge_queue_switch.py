"""Turning landing on and back to shadow (docs/specs/merge-queue.spec.md 3.7, 3.8).

It is an act of its own, not a write of the setting: a person who goes ahead before the
evidence is there gives a reason, and that is recorded."""

from pathlib import Path

import aiosqlite
from argus_core.settings import MergeQueueSetting
from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from argus_api import merge_queue as mq
from argus_api.config import Settings
from argus_api.db import Tx
from argus_api.deps import AdminDep, DbDep, SecretsDep, SettingsDep
from argus_api.errors import ConflictError
from argus_api.events import record
from argus_api.knowledge import service as knowledge
from argus_api.merge_queue_credentials import landing_login
from argus_api.merge_queue_view import INFRA_MAX_PERCENT, evidence
from argus_api.secrets import SecretStore
from argus_api.settings import service as settings_svc
from argus_api.tasks import delivery

router = APIRouter(tags=["merge-queue"])


class MergeQueueLanding(BaseModel):
    on: bool
    # Has to be put right before landing can be turned on.
    missing: list[str]
    # What shadow has not shown yet; turning it on anyway needs a reason.
    unmet: list[str]


class LandingWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=1000)


async def _missing(
    conn: aiosqlite.Connection,
    project: str,
    setting: MergeQueueSetting | None,
    settings: Settings,
    secrets: SecretStore,
) -> list[str]:
    found = []
    if setting is None:
        found.append("the merge queue is off; it runs in shadow first")
    elif setting.merge_style is None:
        found.append("the setting has no merge_style")
    repo = (await delivery.repositories(conn)).get(project)
    if repo is None:
        found.append("the project has no repository")
    elif landing_login(secrets, project, repo[0]) is None:
        found.append(f"no landing credential is stored for {repo[0]}")
    if settings.credential_proxy_bind is None:
        found.append(
            "the credential proxy is off, so nothing keeps workers from merging"
        )
    review = await settings_svc.get_review(conn, settings.model_policy_path, project)
    if review.mode == "off":
        # A worker has no way to ask the queue yet; only an approval does.
        found.append("review.independent is off, so no pull request would be queued")
    return found


async def _unmet(
    conn: aiosqlite.Connection, project: str, setting: MergeQueueSetting
) -> list[str]:
    seen = await evidence(conn, project, mq.checks_digest(setting))
    found = []
    if seen.verified < seen.verified_needed:
        found.append(
            f"{seen.verified} of {seen.verified_needed} entries are verified with the"
            " current checks"
        )
    if seen.without_cause:
        found.append(f"{seen.without_cause} recent rejections have no recorded cause")
    if seen.caused_by_verifier:
        found.append(
            f"{seen.caused_by_verifier} recent rejections were the verifier's fault"
        )
    if seen.infra_errors * 100 >= seen.infra_window * INFRA_MAX_PERCENT:
        found.append(
            f"{seen.infra_errors} of the last {seen.infra_window} runs ended in an"
            f" infrastructure error, not under {INFRA_MAX_PERCENT}%"
        )
    policy = await settings_svc.get_review_policy(conn, project)
    if policy.mode != "enforce" or not (
        policy.default == "human" or any(r.tier == "human" for r in policy.rules)
    ):
        found.append(
            "no enforced review.policy sends changes to the files the checks read to a"
            " person, so a pull request can weaken its own checks"
        )
    return found


async def status(
    conn: aiosqlite.Connection, project: str, settings: Settings, secrets: SecretStore
) -> MergeQueueLanding:
    await knowledge.get_project(conn, project)
    setting = (await settings_svc.merge_queues(conn)).get(project)
    return MergeQueueLanding(
        on=setting is not None and setting.mode == "land",
        missing=await _missing(conn, project, setting, settings, secrets),
        unmet=await _unmet(conn, project, setting) if setting else [],
    )


async def _set_mode(
    tx: Tx, path: Path, project: str, setting: MergeQueueSetting, mode: str, actor: str
) -> None:
    value = {**setting.model_dump(mode="json"), "mode": mode}
    await settings_svc.put_setting(
        tx, path, project, settings_svc.MERGE_QUEUE_KEY, value, actor, landing=True
    )


async def turn_on(
    tx: Tx,
    project: str,
    settings: Settings,
    secrets: SecretStore,
    reason: str | None,
    actor: str,
) -> None:
    now = await status(tx.conn, project, settings, secrets)
    if now.on:
        raise ConflictError("the merge queue of this project already lands")
    if now.missing:
        raise ConflictError(
            "landing cannot be turned on: " + "; ".join(now.missing),
            code="landing_not_ready",
            details=now.missing,
        )
    reason = (reason or "").strip() or None
    if now.unmet and reason is None:
        raise ConflictError(
            "shadow has not shown enough; give a reason to go ahead: "
            + "; ".join(now.unmet),
            code="landing_needs_reason",
            details=now.unmet,
        )
    setting = (await settings_svc.merge_queues(tx.conn))[project]
    await _set_mode(tx, settings.model_policy_path, project, setting, "land", actor)
    data = {"unmet": now.unmet, "reason": reason}
    await record(tx, actor, "project", project, "merge_queue.landing_on", data)


async def turn_off(tx: Tx, project: str, settings: Settings, actor: str) -> None:
    await knowledge.get_project(tx.conn, project)
    setting = (await settings_svc.merge_queues(tx.conn)).get(project)
    if setting is None or setting.mode != "land":
        raise ConflictError("the merge queue of this project does not land")
    await _set_mode(tx, settings.model_policy_path, project, setting, "shadow", actor)
    await record(tx, actor, "project", project, "merge_queue.landing_off")


@router.get("/projects/{slug}/merge-queue/landing")
async def get_landing(
    slug: str, db: DbDep, settings: SettingsDep, secrets: SecretsDep, _: AdminDep
) -> MergeQueueLanding:
    """Whether the queue merges, and what stands in the way of turning it on."""
    async with db.read() as conn:
        return await status(conn, slug, settings, secrets)


@router.post("/projects/{slug}/merge-queue/landing")
async def turn_landing_on(
    slug: str,
    body: LandingWrite,
    db: DbDep,
    settings: SettingsDep,
    secrets: SecretsDep,
    caller: AdminDep,
) -> MergeQueueLanding:
    """Let the queue merge approved pull requests into its base. Nothing may be
    `missing`; with anything `unmet` a reason is required and recorded. The forge has to
    require the status `argus/merge-queue` instead of the checks the queue replaces."""
    async with db.write() as tx:
        await turn_on(tx, slug, settings, secrets, body.reason, caller.actor)
        return await status(tx.conn, slug, settings, secrets)


@router.delete("/projects/{slug}/merge-queue/landing")
async def turn_landing_off(
    slug: str, db: DbDep, settings: SettingsDep, secrets: SecretsDep, caller: AdminDep
) -> MergeQueueLanding:
    """Back to shadow. Only a merge call already sent can still land."""
    async with db.write() as tx:
        await turn_off(tx, slug, settings, caller.actor)
        return await status(tx.conn, slug, settings, secrets)
