"""The merge queue's own checkout credential (docs/specs/merge-queue.spec.md 3.4).

A read-only forge token per project, apart from the forge integration that workers
receive. It lives only in the secret store, bound to the repository's host; no worker
route returns it and an instance export does not carry it."""

import base64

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


class CheckoutCredentialWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Gitea needs the token's user name; GitHub takes none.
    username: str | None = Field(default=None, pattern=r"^[^\s:]{1,200}$")
    token: SecretStr = Field(min_length=1, max_length=4096)


class CheckoutCredential(BaseModel):
    """What is stored, never the token."""

    configured: bool
    host: str | None = None
    username: str | None = None


def _name(project: str) -> str:
    return f"merge-queue-checkout-{project}"


def basic_auth(store: SecretStore, project: str, host: str) -> str | None:
    """The Basic credentials for `host`, or None (an anonymous checkout)."""
    value = store.get(_name(project))
    if value is None or value.get("host") != host:
        return None
    user = value.get("username") or "x-access-token"
    return base64.b64encode(f"{user}:{value['token']}".encode()).decode()


async def _event(db: Database, actor: str, project: str, what: str) -> None:
    async with db.write() as tx:
        await record(tx, actor, "project", project, f"merge_queue.checkout_{what}")


@router.get("/projects/{slug}/merge-queue/checkout-credential")
async def get_checkout_credential(
    slug: str, db: DbDep, secrets: SecretsDep, _: AdminDep
) -> CheckoutCredential:
    async with db.read() as conn:
        await knowledge.get_project(conn, slug)
    value = secrets.get(_name(slug))
    if value is None:
        return CheckoutCredential(configured=False)
    return CheckoutCredential(
        configured=True, host=value.get("host"), username=value.get("username")
    )


@router.put("/projects/{slug}/merge-queue/checkout-credential")
async def put_checkout_credential(
    slug: str,
    body: CheckoutCredentialWrite,
    db: DbDep,
    secrets: SecretsDep,
    caller: AdminDep,
) -> CheckoutCredential:
    """Store or replace the read-only token the merge queue checks out with. It is
    bound to the host of the project's repository. Use a token that can only read."""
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
    await secrets.put(
        _name(slug), {"host": repo[0], "username": body.username, "token": token}
    )
    await _event(db, caller.actor, slug, "credential_set")
    return CheckoutCredential(configured=True, host=repo[0], username=body.username)


@router.delete("/projects/{slug}/merge-queue/checkout-credential")
async def delete_checkout_credential(
    slug: str, db: DbDep, secrets: SecretsDep, caller: AdminDep
) -> CheckoutCredential:
    """Forget the token; the next checkout is anonymous."""
    async with db.read() as conn:
        await knowledge.get_project(conn, slug)
    if secrets.get(_name(slug)) is not None:
        await secrets.delete(_name(slug))
        await _event(db, caller.actor, slug, "credential_removed")
    return CheckoutCredential(configured=False)
