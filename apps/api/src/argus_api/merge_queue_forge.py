"""The merge queue's own access to the forge while it lands (docs/specs/merge-queue.spec.md
3.8): it reads what a merge depends on, merges, reads back, and posts the queue's status.

Every call uses the landing credential, never a project integration. A read answers None
when it did not get a complete, well-formed answer; nothing is guessed from one."""

import logging
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import httpx2 as httpx
from argus_core.delivery import Delivery, PrState

from argus_api.merge_queue_credentials import landing_login
from argus_api.secrets import SecretStore
from argus_api.tasks import delivery, forge_review
from argus_api.tasks.delivery import _FULL_SHA, PrRef, _repo_id, forge_client

log = logging.getLogger(__name__)

STATUS_CONTEXT = "argus/merge-queue"
READ_TIMEOUT_S = 15.0
MERGE_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class Pull:
    state: Literal["open", "closed", "merged"]
    head_sha: str
    base_ref: str
    author: str
    draft: bool = False
    fork: bool = False  # also when the forge does not prove it is not
    merge_sha: str | None = None  # only of a merged one


@dataclass(frozen=True)
class Commit:
    first_parent: str | None
    tree_sha: str


def _sha(value: Any) -> str | None:
    if isinstance(value, str) and _FULL_SHA.fullmatch(value):
        return value.lower()
    return None


class LandingForge:
    def __init__(
        self, secrets: SecretStore, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.secrets = secrets
        self.transport = transport
        # The last request, and why it gave no result. Read it right after a call that
        # returned none, before awaiting anything else.
        self.failed = ""

    def ready(self, project: str, ref: PrRef) -> bool:
        return landing_login(self.secrets, project, ref.host) is not None

    async def _call(
        self,
        project: str,
        ref: PrRef,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout_s: float = READ_TIMEOUT_S,
    ) -> tuple[int, Any] | None:
        login = landing_login(self.secrets, project, ref.host)
        request = f"{method} {path.partition('?')[0]}"
        if login is None:
            self.failed = f"{request}: no landing credential"
            return None
        base, headers, auth = forge_client(ref, login)
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=timeout_s, follow_redirects=False
            ) as client:
                res = await client.request(
                    method, base + path, headers=headers, auth=auth, json=body
                )
        except httpx.HTTPError as exc:
            self.failed = f"{request}: {type(exc).__name__}"
            log.warning("merge-queue: %s", self.failed)
            return None
        if res.is_success:
            self.failed = f"{request}: an answer that Argus cannot use"
        else:
            self.failed = delivery.refused(request, res)
            log.warning("merge-queue: %s", self.failed)
        try:
            return res.status_code, res.json() if res.content else None
        except ValueError:
            return res.status_code, None

    async def _read(self, project: str, ref: PrRef, path: str) -> Any:
        got = await self._call(project, ref, "GET", path)
        return got[1] if got and got[0] == 200 else None

    async def pull(self, project: str, ref: PrRef) -> Pull | None:
        item = await self._read(project, ref, f"/pulls/{ref.number}")
        try:
            merged = item.get("merged") is True or item.get("merged_at") is not None
            state = "merged" if merged else item["state"]
            head, base = _sha(item["head"]["sha"]), item["base"]["ref"]
            author = item["user"]["login"]
        except (AttributeError, KeyError, TypeError):
            return None
        if state not in ("open", "closed", "merged") or head is None:
            return None
        if not isinstance(base, str) or not isinstance(author, str):
            return None
        return Pull(
            state,
            head,
            base,
            author,
            draft=item.get("draft") is True,
            fork=(repo := _repo_id(item["head"])) is None
            or repo != _repo_id(item["base"]),
            merge_sha=_sha(item.get("merge_commit_sha")) if merged else None,
        )

    async def tip(self, project: str, ref: PrRef, branch: str) -> str | None:
        item = await self._read(project, ref, f"/branches/{quote(branch, safe='/')}")
        commit = item.get("commit") if isinstance(item, dict) else None
        if not isinstance(commit, dict):
            return None
        return _sha(commit.get("sha") or commit.get("id"))  # GitHub, Gitea

    async def commit(self, project: str, ref: PrRef, sha: str) -> Commit | None:
        item = await self._read(project, ref, f"/git/commits/{sha}")
        try:
            tree = _sha((item.get("tree") or item["commit"]["tree"])["sha"])
            parents = [_sha(p["sha"]) for p in item["parents"]]
        except (AttributeError, KeyError, TypeError):
            return None
        if tree is None or None in parents:
            return None
        return Commit(parents[0] if parents else None, tree)

    async def approved(
        self, project: str, ref: PrRef, pull: Pull, approvers: list[str]
    ) -> bool | None:
        """Whether an approver other than the author approves exactly `pull.head_sha`.
        The last approval or request for changes of each person counts."""
        allowed = {a.lower() for a in approvers} - {pull.author.lower()}
        if not allowed:
            return False

        async def read(path: str) -> Any:
            return await self._read(project, ref, path)

        items = await forge_review.pages(
            read, f"/pulls/{ref.number}/reviews", ref.provider == "github"
        )
        facts = forge_review.reviews(items, pull.head_sha, pull.author)
        return bool(allowed.intersection(facts.approved_by)) if facts else None

    async def gates(self, project: str, ref: PrRef) -> Delivery | None:
        """Uncached CI and review evidence with the queue's own credential."""
        login = landing_login(self.secrets, project, ref.host)
        checker = delivery.PrChecker(self.secrets, self.transport)
        snap = await checker._fetch_all(ref, login, landing=True)
        if (
            snap.pr_state is PrState.UNKNOWN
            or snap.partial
            or snap.landing_reviews is None
        ):
            what = ", ".join(snap.partial) or "the pull request"
            self.failed = "; ".join(checker.failed) or f"incomplete: {what}"
            log.warning("merge-queue: %s", self.failed)
            return None
        return delivery.project_delivery(ref, snap)

    async def merge(
        self, project: str, ref: PrRef, head_sha: str, style: str
    ) -> int | None:
        """The HTTP status of one merge call pinned to `head_sha`; None when its outcome
        is unknown. Only a read-back says what happened."""
        if ref.provider == "github":
            method, body = "PUT", {"sha": head_sha, "merge_method": style}
        else:
            method, body = "POST", {"Do": style, "head_commit_id": head_sha}
        got = await self._call(
            project, ref, method, f"/pulls/{ref.number}/merge", body, MERGE_TIMEOUT_S
        )
        return got[0] if got else None

    async def post_status(
        self, project: str, ref: PrRef, sha: str, *, passed: bool, text: str
    ) -> bool:
        body = {
            "context": STATUS_CONTEXT,
            "state": "success" if passed else "failure",
            "description": text[:140],
        }
        got = await self._call(project, ref, "POST", f"/statuses/{sha}", body)
        return got is not None and got[0] == 201
