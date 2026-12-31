"""The merge queue's own forge tokens (docs/specs/merge-queue.spec.md 3.4, 3.8).

Per project, a read-only one to check out with and one to merge with, apart from the
forge integration that workers receive. They live only in the secret store, bound to the
repository's host; no worker route returns them and an instance export does not carry
them."""

import base64
from typing import Literal

import httpx2 as httpx
from argus_core.accounts import repository_provider
from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from argus_api.db import Database
from argus_api.deps import AdminDep, DbDep, SecretsDep
from argus_api.errors import ValidationFailedError
from argus_api.events import record
from argus_api.knowledge import service as knowledge
from argus_api.secrets import SecretStore
from argus_api.tasks import delivery

router = APIRouter(tags=["merge-queue"])

Use = Literal["checkout", "landing"]
CHECK_TIMEOUT_S = 10.0


class QueueCredentialWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Gitea needs the token's user name; GitHub takes none.
    username: str | None = Field(default=None, pattern=r"^[^\s:]{1,200}$")
    token: SecretStr = Field(min_length=1, max_length=4096)


class QueueCredential(BaseModel):
    """What is stored, never the token."""

    configured: bool
    host: str | None = None
    username: str | None = None


def _name(use: Use, project: str) -> str:
    return f"merge-queue-{use}-{project}"


def _login(
    store: SecretStore, use: Use, project: str, host: str
) -> tuple[str, str] | None:
    value = store.get(_name(use, project))
    if value is None or value.get("host") != host:
        return None
    return value.get("username") or "x-access-token", value["token"]


def basic_auth(store: SecretStore, project: str, host: str) -> str | None:
    """The Basic credentials to check out from `host`, or None (anonymous)."""
    login = _login(store, "checkout", project, host)
    return base64.b64encode(":".join(login).encode()).decode() if login else None


def landing_login(
    store: SecretStore, project: str, host: str
) -> tuple[str, str] | None:
    """(username, token) to merge with on `host`. Only the queue loop asks for it."""
    return _login(store, "landing", project, host)


async def _check_landing(
    repo: tuple[str, str, str],
    login: tuple[str, str],
    transport: httpx.AsyncBaseTransport | None,
) -> None:
    """Refuse a token that cannot make the reads every merge depends on (3.8). What it
    may write shows only when the queue writes."""
    base, headers, auth = delivery.forge_client(delivery.PrRef(*repo, 0), login)

    def refuse(why: str) -> ValidationFailedError:
        return ValidationFailedError(
            f"the landing token was not stored: {why}", code="landing_token_refused"
        )

    async with httpx.AsyncClient(
        transport=transport, timeout=CHECK_TIMEOUT_S, follow_redirects=False
    ) as client:
        for path in ("", "/pulls", "/issues/comments"):
            request = f"GET {path or 'the repository'}"
            try:
                res = await client.get(base + path, headers=headers, auth=auth)
            except httpx.HTTPError as exc:
                raise refuse(f"{request}: {type(exc).__name__}") from exc
            if res.status_code != 200:
                raise refuse(delivery.refused(request, res))
            if path:
                continue
            try:
                push = res.json()["permissions"]["push"]
            except (ValueError, KeyError, TypeError):
                push = None  # not disclosed
            if push is False:
                raise refuse("its account may not push to the repository")


async def _get(
    db: Database, secrets: SecretStore, use: Use, slug: str
) -> QueueCredential:
    async with db.read() as conn:
        await knowledge.get_project(conn, slug)
    value = secrets.get(_name(use, slug))
    if value is None:
        return QueueCredential(configured=False)
    return QueueCredential(
        configured=True, host=value.get("host"), username=value.get("username")
    )


async def _put(
    db: Database,
    secrets: SecretStore,
    use: Use,
    slug: str,
    body: QueueCredentialWrite,
    actor: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> QueueCredential:
    async with db.read() as conn:
        await knowledge.get_project(conn, slug)
        repo = (await delivery.repositories(conn)).get(slug)
    if repo is None:
        raise ValidationFailedError(
            "the project has no repository", code="project_repository_missing"
        )
    token = body.token.get_secret_value()
    if any(c.isspace() for c in token):
        raise ValidationFailedError("the token must not contain whitespace")
    if (repository_provider(repo[0]) == "github") == (body.username is not None):
        raise ValidationFailedError(
            "username is required for a Gitea repository and refused for GitHub"
        )
    if use == "landing":
        await _check_landing(
            repo, (body.username or "x-access-token", token), transport
        )
    await secrets.put(
        _name(use, slug), {"host": repo[0], "username": body.username, "token": token}
    )
    await _event(db, actor, slug, use, "set")
    return QueueCredential(configured=True, host=repo[0], username=body.username)


async def _delete(
    db: Database, secrets: SecretStore, use: Use, slug: str, actor: str
) -> QueueCredential:
    async with db.read() as conn:
        await knowledge.get_project(conn, slug)
    if secrets.get(_name(use, slug)) is not None:
        await secrets.delete(_name(use, slug))
        await _event(db, actor, slug, use, "removed")
    return QueueCredential(configured=False)


async def _event(db: Database, actor: str, project: str, use: Use, what: str) -> None:
    async with db.write() as tx:
        kind = f"merge_queue.{use}_credential_{what}"
        await record(tx, actor, "project", project, kind)


@router.get("/projects/{slug}/merge-queue/checkout-credential")
async def get_checkout_credential(
    slug: str, db: DbDep, secrets: SecretsDep, _: AdminDep
) -> QueueCredential:
    return await _get(db, secrets, "checkout", slug)


@router.put("/projects/{slug}/merge-queue/checkout-credential")
async def put_checkout_credential(
    slug: str,
    body: QueueCredentialWrite,
    db: DbDep,
    secrets: SecretsDep,
    caller: AdminDep,
) -> QueueCredential:
    """Store or replace the read-only token the merge queue checks out with. It is
    bound to the host of the project's repository. Use a token that can only read."""
    return await _put(db, secrets, "checkout", slug, body, caller.actor)


@router.delete("/projects/{slug}/merge-queue/checkout-credential")
async def delete_checkout_credential(
    slug: str, db: DbDep, secrets: SecretsDep, caller: AdminDep
) -> QueueCredential:
    """Forget the token; the next checkout is anonymous."""
    return await _delete(db, secrets, "checkout", slug, caller.actor)


@router.get("/projects/{slug}/merge-queue/landing-credential")
async def get_landing_credential(
    slug: str, db: DbDep, secrets: SecretsDep, _: AdminDep
) -> QueueCredential:
    return await _get(db, secrets, "landing", slug)


@router.put("/projects/{slug}/merge-queue/landing-credential")
async def put_landing_credential(
    slug: str,
    body: QueueCredentialWrite,
    db: DbDep,
    secrets: SecretsDep,
    caller: AdminDep,
) -> QueueCredential:
    """Store or replace the token the merge queue merges and posts its status with,
    bound to the host of the project's repository. Use one made only for the queue, not
    the token of the project's forge integration. On Gitea it needs the scopes
    `write:repository` and `read:issue`. It is tried against the repository first, and
    refused (422 `landing_token_refused`) when a read that a merge needs fails."""
    return await _put(db, secrets, "landing", slug, body, caller.actor)


@router.delete("/projects/{slug}/merge-queue/landing-credential")
async def delete_landing_credential(
    slug: str, db: DbDep, secrets: SecretsDep, caller: AdminDep
) -> QueueCredential:
    """Forget the token; the queue can no longer merge."""
    return await _delete(db, secrets, "landing", slug, caller.actor)
