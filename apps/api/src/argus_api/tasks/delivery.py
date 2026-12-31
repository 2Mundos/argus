"""Pull-request delivery projection (docs/specs/task-delivery.spec.md).

Read-only. References are taken only from structured artifacts and unambiguous
text; a bare number needs the repository the project proves. The forge calls
(Gitea, or GitHub for github.com) use the project's forge integration,
stay outside write transactions, coalesce per PR, and never invent green on
partial failure. Existing Delivery top-level fields are preserved; additive
fields carry exact-head checks, mergeability, review evidence, checklist and
authorization separately.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

import aiosqlite
import httpx2 as httpx
from argus_core.accounts import repository_provider
from argus_core.continuation import (
    ArtifactKind,
    ContinuationArtifact,
    ContinuationProvenance,
    ItemStatus,
)
from argus_core.delivery import (
    AUTH_NOTES,
    MERGED_PENDING_REVIEW,
    AcceptBlocked,
    CheckState,
    Delivery,
    DeliveryAuthorization,
    DeliveryCheck,
    DeliveryChecklist,
    DeliveryReviewEvidence,
    DeliveryTask,
    FactOrigin,
    IndependentReviewSummary,
    MergeFact,
    PrState,
    RequiredGates,
    ShaFact,
)
from argus_core.fleet import validate_repository_url
from argus_core.goals import (
    SPEC_LIST_MAX_ITEMS,
    SPEC_LIST_MAX_TREE_SCAN,
    SPEC_MAX_BYTES,
    SPEC_STATUS_CONCURRENCY,
    SPEC_STATUS_MAX_TOTAL_BYTES,
)
from argus_core.tasks import Deliverable, Task, TaskState

from argus_api.db import utcnow
from argus_api.fleet import service as fleet
from argus_api.goals.markdown import is_status_document
from argus_api.secrets import SecretStore, ref_name
from argus_api.tasks import forge_review

log = logging.getLogger(__name__)

TIMEOUT_S = 5.0
OVERALL_BUDGET_S = 8.0
CACHE_S = 15.0
# A PR read that failed (`unknown`) is reused only briefly: enough to collapse a burst,
# short enough that a transient timeout is not the answer for the whole CACHE_S.
UNKNOWN_CACHE_S = 1.0
# The first PR read gives up connecting early so a resolver stall (~5 s measured) leaves
# time in OVERALL_BUDGET_S for one retry; the retry gets the full TIMEOUT_S.
FIRST_CONNECT_S = 3.0
TEXT_CAP = 20_000
CHECK_CAP = 50
REVIEW_CAP = 20
LIST_CAP = 50  # PRs per page of the list that finds a task's own (Gitea's default max)
LIST_PAGES = 10  # pages read at most; a list longer than that is not read in full
STATUS_PAGE = 50  # Gitea commit-status history page size (matches CHECK_CAP)
STATUS_PAGES = (
    10  # pages of status history read at most; a longer history is incomplete
)
TREE_PAGE = 1000  # entries per page of a recursive tree (Gitea's default max)
TREE_PAGES = SPEC_LIST_MAX_TREE_SCAN // TREE_PAGE
DESC_CAP = 200
FILES_PAGE = 100  # changed files per page of the PR files read
FILES_CAP = 300  # more changed files than this and the list is unknown
PENDING_IDS_CAP = 20

_URL = re.compile(
    r"https://[^\s/<>()\[\]\"']+/[^\s/<>()\[\]\"']+/[^\s/<>()\[\]\"']+/pulls?/(\d{1,9})(?![\w/])"
)
_SHA = re.compile(r"^[0-9a-f]{7,64}$", re.IGNORECASE)
_FULL_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$", re.IGNORECASE)

_FAILED_CONCLUSIONS = frozenset(
    {
        "failure",
        "timed_out",
        "cancelled",
        "action_required",
        "startup_failure",
        "stale",
    }
)


@dataclass(frozen=True)
class PrRef:
    host: str
    owner: str
    repo: str
    number: int

    @property
    def provider(self) -> str:
        return repository_provider(self.host)

    @property
    def url(self) -> str:
        pulls = "pull" if self.provider == "github" else "pulls"
        return f"https://{self.host}/{self.owner}/{self.repo}/{pulls}/{self.number}"


@dataclass
class ForgeSnapshot:
    """Everything one forge read produced for a PR (cached)."""

    pr_state: PrState
    merged_at: datetime | None
    created_at: datetime | None = None  # when the forge says the PR was created
    head_sha: str | None = None
    head_ref: str | None = None
    merge_sha: str | None = None  # the merge commit, when the forge reports one
    base_sha: str | None = None
    base_ref: str | None = None
    mergeable: bool | None = None
    mergeable_state: str | None = None
    checks: list[DeliveryCheck] = field(default_factory=list)
    checks_combined: CheckState = CheckState.UNKNOWN
    required_contexts: list[str] | None = None  # None = unknown
    landing_reviews: forge_review.Reviews | None = None
    agentic_findings: int | None = None
    forge_review_count: int | None = None
    forge_reviews_for_head: int | None = None
    partial: list[str] = field(default_factory=list)
    checked_at: datetime = field(default_factory=utcnow)


@dataclass(frozen=True)
class OpenPr:
    """One open PR as the merge queue sees it (merge queue spec 3.2)."""

    ref: PrRef
    head_sha: str
    base_ref: str
    draft: bool
    fork: bool  # also when the forge does not prove the head is in this repository


@dataclass(frozen=True)
class ChangedFiles:
    """The forge's changed paths of one PR at one head (review policy spec 3.2).
    `paths` is None when unknown: the read failed or was partial, the PR has more
    than FILES_CAP files, or the head the forge reports is not `head_sha`. A renamed
    file contributes its new and its previous path."""

    head_sha: str | None
    paths: tuple[str, ...] | None


@dataclass(frozen=True)
class PrObservation:
    """Forge facts for one PR, including base/head for prerequisite evidence."""

    state: PrState
    merged_at: datetime | None
    checked_at: datetime
    base_ref: str | None
    head_sha: str | None


def parse_repository(url: str) -> tuple[str, str, str] | None:
    """`https://host/owner/repo[.git]` -> lowercase (host, owner, repo)."""
    parts = urlsplit(url)
    segs = [s for s in parts.path.split("/") if s]
    if parts.scheme != "https" or not parts.hostname or len(segs) != 2:
        return None
    repo = segs[1].removesuffix(".git")
    return parts.hostname.lower(), segs[0].lower(), repo.lower()


def canonical_repository_url(raw: str) -> str | None:
    """The HTTPS owner/repository URL for a proven identity; None for legacy garbage."""
    parts = urlsplit(raw)
    if parts.username or parts.password:
        return None
    if not (repo := parse_repository(raw)):
        return None
    host, owner, name = repo
    url = f"https://{host}/{owner}/{name}"
    try:
        validate_repository_url(url)
    except ValueError:
        return None
    return url


def canonical_identity(raw: str) -> tuple[str, str, str] | None:
    """The (host, owner, repo) of a repository value Argus can use: it must survive
    `canonical_repository_url` (HTTPS, no credentials, a real `owner/repo`). Every
    resolver of a project's repository goes through this, so a value one accepts
    (create, delivery) is one the others (claim, stats) accept too."""
    canonical = canonical_repository_url(raw)
    return parse_repository(canonical) if canonical else None


def _from_url(text: str, allowed: set[tuple[str, str, str]]) -> list[PrRef]:
    out = []
    for m in _URL.finditer(text):
        parts = urlsplit(m.group(0))
        segs = [s for s in parts.path.split("/") if s]
        repo = (parts.hostname or "").lower(), segs[0].lower(), segs[1].lower()
        if repo in allowed:  # a token is never sent to a host nobody configured
            out.append(PrRef(*repo, int(m.group(1))))
    return out


def url_ref(url: str, repo: tuple[str, str, str]) -> PrRef | None:
    """The PR a URL names when it is in this repository, else None."""
    found = _from_url(url, {repo})
    return found[0] if found else None


def extract(
    texts: list[str],
    artifacts: list[ContinuationArtifact],
    project_repo: tuple[str, str, str] | None,
    allowed: set[tuple[str, str, str]],
) -> PrRef | None:
    """The one PR the task delivers, or None. Only structured evidence binds: a PR
    artifact (kind `pr`, which a `pr_opened` milestone also records) wins, newest
    observation first; otherwise the text must carry exactly one distinct **full PR
    URL** in a configured repository. A bare `#N` in prose never nominates a PR, so a
    worker's note that mentions someone else's PR extracts nothing. Several different
    URLs without an artifact are ambiguous: nothing is guessed."""
    structured: list[tuple[datetime, PrRef]] = []
    for a in artifacts:
        if a.kind is not ArtifactKind.PR:
            continue
        found = _from_url(a.url or "", allowed)
        if not found and project_repo and a.ref.isdigit():
            found = [PrRef(*project_repo, int(a.ref))]
        structured += [(a.observed_at, r) for r in found[:1]]
    if structured:
        return max(structured, key=lambda s: s[0])[1]
    refs: set[PrRef] = set()
    for text in texts:
        refs.update(_from_url(text[:TEXT_CAP], allowed))
    return next(iter(refs)) if len(refs) == 1 else None


def declared_branch(task: Task) -> str | None:
    """The branch this task says it works on, from its newest branch artifact."""
    found = [
        a
        for a in (task.continuation.artifacts if task.continuation else [])
        if a.kind is ArtifactKind.BRANCH
    ]
    return max(found, key=lambda a: a.observed_at).ref if found else None


def orchestrator_bound(task: Task, ref: PrRef, snap: ForgeSnapshot) -> bool:
    """True when the orchestrator bound this PR to the task at the head the forge
    still shows. A binding follows a forge read and a named head, so the PR may sit
    on a sibling task's branch; a head that moved since is not what was bound."""
    return any(
        a.kind is ArtifactKind.PR
        and a.provenance is ContinuationProvenance.ORCHESTRATOR
        and a.ref == str(ref.number)
        and a.head_sha is not None
        and snap.head_sha == a.head_sha.lower()
        for a in (task.continuation.artifacts if task.continuation else [])
    )


async def follow_up_bound(
    conn: aiosqlite.Connection, task: Task, ref: PrRef, snap: ForgeSnapshot
) -> bool:
    """True when the orchestrator declared this task a follow-up of an earlier task's
    PR and the declaration still holds: the newest binding event for this PR names an
    original task of the same project that itself carries this PR, and the forge still
    shows the bound head and base. Anything else (prose, a worker's artifact, an
    unrelated binding, a moved head) is not a follow-up."""
    if not orchestrator_bound(task, ref, snap) or snap.base_ref is None:
        return False
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = 'task.pr_reconciled' ORDER BY id DESC",
        (task.id,),
    ) as cur:
        events = [json.loads(raw) for (raw,) in await cur.fetchall()]
    latest = next((d for d in events if d.get("url") == ref.url), None)
    if (
        latest is None
        or not latest.get("follow_up_of")
        or latest["follow_up_of"] == task.id
        or latest.get("head_sha") != snap.head_sha
        or latest.get("base_ref") != snap.base_ref
    ):
        return False
    return await original_holds_pr(
        conn, task.project, latest["follow_up_of"], ref, snap.created_at
    )


async def original_holds_pr(
    conn: aiosqlite.Connection,
    project: str,
    original_id: str,
    ref: PrRef,
    pr_created_at: datetime | None,
) -> bool:
    """True when `original_id` is a task of `project` whose own PR artifact is `ref`
    and which the PR does not predate: the PR is the original's own delivery, not
    another old PR the original was merely pointed at."""
    async with conn.execute(
        "SELECT project, continuation, created_at FROM tasks WHERE id = ?",
        (original_id,),
    ) as cur:
        row = await cur.fetchone()
    if row is None or row[0] != project or not row[1] or pr_created_at is None:
        return False
    born = datetime.fromisoformat(row[2])
    if born.tzinfo is None:
        born = born.replace(tzinfo=UTC)
    if pr_created_at < born:
        return False
    repos = await repositories(conn)
    for a in json.loads(row[1]).get("artifacts", []):
        if a.get("kind") != ArtifactKind.PR.value:
            continue
        found = _from_url(a.get("url") or "", set(repos.values()))
        if found and found[0] == ref:
            return True
    return False


def implausible(
    snap: ForgeSnapshot,
    task: Task,
    branch: str | None,
    *,
    bound: bool = False,
    follow_up: bool = False,
) -> str | None:
    """Why this PR cannot be the task's deliverable, or None when it can.

    A PR that existed before its task cannot be what the task delivered, and a PR
    whose head is not the branch the task declared belongs to other work, unless the
    orchestrator bound it at this head (`bound`). A verified follow-up (`follow_up`,
    from `follow_up_bound`) may also predate the task; a merge before it never counts. Both are decided from forge facts
    (`created_at`, `merged_at`, `head.ref`) and the task's own record, never from
    text."""
    since = task.created_at
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    if snap.created_at is not None and snap.created_at < since and not follow_up:
        return "predates_task"
    if snap.merged_at is not None and snap.merged_at < since:
        return "merged_before_task"
    if branch and snap.head_ref and snap.head_ref != branch and not bound:
        return "foreign_branch"
    return None


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


async def pool_repository_sets(
    conn: aiosqlite.Connection,
) -> dict[str, set[tuple[str, str, str]]]:
    """project -> every distinct repository identity the pools' allowlists name for it
    (invalid legacy values and `global` skipped). One pool read for all projects."""
    found: dict[str, set[tuple[str, str, str]]] = {}
    for pool in await fleet.list_pools(conn):
        options = pool.worker
        if options is None:
            continue
        for project, url in options.repositories.items():
            if project == "global":
                continue
            if repo := canonical_identity(url):
                found.setdefault(project, set()).add(repo)
    return found


async def repositories(conn: aiosqlite.Connection) -> dict[str, tuple[str, str, str]]:
    """project -> repository. A project's own record is authoritative; otherwise the
    pools' explicit allowlist, where a project the pools disagree on is dropped:
    the repository is not proven."""
    found = await pool_repository_sets(conn)
    proven = {p: next(iter(r)) for p, r in found.items() if len(r) == 1}
    async with conn.execute(
        "SELECT slug, repository_url FROM projects WHERE repository_url IS NOT NULL"
    ) as cur:
        for slug, url in await cur.fetchall():
            if slug == "global":
                continue
            if repo := canonical_identity(url):
                proven[slug] = repo
    return proven


async def project_repository_url(
    conn: aiosqlite.Connection, project: str
) -> str | None:
    """The URL a worker clones for `project`: its record, else the one URL every
    pool allowlist agrees on. None when unknown, and always for `global`."""
    if project == "global":
        return None
    async with conn.execute(
        "SELECT repository_url FROM projects WHERE slug = ?", (project,)
    ) as cur:
        row = await cur.fetchone()
    if row and row[0] and (url := canonical_repository_url(row[0])):
        return url
    return await pool_repository(conn, project)


async def pool_repository(conn: aiosqlite.Connection, project: str) -> str | None:
    """The one URL every pool allowlist that names `project` agrees on, else None."""
    if project == "global":
        return None
    repos = (await pool_repository_sets(conn)).get(project, set())
    if len(repos) != 1:
        return None
    host, owner, name = next(iter(repos))
    return f"https://{host}/{owner}/{name}"


async def reference(conn: aiosqlite.Connection, task: Task) -> PrRef | None:
    repos = await repositories(conn)
    texts = []
    if task.result:
        texts += [task.result.summary, *_strings(task.result.data)]
    texts += [task.progress_message or "", *_strings(task.progress_data)]
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " ORDER BY id DESC LIMIT 50",
        (task.id,),
    ) as cur:
        for (raw,) in await cur.fetchall():
            texts += _strings(json.loads(raw))
    artifacts = task.continuation.artifacts if task.continuation else []
    return extract(texts, artifacts, repos.get(task.project), set(repos.values()))


def task_reported_head(task: Task) -> str | None:
    """Best Argus-known head SHA for staleness comparison; never from forge.

    Follows the newest PR artifact (by observed_at, matching `extract`) so a
    replacement PR never inherits an older PR's head SHA."""
    if task.continuation:
        prs = [a for a in task.continuation.artifacts if a.kind is ArtifactKind.PR]
        if prs:
            newest = max(enumerate(prs), key=lambda p: (p[1].observed_at, p[0]))[1]
            if newest.head_sha and _SHA.fullmatch(newest.head_sha):
                return newest.head_sha.lower()
            return None
        commits = [
            a for a in task.continuation.artifacts if a.kind is ArtifactKind.COMMIT
        ]
        for a in sorted(commits, key=lambda c: c.observed_at, reverse=True):
            sha = a.head_sha or (a.ref if _SHA.fullmatch(a.ref) else None)
            if sha and _SHA.fullmatch(sha):
                return sha.lower()
    data = (task.result.data if task.result else None) or {}
    for key in ("head_sha", "sha", "commit"):
        val = data.get(key)
        if isinstance(val, str) and _SHA.fullmatch(val):
            return val.lower()
    return None


def allow_merge_from_input(task: Task) -> bool | None:
    """True only when input.delivery.allow_merge is boolean true; False when
    delivery object present without true; None when no delivery input."""
    raw = task.input
    if not isinstance(raw, dict):
        return None
    delivery = raw.get("delivery")
    if not isinstance(delivery, dict):
        return None
    return delivery.get("allow_merge") is True


def _normalize_status(state: str | None) -> CheckState:
    if not state:
        return CheckState.UNKNOWN
    s = state.lower()
    if s in ("success", "successful", "ok", "pass", "passed"):
        return CheckState.SUCCESS
    if s in ("pending", "running", "queued", "in_progress", "expected", "waiting"):
        return CheckState.PENDING
    if s in ("failure", "failed"):
        return CheckState.FAILURE
    if s in ("error", "errored"):
        return CheckState.ERROR
    if s in ("skipped", "neutral", "ignore"):
        return CheckState.SKIPPED
    if s in (
        "cancelled",
        "canceled",
        "timed_out",
        "action_required",
        "startup_failure",
    ):
        return CheckState.CANCELLED
    # Gitea `warning` and any other unrecognized value: unknown, never success.
    return CheckState.UNKNOWN


def _status_outcome(item: dict[str, Any], *, github: bool) -> str | None:
    """Provider-correct outcome field: GitHub `state`, Gitea `status` (not `state`)."""
    raw = item.get("state") if github else item.get("status")
    return raw if isinstance(raw, str) else None


def _status_recency(item: dict[str, Any]) -> tuple[bool, datetime, int]:
    """Sort key for latest-per-context: `(has_time, updated_at|created_at, id)`.

    Greater is newer. Response order is not authoritative; when times and ids tie,
    the caller keeps the first retained row.
    """
    when = _forge_time(item.get("updated_at")) or _forge_time(item.get("created_at"))
    raw_id = item.get("id")
    ident = raw_id if isinstance(raw_id, int) else -1
    return (when is not None, when or datetime.min.replace(tzinfo=UTC), ident)


def _status_sha_ok(item: dict[str, Any], head: str) -> bool:
    """False when the row names a SHA that is not the exact head (off-head)."""
    raw = item.get("sha")
    if raw is None:
        return True
    if not isinstance(raw, str) or not raw:
        return False
    return raw.lower() == head.lower()


def _check_run_state(run: dict[str, Any]) -> CheckState:
    status = (run.get("status") or "").lower()
    if status and status != "completed":
        return CheckState.PENDING
    conclusion = (run.get("conclusion") or "").lower()
    if conclusion in _FAILED_CONCLUSIONS:
        return CheckState.FAILURE if conclusion == "failure" else CheckState.CANCELLED
    if conclusion == "skipped" or conclusion == "neutral":
        return CheckState.SKIPPED
    if conclusion == "success":
        return CheckState.SUCCESS
    if not conclusion:
        return CheckState.UNKNOWN
    return CheckState.UNKNOWN


def combine_checks(checks: list[DeliveryCheck]) -> CheckState:
    if not checks:
        return CheckState.UNKNOWN
    states = [c.state for c in checks]
    if any(
        s in (CheckState.FAILURE, CheckState.ERROR, CheckState.CANCELLED)
        for s in states
    ):
        return CheckState.FAILURE
    if any(s is CheckState.PENDING for s in states):
        return CheckState.PENDING
    if any(s is CheckState.UNKNOWN for s in states):
        return CheckState.UNKNOWN
    # success and skipped only
    return CheckState.SUCCESS


def _truncate(text: str | None) -> str | None:
    if text is None:
        return None
    t = text.strip()
    if not t:
        return None
    return t if len(t) <= DESC_CAP else t[: DESC_CAP - 1] + "…"


def _forge_time(raw: Any) -> datetime | None:
    """A forge timestamp as an aware UTC datetime; None when absent or unparsable.
    A value without a zone is read as UTC so it can be compared to task times."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _head_branch(
    body: dict[str, Any], head: dict[str, Any], base: dict[str, Any], github: bool
) -> str | None:
    """The PR's head branch. Once a Gitea PR's head branch is deleted (as after a
    merge), Gitea reports `head.ref` as the PR's own `refs/pull/<number>/head` and
    keeps the branch name only in `head.label`; that label is the head branch when
    the head is this repository (`head.repo_id` is the base's), never a fork's."""
    ref = head.get("ref")
    if not isinstance(ref, str):
        return None
    label, head_repo, base_repo = (
        head.get("label"),
        head.get("repo_id"),
        base.get("repo_id"),
    )
    if (
        not github
        and ref == f"refs/pull/{body.get('number')}/head"
        and isinstance(label, str)
        and label
        and isinstance(head_repo, int)
        and head_repo > 0
        and head_repo == base_repo
    ):
        return label
    return ref


def _repo_id(side: Any) -> int | None:
    """The repository id of a PR's `head` or `base`: Gitea's `repo_id`, or `repo.id`."""
    if not isinstance(side, dict):
        return None
    repo = side.get("repo")
    found = side.get("repo_id") or (repo.get("id") if isinstance(repo, dict) else None)
    return found if type(found) is int and found > 0 else None


def _created_before(item: Any, since: datetime) -> bool:
    """A listed PR created before `since`; one without a readable date is not."""
    raw = item.get("created_at") if isinstance(item, dict) else None
    try:
        created = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return False
    return created is not None and created.tzinfo is not None and created < since


@dataclass(frozen=True)
class ForgeTreeEntry:
    """One regular Markdown file in a repository tree listing."""

    path: str
    size: int | None = None
    blob_sha: str | None = None


@dataclass(frozen=True)
class ForgeRefResult:
    """Resolved listing ref and exact commit (project-specs spec 3.2)."""

    ok: bool
    ref: str | None = None
    commit_sha: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class ForgeBlobResult:
    """Outcome of a bounded git-blob read used for spec status (project-specs spec 3.3)."""

    ok: bool
    content: str | None = None
    size: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class ForgeTreeResult:
    """Outcome of a bounded recursive tree listing (project-specs spec 3.1)."""

    ok: bool
    ref: str | None = None
    commit_sha: str | None = None
    entries: list[ForgeTreeEntry] = field(default_factory=list)
    truncated: bool = False
    error: str | None = None


@dataclass(frozen=True)
class ForgeFileResult:
    """Outcome of a bounded Markdown file-and-ref read via PrChecker (goals spec 3.1)."""

    ok: bool
    path: str
    ref: str | None = None
    commit_sha: str | None = None
    content: str | None = None
    error: str | None = None
    can_request_inspection_task: bool = False


def validate_spec_path(path: str) -> tuple[str | None, str | None]:
    """Validate a relative repository Markdown path: returns (normalized, error)."""
    raw = path.strip()
    if not raw or len(raw) > 500:
        return None, "spec path must be a non-empty relative Markdown path"
    if raw.startswith("/") or "\\" in raw or "?" in raw or "#" in raw:
        return (
            None,
            "spec path must be a relative path without leading slash, backslashes, query or fragment",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None, "spec path contains control characters"
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None, "spec path must not contain empty, '.' or '..' segments"
    normalized = "/".join(parts)
    if not normalized.lower().endswith((".md", ".markdown")):
        return None, "spec path must name a Markdown file (.md or .markdown)"
    return normalized, None


def forge_client(
    ref: PrRef, login: tuple[str, str]
) -> tuple[str, dict[str, str] | None, httpx.BasicAuth | None]:
    """(API URL of `ref`'s repository, headers, auth) for (username, token)."""
    github = ref.provider == "github"
    base = (
        f"https://api.github.com/repos/{ref.owner}/{ref.repo}"
        if github
        else f"https://{ref.host}/api/v1/repos/{ref.owner}/{ref.repo}"
    )
    headers = {"Authorization": f"Bearer {login[1]}"} if github else None
    basic = None if github else httpx.BasicAuth(*login)
    return base, headers, basic


def refused(request: str, res: httpx.Response) -> str:
    """`request` and the forge's own words for not answering it. Not trusted text."""
    try:
        body = res.json()
    except ValueError:
        body = None
    said = body.get("message") if isinstance(body, dict) else None
    why = f": {said[:200]}" if isinstance(said, str) and said else ""
    return f"{request}: HTTP {res.status_code}{why}"


class PrChecker:
    """Reads one PR and its exact-head checks from its forge. Concurrent reads of
    the same PR share one request and a result is reused for CACHE_S seconds."""

    def __init__(
        self,
        secrets: SecretStore,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.secrets = secrets
        self.transport = transport
        # Of a landing read: its reviews and comments that did not answer.
        self.failed: list[str] = []
        self._flight: dict[PrRef, asyncio.Task[ForgeSnapshot]] = {}
        self._cache: dict[PrRef, tuple[float, ForgeSnapshot]] = {}

    async def check(
        self, conn: aiosqlite.Connection, ref: PrRef
    ) -> tuple[PrState, datetime | None, datetime]:
        """Back-compat: pr_state, merged_at, checked_at."""
        snap = await self.snapshot(conn, ref)
        return snap.pr_state, snap.merged_at, snap.checked_at

    def _fresh(self, ref: PrRef) -> ForgeSnapshot | None:
        hit = self._cache.get(ref)
        if hit is None:
            return None
        ttl = UNKNOWN_CACHE_S if hit[1].pr_state == PrState.UNKNOWN else CACHE_S
        return hit[1] if time.monotonic() - hit[0] < ttl else None

    async def snapshot(
        self, conn: aiosqlite.Connection, ref: PrRef, *, fresh: bool = False
    ) -> ForgeSnapshot:
        if not fresh:
            hit = self._fresh(ref)
            if hit is not None:
                return hit
        login = await self.login(conn, ref)
        return await self.snapshot_resolved(ref, login, fresh=fresh)

    async def snapshot_resolved(
        self, ref: PrRef, login: tuple[str, str] | None, *, fresh: bool = False
    ) -> ForgeSnapshot:
        if fresh:
            return await self._fly(ref, login)
        hit = self._fresh(ref)
        if hit is not None:
            return hit
        flight = self._flight.get(ref)
        if flight is None:
            flight = asyncio.create_task(self._fly(ref, login))
            self._flight[ref] = flight
            flight.add_done_callback(lambda _: self._flight.pop(ref, None))
        return await asyncio.shield(flight)

    async def _fly(self, ref: PrRef, login: tuple[str, str] | None) -> ForgeSnapshot:
        """One read, cached before the flight ends: a caller that arrives after the
        flight is gone finds the cache, never an empty slot that starts a second read."""
        try:
            snap = await self._fetch_all(ref, login)
        except Exception:
            snap = ForgeSnapshot(pr_state=PrState.UNKNOWN, merged_at=None)
        self._cache[ref] = (time.monotonic(), snap)
        return snap

    async def inspect(self, conn: aiosqlite.Connection, ref: PrRef) -> PrObservation:
        snap = await self.snapshot(conn, ref)
        return PrObservation(
            snap.pr_state, snap.merged_at, snap.checked_at, snap.base_ref, snap.head_sha
        )

    async def inspect_resolved(
        self, ref: PrRef, login: tuple[str, str] | None
    ) -> PrObservation:
        snap = await self.snapshot_resolved(ref, login)
        return PrObservation(
            snap.pr_state, snap.merged_at, snap.checked_at, snap.base_ref, snap.head_sha
        )

    async def changed_files(
        self, conn: aiosqlite.Connection, ref: PrRef, head_sha: str
    ) -> ChangedFiles:
        """The PR's changed paths, read from the forge outside any write. Unknown
        (never a guess) on any failure or when the forge's head is not `head_sha`."""
        head = head_sha.lower()
        unknown = ChangedFiles(head, None)
        login = await self.login(conn, ref)
        if login is None:
            return unknown
        base, headers, basic = forge_client(ref, login)
        deadline = time.monotonic() + OVERALL_BUDGET_S
        github = ref.provider == "github"
        paths: list[str] = []
        files = 0
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=TIMEOUT_S, follow_redirects=False
            ) as client:
                for page in range(1, FILES_CAP // FILES_PAGE + 2):
                    query = (
                        f"per_page={FILES_PAGE}&page={page}"
                        if github
                        else f"limit={FILES_PAGE}&page={page}"
                    )
                    res = await self._get(
                        client,
                        f"{base}/pulls/{ref.number}/files?{query}",
                        headers,
                        basic,
                        deadline,
                    )
                    if res is None or res.status_code != 200:
                        return unknown
                    items = res.json()
                    if not isinstance(items, list):
                        return unknown
                    files += len(items)
                    if files > FILES_CAP:
                        return unknown
                    for item in items:
                        if not isinstance(item, dict) or not isinstance(
                            item.get("filename"), str
                        ):
                            return unknown
                        paths.append(item["filename"])
                        previous = item.get("previous_filename")
                        if isinstance(previous, str) and previous:
                            paths.append(previous)
                    if len(items) < FILES_PAGE:
                        break
                # The head is read after the files: a push in between is a mismatch.
                res = await self._get(
                    client, f"{base}/pulls/{ref.number}", headers, basic, deadline
                )
                if res is None or res.status_code != 200:
                    return unknown
                snap = self._parse_pr(res.json(), utcnow(), github)
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            return unknown
        if not snap.head_sha or snap.head_sha.lower() != head:
            return unknown
        return ChangedFiles(head, tuple(dict.fromkeys(paths)))

    async def head_in_merge(
        self, conn: aiosqlite.Connection, ref: PrRef, head_sha: str, merge_sha: str
    ) -> bool | None:
        """Whether `head_sha` is an ancestor of (or equal to) `merge_sha`, from the
        forge's own compare of `merge...head`: the head has nothing the merge lacks.
        None (never a guess) on any failure or an answer it cannot read."""
        login = await self.login(conn, ref)
        if login is None:
            return None
        base, headers, basic = forge_client(ref, login)
        deadline = time.monotonic() + OVERALL_BUDGET_S
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=TIMEOUT_S, follow_redirects=False
            ) as client:
                res = await self._get(
                    client,
                    f"{base}/compare/{merge_sha}...{head_sha}",
                    headers,
                    basic,
                    deadline,
                )
                if res is None or res.status_code != 200:
                    return None
                body = res.json()
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            return None
        if not isinstance(body, dict):
            return None
        status = body.get("status")  # GitHub
        if isinstance(status, str):
            if status in ("identical", "behind"):
                return True
            return False if status in ("ahead", "diverged") else None
        total = body.get("total_commits")  # Gitea: commits of head not in merge
        if isinstance(total, int) and not isinstance(total, bool):
            return total == 0
        return None

    async def login(
        self, conn: aiosqlite.Connection, ref: PrRef
    ) -> tuple[str, str] | None:
        """(username, token) of the forge integration of a project whose repository
        is `ref`'s, on `ref`'s host: a token never goes to another host or
        repository (forge integrations spec 3.5). None reads as `unknown`."""
        repo = (ref.host, ref.owner, ref.repo)
        projects = {p for p, r in (await repositories(conn)).items() if r == repo}
        async with conn.execute(
            "SELECT project, config, secret_ref FROM integrations WHERE kind = 'forge'"
            " AND state = 'active' AND validation != 'failed' ORDER BY project"
        ) as cur:
            rows = [r[1:] for r in await cur.fetchall() if r[0] in projects]
        for config, secret_ref in rows:
            config = json.loads(config)
            if config.get("host") != ref.host:
                continue
            name = ref_name(secret_ref)
            value = self.secrets.get(name) if name else None
            if value and isinstance(value.get("token"), str):
                return str(config.get("username") or ""), value["token"]
        return None

    async def _get(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str] | None,
        auth: httpx.BasicAuth | None,
        deadline: float,
    ) -> httpx.Response | None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            return await client.get(
                url,
                headers=headers,
                auth=auth,
                timeout=min(TIMEOUT_S, remaining),
            )
        except (httpx.HTTPError, ValueError, TypeError):
            return None

    async def _get_pr(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str] | None,
        auth: httpx.BasicAuth | None,
        deadline: float,
    ) -> tuple[httpx.Response | None, str | None]:
        """The PR read: one retry after a timeout or connect error while budget
        remains, never after a status. Returns the response or a failure reason class."""
        reason: str | None = None
        for attempt in (0, 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, reason or "timeout"
            timeout = httpx.Timeout(min(TIMEOUT_S, remaining))
            if attempt == 0:
                timeout = httpx.Timeout(
                    min(TIMEOUT_S, remaining),
                    connect=min(FIRST_CONNECT_S, remaining),
                )
            try:
                return (
                    await client.get(url, headers=headers, auth=auth, timeout=timeout),
                    None,
                )
            except (httpx.ConnectTimeout, httpx.ReadTimeout):
                reason = "timeout"
            except httpx.ConnectError:
                reason = "connect_error"
            except (httpx.HTTPError, ValueError, TypeError):
                return None, "connect_error"
        return None, reason

    async def _fetch_all(
        self, ref: PrRef, login: tuple[str, str] | None, *, landing: bool = False
    ) -> ForgeSnapshot:
        checked_at = utcnow()
        if login is None:
            self._log_unknown(ref, "no_login")
            return ForgeSnapshot(
                pr_state=PrState.UNKNOWN, merged_at=None, checked_at=checked_at
            )
        base, headers, basic = forge_client(ref, login)
        deadline = time.monotonic() + OVERALL_BUDGET_S
        partial: list[str] = []
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=TIMEOUT_S, follow_redirects=False
            ) as client:
                res, reason = await self._get_pr(
                    client, f"{base}/pulls/{ref.number}", headers, basic, deadline
                )
                if res is None or res.status_code != 200:
                    status = f"status:{res.status_code}" if res is not None else None
                    self._log_unknown(ref, status or reason or "timeout")
                    return ForgeSnapshot(
                        pr_state=PrState.UNKNOWN,
                        merged_at=None,
                        partial=["pr"],
                        checked_at=checked_at,
                    )
                body = res.json()
                snap = self._parse_pr(body, checked_at, ref.provider == "github")
                head = snap.head_sha
                if not head:
                    partial.append("head")
                    snap.partial = partial
                    return snap
                await self._fill_statuses(
                    client, base, headers, basic, ref, head, snap, partial, deadline
                )
                if ref.provider == "github":
                    await self._fill_check_runs(
                        client, base, headers, basic, head, snap, partial, deadline
                    )
                await self._fill_required(
                    client, base, headers, basic, ref, snap, partial, deadline
                )
                if landing:

                    async def read(path: str) -> Any:
                        response = await self._get(
                            client, base + path, headers, basic, deadline
                        )
                        if response is not None and response.status_code == 200:
                            return response.json()
                        request = f"GET {path.partition('?')[0]}"
                        self.failed.append(
                            refused(request, response)
                            if response is not None
                            else f"{request}: no answer in time"
                        )
                        return None

                    github = ref.provider == "github"
                    author = (body.get("user") or {}).get("login")
                    items = await forge_review.pages(
                        read, f"/pulls/{ref.number}/reviews", github
                    )
                    if isinstance(author, str) and author:
                        snap.landing_reviews = forge_review.reviews(items, head, author)
                    if snap.landing_reviews is None:
                        partial.append("reviews")
                    else:
                        snap.forge_review_count = snap.landing_reviews.total
                        snap.forge_reviews_for_head = snap.landing_reviews.for_head
                    comments = await forge_review.pages(
                        read, f"/issues/{ref.number}/comments", github
                    )
                    if comments is None:
                        partial.append("review_comments")
                    else:
                        snap.agentic_findings = forge_review.findings(comments, head)
                else:
                    await self._fill_reviews(
                        client, base, headers, basic, ref, head, snap, partial, deadline
                    )
                snap.partial = partial
                # Incomplete Gitea status history (truncated_checks) never projects success.
                if (ref.provider != "github" and "truncated_checks" in partial) or (
                    not snap.checks
                    and ("statuses" in partial or "check_runs" in partial)
                ):
                    snap.checks_combined = CheckState.UNKNOWN
                else:
                    snap.checks_combined = combine_checks(snap.checks)
                # Mark required on checks when gates are known.
                if snap.required_contexts is not None:
                    req = set(snap.required_contexts)
                    for c in snap.checks:
                        c.required = c.name in req
                return snap
        except (
            httpx.HTTPError,
            ValueError,
            AttributeError,
            TypeError,
            json.JSONDecodeError,
        ):
            log.info("pr state unavailable for %s", ref.url)
            return ForgeSnapshot(
                pr_state=PrState.UNKNOWN, merged_at=None, checked_at=checked_at
            )

    @staticmethod
    def _log_unknown(ref: PrRef, reason: str) -> None:
        log.warning(
            "pr state unknown reason=%s host=%s pr=%s/%s#%s",
            reason,
            ref.host,
            ref.owner,
            ref.repo,
            ref.number,
        )

    async def list_since(
        self, conn: aiosqlite.Connection, repo: tuple[str, str, str], since: datetime
    ) -> list[tuple[PrRef, ForgeSnapshot]] | None:
        """The forge read that finds a task's PR (task deliverable spec 3.4): the
        repository's PRs of any state, newest first, as PR facts without checks, page
        by page until the list ends or a page reaches a PR created before `since`, so
        a PR is found however many others are newer. The caller filters by head. None
        when a page could not be read or LIST_PAGES pages did not reach `since`."""
        items = await self._list_pulls(conn, repo, "all", since)
        if items is None:
            return None
        checked_at = utcnow()
        github = repository_provider(repo[0]) == "github"
        found: list[tuple[PrRef, ForgeSnapshot]] = []
        try:
            for item in items:
                if not isinstance(item, dict) or type(item.get("number")) is not int:
                    continue
                # GitHub's list has no `merged` flag, only `merged_at`.
                if item.get("merged") is None and item.get("merged_at"):
                    item = {**item, "merged": True}
                found.append(
                    (
                        PrRef(*repo, item["number"]),
                        self._parse_pr(item, checked_at, github),
                    )
                )
        except (ValueError, AttributeError, TypeError):
            log.info("pr list unreadable for %s/%s/%s", *repo)
            return None
        return found

    async def list_open(
        self, conn: aiosqlite.Connection, repo: tuple[str, str, str]
    ) -> list[OpenPr] | None:
        """Every open PR of the repository; None when the list was not read in full or
        an item is malformed, so a missing PR means it is no longer open."""
        items = await self._list_pulls(conn, repo, "open")
        if items is None:
            return None
        found = []
        for item in items:
            if not isinstance(item, dict):
                return None  # skipping it would read as closed, here and below
            number, head, base = (item.get(k) for k in ("number", "head", "base"))
            sha = head.get("sha") if isinstance(head, dict) else None
            base_ref = base.get("ref") if isinstance(base, dict) else None
            if (
                type(number) is not int
                or not isinstance(sha, str)
                or not _FULL_SHA.fullmatch(sha)
                or not isinstance(base_ref, str)
            ):
                return None
            head_repo = _repo_id(head)
            found.append(
                OpenPr(
                    ref=PrRef(*repo, number),
                    head_sha=sha.lower(),
                    base_ref=base_ref,
                    draft=item.get("draft") is True,
                    fork=head_repo is None or head_repo != _repo_id(base),
                )
            )
        return found

    async def _list_pulls(
        self,
        conn: aiosqlite.Connection,
        repo: tuple[str, str, str],
        state: str,
        since: datetime | None = None,
    ) -> list[Any] | None:
        """The repository's PRs as the forge lists them, newest first, until the list
        ends or a page reaches one created before `since`. None when a page could not
        be read or LIST_PAGES pages were not enough."""
        ref = PrRef(*repo, 0)
        login = await self.login(conn, ref)
        if login is None:
            return None
        base, headers, basic = forge_client(ref, login)
        order = (
            f"sort=created&direction=desc&per_page={LIST_CAP}"
            if ref.provider == "github"
            else f"sort=newest&limit={LIST_CAP}"
        )
        deadline = time.monotonic() + OVERALL_BUDGET_S
        found: list[Any] = []
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=TIMEOUT_S, follow_redirects=False
            ) as client:
                for page in range(1, LIST_PAGES + 1):
                    res = await self._get(
                        client,
                        f"{base}/pulls?state={state}&{order}&page={page}",
                        headers,
                        basic,
                        deadline,
                    )
                    if res is None or res.status_code != 200:
                        return None
                    items = res.json()
                    if not isinstance(items, list):
                        return None
                    found.extend(items)
                    if len(items) < LIST_CAP or (
                        since is not None and _created_before(items[-1], since)
                    ):
                        return found
            return None
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            log.info("pr list unavailable for %s/%s/%s", *repo)
            return None

    async def _send(
        self,
        conn: aiosqlite.Connection,
        repo: tuple[str, str, str],
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any] | None:
        """(status, JSON body) of one request to `repo` with its project's forge
        login; None without a login or when the request failed."""
        ref = PrRef(*repo, 0)
        login = await self.login(conn, ref)
        if login is None:
            return None
        base, headers, basic = forge_client(ref, login)
        try:
            async with httpx.AsyncClient(
                transport=self.transport, timeout=TIMEOUT_S, follow_redirects=False
            ) as client:
                res = await client.request(
                    method, f"{base}{path}", headers=headers, auth=basic, json=body
                )
                return res.status_code, res.json() if res.content else None
        except (httpx.HTTPError, ValueError, TypeError):
            log.info("forge %s %s unavailable for %s/%s/%s", method, path, *repo)
            return None

    async def branch_read(
        self, conn: aiosqlite.Connection, repo: tuple[str, str, str], branch: str
    ) -> tuple[bool, str | None]:
        """(readable, head SHA) of `branch`: readable is False when the forge did not
        answer; the SHA is None for a branch the forge says does not exist."""
        got = await self._send(
            conn, repo, "GET", f"/branches/{quote(branch, safe='/')}"
        )
        if got is None:
            return False, None
        if got[0] == 404:
            return True, None
        if got[0] != 200 or not isinstance(got[1], dict):
            return False, None
        commit = got[1].get("commit")
        sha = (
            commit.get("sha") or commit.get("id") if isinstance(commit, dict) else None
        )
        if isinstance(sha, str) and _FULL_SHA.fullmatch(sha):
            return True, sha.lower()
        return False, None

    async def branch_head(
        self, conn: aiosqlite.Connection, repo: tuple[str, str, str], branch: str
    ) -> str | None:
        """The full head SHA of `branch` on the forge, or None when unread."""
        return (await self.branch_read(conn, repo, branch))[1]

    async def default_branch(
        self, conn: aiosqlite.Connection, repo: tuple[str, str, str]
    ) -> str | None:
        got = await self._send(conn, repo, "GET", "")
        if got is None or got[0] != 200 or not isinstance(got[1], dict):
            return None
        name = got[1].get("default_branch")
        return name if isinstance(name, str) and name else None

    async def resolve_commit(
        self, conn: aiosqlite.Connection, repo: tuple[str, str, str], ref: str
    ) -> str | None:
        """Resolve a branch, tag or commit ref to its exact 40-char commit SHA.
        Never substitutes another revision."""
        ref = ref.strip()
        if not ref:
            return None
        if not _FULL_SHA.fullmatch(ref):
            readable, sha = await self.branch_read(conn, repo, ref)
            if sha is not None:
                return sha
            if not readable:
                return None
        github = repository_provider(repo[0]) == "github"
        endpoint = (
            f"/commits/{quote(ref, safe='')}"
            if github
            else f"/git/commits/{quote(ref, safe='')}"
        )
        got = await self._send(conn, repo, "GET", endpoint)
        if got is None or got[0] != 200 or not isinstance(got[1], dict):
            return None
        sha = got[1].get("sha") or got[1].get("id")
        if isinstance(sha, str) and _FULL_SHA.fullmatch(sha):
            return sha.lower()
        return None

    async def resolve_spec_ref(
        self,
        conn: aiosqlite.Connection,
        repo: tuple[str, str, str],
        ref: str | None = None,
    ) -> ForgeRefResult:
        """Resolve the listing ref (default branch when omitted) to an exact
        commit before cache lookup (project-specs spec 3.2)."""
        if await self.login(conn, PrRef(*repo, 0)) is None:
            return ForgeRefResult(
                ok=False,
                error="no forge integration credential is configured for this repository",
            )
        chosen_ref = (ref or "").strip() or await self.default_branch(conn, repo)
        if not chosen_ref:
            return ForgeRefResult(
                ok=False,
                error="could not resolve the repository's default branch from the forge",
            )
        commit_sha = await self.resolve_commit(conn, repo, chosen_ref)
        if commit_sha is None:
            return ForgeRefResult(
                ok=False,
                ref=chosen_ref,
                error=f"could not resolve ref '{chosen_ref}' to a commit on the forge",
            )
        return ForgeRefResult(ok=True, ref=chosen_ref, commit_sha=commit_sha)

    def _decode_forge_blob(
        self, body: dict[str, Any], *, max_bytes: int
    ) -> ForgeBlobResult:
        declared_size = body.get("size")
        if isinstance(declared_size, int) and declared_size > max_bytes:
            return ForgeBlobResult(
                ok=False,
                size=declared_size,
                error=f"spec file exceeds the {max_bytes // 1024} KiB size cap ({declared_size} bytes)",
            )
        encoding = body.get("encoding")
        raw_content = body.get("content")
        if encoding != "base64" or not isinstance(raw_content, str):
            return ForgeBlobResult(
                ok=False,
                error="the forge response did not include inline base64 file content",
            )
        try:
            decoded = base64.b64decode(raw_content.encode("ascii"), validate=False)
        except (ValueError, UnicodeEncodeError):
            return ForgeBlobResult(
                ok=False, error="the forge returned malformed base64 content"
            )
        if len(decoded) > max_bytes:
            return ForgeBlobResult(
                ok=False,
                size=len(decoded),
                error=f"spec file exceeds the {max_bytes // 1024} KiB size cap ({len(decoded)} bytes)",
            )
        try:
            text = decoded.decode("utf-8")
        except UnicodeDecodeError:
            return ForgeBlobResult(ok=False, error="spec file is not valid UTF-8 text")
        return ForgeBlobResult(ok=True, content=text, size=len(decoded))

    async def read_git_blob(
        self,
        conn: aiosqlite.Connection,
        repo: tuple[str, str, str],
        blob_sha: str,
        *,
        max_bytes: int = SPEC_MAX_BYTES,
    ) -> ForgeBlobResult:
        """Read one git blob by SHA through the project's forge (project-specs
        spec 3.3). Outside any write transaction."""
        sha = blob_sha.strip().lower()
        if not _FULL_SHA.fullmatch(sha):
            return ForgeBlobResult(
                ok=False, error="blob SHA must be a full commit hash"
            )
        got = await self._send(conn, repo, "GET", f"/git/blobs/{quote(sha, safe='')}")
        if got is None:
            return ForgeBlobResult(
                ok=False, error="the forge API could not be reached to read a spec blob"
            )
        status_code, body = got
        if status_code != 200 or not isinstance(body, dict):
            return ForgeBlobResult(
                ok=False,
                error=f"the forge API returned HTTP {status_code} while reading a spec blob",
            )
        return self._decode_forge_blob(body, max_bytes=max_bytes)

    async def read_spec_status_blobs(
        self,
        conn: aiosqlite.Connection,
        repo: tuple[str, str, str],
        entries: list[ForgeTreeEntry],
        *,
        max_bytes: int = SPEC_MAX_BYTES,
        max_total_bytes: int = SPEC_STATUS_MAX_TOTAL_BYTES,
        concurrency: int = SPEC_STATUS_CONCURRENCY,
    ) -> tuple[dict[str, str], bool]:
        """Bounded blob reads for spec/draft files. Returns path→text for
        successful reads and whether every status document was read."""
        targets = [entry for entry in entries if is_status_document(entry.path)]
        if not targets:
            return {}, True
        complete = True
        reserved = 0
        eligible: list[ForgeTreeEntry] = []
        for entry in targets:
            if entry.size is not None and entry.size > max_bytes:
                complete = False
                continue
            if not entry.blob_sha:
                complete = False
                continue
            cost = entry.size if entry.size is not None else max_bytes
            if reserved + cost > max_total_bytes:
                complete = False
                continue
            reserved += cost
            eligible.append(entry)
        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def read_one(entry: ForgeTreeEntry) -> tuple[str, ForgeBlobResult]:
            async with semaphore:
                assert entry.blob_sha is not None
                return entry.path, await self.read_git_blob(
                    conn, repo, entry.blob_sha, max_bytes=max_bytes
                )

        contents: dict[str, str] = {}
        if eligible:
            for path, result in await asyncio.gather(
                *(read_one(entry) for entry in eligible)
            ):
                if not result.ok or result.content is None:
                    complete = False
                    continue
                contents[path] = result.content
        return contents, complete

    async def read_markdown_file(
        self,
        conn: aiosqlite.Connection,
        repo: tuple[str, str, str],
        path: str,
        *,
        ref: str | None = None,
        max_bytes: int = 256 * 1024,
    ) -> ForgeFileResult:
        """Read one Markdown file at a resolved commit SHA via the project's forge
        integration, outside any write transaction (goals spec 3.1)."""
        normalized, err = validate_spec_path(path)
        if err or normalized is None:
            return ForgeFileResult(ok=False, path=path, error=err)
        if await self.login(conn, PrRef(*repo, 0)) is None:
            return ForgeFileResult(
                ok=False,
                path=normalized,
                error="no forge integration credential is configured for this repository",
                can_request_inspection_task=True,
            )
        chosen_ref = (ref or "").strip() or await self.default_branch(conn, repo)
        if not chosen_ref:
            return ForgeFileResult(
                ok=False,
                path=normalized,
                error="could not resolve the repository's default branch from the forge",
                can_request_inspection_task=True,
            )
        commit_sha = await self.resolve_commit(conn, repo, chosen_ref)
        if commit_sha is None:
            return ForgeFileResult(
                ok=False,
                path=normalized,
                ref=chosen_ref,
                error=f"could not resolve ref '{chosen_ref}' to a commit on the forge",
                can_request_inspection_task=True,
            )
        encoded = "/".join(quote(seg, safe="") for seg in normalized.split("/"))
        got = await self._send(
            conn, repo, "GET", f"/contents/{encoded}?ref={quote(commit_sha, safe='')}"
        )
        if got is None:
            return ForgeFileResult(
                ok=False,
                path=normalized,
                ref=chosen_ref,
                commit_sha=commit_sha,
                error="the forge API could not be reached to read the spec file",
                can_request_inspection_task=True,
            )
        status_code, body = got
        if status_code == 404:
            return ForgeFileResult(
                ok=False,
                path=normalized,
                ref=chosen_ref,
                commit_sha=commit_sha,
                error=f"file '{normalized}' was not found at {commit_sha[:7]}",
                can_request_inspection_task=False,
            )
        if status_code != 200 or not isinstance(body, dict):
            return ForgeFileResult(
                ok=False,
                path=normalized,
                ref=chosen_ref,
                commit_sha=commit_sha,
                error=f"the forge API returned HTTP {status_code} while reading '{normalized}'",
                can_request_inspection_task=True,
            )
        if body.get("type") != "file":
            return ForgeFileResult(
                ok=False,
                path=normalized,
                ref=chosen_ref,
                commit_sha=commit_sha,
                error=f"'{normalized}' is not a regular file",
            )
        declared_size = body.get("size")
        if isinstance(declared_size, int) and declared_size > max_bytes:
            return ForgeFileResult(
                ok=False,
                path=normalized,
                ref=chosen_ref,
                commit_sha=commit_sha,
                error=f"spec file exceeds the {max_bytes // 1024} KiB size cap ({declared_size} bytes)",
            )
        decoded = self._decode_forge_blob(body, max_bytes=max_bytes)
        if not decoded.ok or decoded.content is None:
            inspection = decoded.error is not None and (
                "base64" in decoded.error or "inline" in decoded.error
            )
            return ForgeFileResult(
                ok=False,
                path=normalized,
                ref=chosen_ref,
                commit_sha=commit_sha,
                error=decoded.error,
                can_request_inspection_task=inspection,
            )
        return ForgeFileResult(
            ok=True,
            path=normalized,
            ref=chosen_ref,
            commit_sha=commit_sha,
            content=decoded.content,
        )

    async def list_markdown_files(
        self,
        conn: aiosqlite.Connection,
        repo: tuple[str, str, str],
        *,
        ref: str | None = None,
        commit_sha: str | None = None,
        max_items: int = SPEC_LIST_MAX_ITEMS,
    ) -> ForgeTreeResult:
        """List regular Markdown files at a resolved commit via the project's
        forge integration, outside any write transaction (project-specs spec
        3.1). Bounded: at most `max_items` files, specs and drafts kept first,
        with truncation reported."""
        chosen_ref = (ref or "").strip() or None
        resolved_sha = (commit_sha or "").strip().lower() or None
        if resolved_sha is None or chosen_ref is None:
            resolved = await self.resolve_spec_ref(conn, repo, ref)
            if not resolved.ok or resolved.commit_sha is None:
                return ForgeTreeResult(
                    ok=False,
                    ref=resolved.ref,
                    commit_sha=resolved.commit_sha,
                    error=resolved.error,
                )
            chosen_ref = resolved.ref
            resolved_sha = resolved.commit_sha
        elif await self.login(conn, PrRef(*repo, 0)) is None:
            return ForgeTreeResult(
                ok=False,
                ref=chosen_ref,
                commit_sha=resolved_sha,
                error="no forge integration credential is configured for this repository",
            )
        commit_sha = resolved_sha
        github = repository_provider(repo[0]) == "github"
        tree: list[Any] = []
        truncated = False
        # Gitea pages a recursive tree and sets `truncated` while more pages follow.
        # GitHub has no pages: there `truncated` is final.
        for page in range(1, 2 if github else TREE_PAGES + 1):
            paging = "" if github else f"&per_page={TREE_PAGE}&page={page}"
            got = await self._send(
                conn,
                repo,
                "GET",
                f"/git/trees/{quote(commit_sha, safe='')}?recursive=1{paging}",
            )
            if got is None:
                return ForgeTreeResult(
                    ok=False,
                    ref=chosen_ref,
                    commit_sha=commit_sha,
                    error="the forge API could not be reached to list repository files",
                )
            status_code, body = got
            if status_code != 200 or not isinstance(body, dict):
                return ForgeTreeResult(
                    ok=False,
                    ref=chosen_ref,
                    commit_sha=commit_sha,
                    error=f"the forge API returned HTTP {status_code} while listing "
                    "repository files",
                )
            batch = body.get("tree")
            if not isinstance(batch, list):
                return ForgeTreeResult(
                    ok=False,
                    ref=chosen_ref,
                    commit_sha=commit_sha,
                    error="the forge returned a malformed tree listing",
                )
            tree.extend(batch)
            truncated = body.get("truncated") is True
            if not truncated or not batch:
                break
        entries: list[ForgeTreeEntry] = []
        for index, item in enumerate(tree):
            if index >= SPEC_LIST_MAX_TREE_SCAN:
                truncated = True
                break
            if not isinstance(item, dict) or item.get("type") != "blob":
                continue
            mode = item.get("mode")
            if isinstance(mode, str) and mode not in ("100644", "100755"):
                continue
            raw_path = item.get("path")
            if not isinstance(raw_path, str):
                continue
            normalized, err = validate_spec_path(raw_path)
            if err or normalized is None:
                continue
            size = item.get("size")
            blob_sha = item.get("sha")
            entries.append(
                ForgeTreeEntry(
                    path=normalized,
                    size=size
                    if isinstance(size, int) and not isinstance(size, bool)
                    else None,
                    blob_sha=blob_sha.lower()
                    if isinstance(blob_sha, str) and _FULL_SHA.fullmatch(blob_sha)
                    else None,
                )
            )
        if len(entries) > max_items:
            truncated = True
            entries.sort(key=lambda e: not is_status_document(e.path))
            entries = entries[:max_items]
        return ForgeTreeResult(
            ok=True,
            ref=chosen_ref,
            commit_sha=commit_sha,
            entries=entries,
            truncated=truncated,
        )

    async def create_pull_request(
        self,
        conn: aiosqlite.Connection,
        repo: tuple[str, str, str],
        *,
        head: str,
        base: str,
        title: str,
        body: str,
    ) -> tuple[PrRef, ForgeSnapshot] | None:
        """Open a PR from `head` into `base`; None unless the forge created it."""
        got = await self._send(
            conn,
            repo,
            "POST",
            "/pulls",
            {"title": title, "head": head, "base": base, "body": body},
        )
        if got is None or got[0] != 201 or not isinstance(got[1], dict):
            return None
        number = got[1].get("number")
        if not isinstance(number, int):
            return None
        github = repository_provider(repo[0]) == "github"
        return PrRef(*repo, number), self._parse_pr(got[1], utcnow(), github)

    def _parse_pr(
        self, body: dict[str, Any], checked_at: datetime, github: bool
    ) -> ForgeSnapshot:
        merged_at = None
        if body.get("merged") is True:
            state = PrState.MERGED
            raw = body.get("merged_at")
            if raw:
                try:
                    merged_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    merged_at = None
        else:
            state = {"open": PrState.OPEN, "closed": PrState.CLOSED}.get(
                body.get("state"), PrState.UNKNOWN
            )
        head_obj = body.get("head")
        base_obj = body.get("base")
        head: dict[str, Any] = head_obj if isinstance(head_obj, dict) else {}
        base: dict[str, Any] = base_obj if isinstance(base_obj, dict) else {}
        head_sha = head["sha"] if isinstance(head.get("sha"), str) else None
        base_sha = base["sha"] if isinstance(base.get("sha"), str) else None
        mergeable = body.get("mergeable")
        if not isinstance(mergeable, bool):
            mergeable = None
        mergeable_state = body.get("mergeable_state")
        if not isinstance(mergeable_state, str):
            mergeable_state = None
        head_ref = _head_branch(body, head, base, github)
        base_ref = base["ref"] if isinstance(base.get("ref"), str) else None
        merge_sha = body.get("merge_commit_sha")
        if state is not PrState.MERGED or not isinstance(merge_sha, str):
            merge_sha = None
        return ForgeSnapshot(
            pr_state=state,
            merged_at=merged_at,
            created_at=_forge_time(body.get("created_at")),
            head_sha=head_sha.lower() if head_sha else None,
            head_ref=head_ref,
            merge_sha=merge_sha.lower() if merge_sha else None,
            base_sha=base_sha.lower() if base_sha else None,
            base_ref=base_ref,
            mergeable=mergeable,
            mergeable_state=mergeable_state,
            checked_at=checked_at,
        )

    async def _fill_statuses(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: dict[str, str] | None,
        auth: httpx.BasicAuth | None,
        ref: PrRef,
        head: str,
        snap: ForgeSnapshot,
        partial: list[str],
        deadline: float,
    ) -> None:
        github = ref.provider == "github"
        if github:
            await self._fill_github_statuses(
                client, base, headers, auth, head, snap, partial, deadline
            )
            return
        await self._fill_gitea_statuses(
            client, base, headers, auth, head, snap, partial, deadline
        )

    async def _fill_github_statuses(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: dict[str, str] | None,
        auth: httpx.BasicAuth | None,
        head: str,
        snap: ForgeSnapshot,
        partial: list[str],
        deadline: float,
    ) -> None:
        """GitHub combined status: latest per context already; outcome is `state`."""
        res = await self._get(
            client,
            f"{base}/commits/{head}/status?per_page=100",
            headers,
            auth,
            deadline,
        )
        if res is None or res.status_code != 200:
            partial.append("statuses")
            return
        try:
            data = res.json()
        except (ValueError, TypeError):
            partial.append("statuses")
            return
        raw_items = data.get("statuses") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            partial.append("statuses")
            return
        if isinstance(data.get("total_count"), int) and data["total_count"] > len(
            raw_items
        ):
            partial.append("truncated_checks")
        # Latest per context (combined endpoint already collapses; last-wins retained).
        latest: dict[str, dict[str, Any]] = {}
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            ctx = item.get("context") or item.get("name")
            if not isinstance(ctx, str) or not ctx:
                continue
            latest[ctx] = item
        self._append_status_checks(snap, latest, head, github=True, partial=partial)

    async def _fill_gitea_statuses(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: dict[str, str] | None,
        auth: httpx.BasicAuth | None,
        head: str,
        snap: ForgeSnapshot,
        partial: list[str],
        deadline: float,
    ) -> None:
        """Gitea status history: paginate, latest per context by time/id, field `status`."""
        rows: list[dict[str, Any]] = []
        truncated_pages = False
        for page in range(1, STATUS_PAGES + 1):
            res = await self._get(
                client,
                f"{base}/commits/{head}/statuses?limit={STATUS_PAGE}&page={page}",
                headers,
                auth,
                deadline,
            )
            if res is None or res.status_code != 200:
                partial.append("statuses")
                return
            try:
                data = res.json()
            except (ValueError, TypeError):
                partial.append("statuses")
                return
            if isinstance(data, list):
                batch: Any = data
            elif isinstance(data, dict):
                batch = data.get("statuses")
            else:
                batch = None
            if not isinstance(batch, list):
                partial.append("statuses")
                return
            for item in batch:
                if not isinstance(item, dict):
                    partial.append("statuses")
                    return
                if not _status_sha_ok(item, head):
                    partial.append("statuses")
                    return
                rows.append(item)
            if len(batch) < STATUS_PAGE:
                break
            if page == STATUS_PAGES:
                # A full final page means further history may exist; do not invent green.
                truncated_pages = True

        # Latest per context by (updated_at|created_at, id); first retained wins ties.
        latest: dict[str, dict[str, Any]] = {}
        for item in rows:
            ctx = item.get("context") or item.get("name")
            if not isinstance(ctx, str) or not ctx:
                # Malformed row without a context: fail closed on the statuses read.
                partial.append("statuses")
                return
            prev = latest.get(ctx)
            if prev is None or _status_recency(item) > _status_recency(prev):
                latest[ctx] = item

        if truncated_pages and "truncated_checks" not in partial:
            partial.append("truncated_checks")
        self._append_status_checks(snap, latest, head, github=False, partial=partial)

    def _append_status_checks(
        self,
        snap: ForgeSnapshot,
        latest: dict[str, dict[str, Any]],
        head: str,
        *,
        github: bool,
        partial: list[str],
    ) -> None:
        if len(latest) > CHECK_CAP and "truncated_checks" not in partial:
            partial.append("truncated_checks")
        for i, (name, item) in enumerate(latest.items()):
            if i >= CHECK_CAP:
                break
            snap.checks.append(
                DeliveryCheck(
                    name=name,
                    state=_normalize_status(_status_outcome(item, github=github)),
                    kind="status",
                    sha=head,
                    description=_truncate(
                        item.get("description")
                        if isinstance(item.get("description"), str)
                        else None
                    ),
                    target_url=_truncate(
                        item.get("target_url")
                        if isinstance(item.get("target_url"), str)
                        else None
                    ),
                    checked_at=snap.checked_at,
                )
            )

    async def _fill_check_runs(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: dict[str, str] | None,
        auth: httpx.BasicAuth | None,
        head: str,
        snap: ForgeSnapshot,
        partial: list[str],
        deadline: float,
    ) -> None:
        res = await self._get(
            client,
            f"{base}/commits/{head}/check-runs?per_page=50",
            headers,
            auth,
            deadline,
        )
        if res is None or res.status_code != 200:
            partial.append("check_runs")
            return
        try:
            data = res.json()
        except (ValueError, TypeError):
            partial.append("check_runs")
            return
        runs = data.get("check_runs") if isinstance(data, dict) else None
        if not isinstance(runs, list):
            partial.append("check_runs")
            return
        if isinstance(data.get("total_count"), int) and data["total_count"] > len(runs):
            partial.append("truncated_checks")
        # Latest per name.
        latest: dict[str, dict[str, Any]] = {}
        for run in runs:
            if not isinstance(run, dict):
                continue
            name = run.get("name")
            if not isinstance(name, str) or not name:
                continue
            latest[name] = run
        room = CHECK_CAP - len(snap.checks)
        if len(latest) > room:
            partial.append("truncated_checks")
        for i, (name, run) in enumerate(latest.items()):
            if i >= max(room, 0):
                break
            out_raw = run.get("output")
            output: dict[str, Any] = out_raw if isinstance(out_raw, dict) else {}
            title = output.get("title")
            html_url = run.get("html_url")
            snap.checks.append(
                DeliveryCheck(
                    name=name,
                    state=_check_run_state(run),
                    kind="check_run",
                    sha=head,
                    description=_truncate(title if isinstance(title, str) else None),
                    target_url=_truncate(
                        html_url if isinstance(html_url, str) else None
                    ),
                    checked_at=snap.checked_at,
                )
            )

    async def _fill_required(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: dict[str, str] | None,
        auth: httpx.BasicAuth | None,
        ref: PrRef,
        snap: ForgeSnapshot,
        partial: list[str],
        deadline: float,
    ) -> None:
        branch = snap.base_ref
        if not branch:
            # Unknown gates — do not invent empty.
            return
        if ref.provider == "github":
            res = await self._get(
                client,
                f"{base}/branches/{branch}/protection/required_status_checks",
                headers,
                auth,
                deadline,
            )
            if res is None:
                partial.append("required_gates")
                return
            if res.status_code in (401, 403, 404):
                # Not disclosed to this credential: unknown, not empty.
                return
            if res.status_code != 200:
                partial.append("required_gates")
                return
            try:
                data = res.json()
            except (ValueError, TypeError):
                partial.append("required_gates")
                return
            contexts: list[str] = []
            raw = data.get("contexts") if isinstance(data, dict) else None
            if isinstance(raw, list):
                contexts.extend(c for c in raw if isinstance(c, str))
            checks = data.get("checks") if isinstance(data, dict) else None
            if isinstance(checks, list):
                contexts.extend(
                    c["context"]
                    for c in checks
                    if isinstance(c, dict) and isinstance(c.get("context"), str)
                )
            # Dedupe, preserve order.
            seen: set[str] = set()
            ordered = []
            for c in contexts:
                if c not in seen:
                    seen.add(c)
                    ordered.append(c)
            snap.required_contexts = ordered
            return
        # Gitea: branch protection may list status_check_contexts.
        res = await self._get(
            client,
            f"{base}/branch_protections/{branch}",
            headers,
            auth,
            deadline,
        )
        if res is None:
            partial.append("required_gates")
            return
        if res.status_code in (401, 403, 404):
            return
        if res.status_code != 200:
            # Some Gitea versions use a list endpoint.
            res2 = await self._get(
                client, f"{base}/branch_protections", headers, auth, deadline
            )
            if res2 is None or res2.status_code != 200:
                partial.append("required_gates")
                return
            try:
                items = res2.json()
            except (ValueError, TypeError):
                partial.append("required_gates")
                return
            if not isinstance(items, list):
                partial.append("required_gates")
                return
            match = next(
                (
                    p
                    for p in items
                    if isinstance(p, dict)
                    and (p.get("branch_name") == branch or p.get("rule_name") == branch)
                ),
                None,
            )
            if match is None:
                return
            data = match
        else:
            try:
                data = res.json()
            except (ValueError, TypeError):
                partial.append("required_gates")
                return
        raw = data.get("status_check_contexts") if isinstance(data, dict) else None
        if isinstance(raw, list):
            snap.required_contexts = [c for c in raw if isinstance(c, str)]
        # else leave unknown

    async def _fill_reviews(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: dict[str, str] | None,
        auth: httpx.BasicAuth | None,
        ref: PrRef,
        head: str,
        snap: ForgeSnapshot,
        partial: list[str],
        deadline: float,
    ) -> None:
        url = (
            f"{base}/pulls/{ref.number}/reviews?per_page={REVIEW_CAP}"
            if ref.provider == "github"
            else f"{base}/pulls/{ref.number}/reviews?limit={REVIEW_CAP}&page=1"
        )
        res = await self._get(client, url, headers, auth, deadline)
        if res is None or res.status_code != 200:
            partial.append("reviews")
            return
        try:
            data = res.json()
        except (ValueError, TypeError):
            partial.append("reviews")
            return
        items = (
            data
            if isinstance(data, list)
            else data.get("items")
            if isinstance(data, dict)
            else None
        )
        if not isinstance(items, list):
            partial.append("reviews")
            return
        if len(items) >= REVIEW_CAP:
            partial.append("truncated_reviews")
        total = 0
        for_head = 0
        for item in items[:REVIEW_CAP]:
            if not isinstance(item, dict):
                continue
            total += 1
            commit = item.get("commit_id") or item.get("commitId")
            if isinstance(commit, str) and commit.lower().startswith(head[:7]):
                for_head += 1
        snap.forge_review_count = total
        snap.forge_reviews_for_head = for_head


async def accept_offer(
    conn: aiosqlite.Connection, task: Task
) -> tuple[str | None, AcceptBlocked | None]:
    """(decision id, reason not offered). Accepting is the existing review decision:
    only while the task awaits review, and never over pending checklist items."""
    if task.state is not TaskState.IN_REVIEW:
        return None, "not_in_review"
    if task.continuation and task.continuation.pending:
        return None, "checklist_pending"
    async with conn.execute(
        "SELECT id FROM decisions WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = 'review' AND state = 'open' ORDER BY created_at DESC LIMIT 1",
        (task.id,),
    ) as cur:
        row = await cur.fetchone()
    return (row[0], None) if row else (None, "no_review")


async def _independent_review(
    conn: aiosqlite.Connection, task: Task
) -> IndependentReviewSummary | None:
    """Summary of a code_review child, if any. Source is always task (Argus)."""
    async with conn.execute(
        "SELECT id, state, result, input FROM tasks WHERE parent_id = ? AND kind = 'code_review'"
        " ORDER BY rowid DESC LIMIT 1",
        (task.id,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    child_id, state, raw, raw_input = row[0], row[1], row[2], row[3]
    verdict = "pending"
    head_sha = None
    pr = None
    if raw_input:
        try:
            inp = json.loads(raw_input)
            if isinstance(inp, dict) and isinstance(inp.get("pr"), str):
                pr = inp["pr"]
        except (TypeError, json.JSONDecodeError):
            pass
    if state in ("succeeded", "failed", "cancelled"):
        verdict = "unknown"
    if raw:
        try:
            result = json.loads(raw)
            data = result.get("data") if isinstance(result, dict) else None
            if isinstance(data, dict):
                v = data.get("verdict")
                if isinstance(v, str):
                    verdict = v
                hs = data.get("head_sha")
                if isinstance(hs, str):
                    head_sha = hs.lower()
        except (TypeError, json.JSONDecodeError):
            pass
    if state in (
        "ready",
        "claimed",
        "pending",
        "blocked",
        "in_review",
        "awaiting_approval",
    ):
        verdict = "pending"
    from argus_api.tasks import independent_review

    return IndependentReviewSummary(
        child_task_id=child_id,
        verdict=verdict,
        pr=pr,
        head_sha=head_sha,
        failed_reviewers=await independent_review.failed_reviewer_summaries(
            conn, task.id
        ),
    )


def _checklist(task: Task) -> DeliveryChecklist | None:
    cont = task.continuation
    if cont is None or not cont.checklist:
        if cont is None:
            return DeliveryChecklist(pending=0, done=0, total=0, pending_ids=[])
        return DeliveryChecklist(pending=0, done=0, total=0, pending_ids=[])
    pending_ids = [i.id for i in cont.checklist if i.status is ItemStatus.PENDING][
        :PENDING_IDS_CAP
    ]
    done = sum(1 for i in cont.checklist if i.status is ItemStatus.DONE)
    pending = sum(1 for i in cont.checklist if i.status is ItemStatus.PENDING)
    return DeliveryChecklist(
        pending=pending,
        done=done,
        total=len(cont.checklist),
        pending_ids=pending_ids,
    )


async def delivery_of(
    conn: aiosqlite.Connection,
    checker: PrChecker,
    task: Task,
    *,
    fresh: bool = False,
) -> Delivery | None:
    """None when the task names no unambiguous PR, or when the PR it names cannot be
    its deliverable (it predates the task, or it is on another branch). Called with a
    read connection, outside any write transaction."""
    ref = await reference(conn, task)
    if ref is None:
        return None
    from argus_api.settings import service as settings_svc

    queue = (
        (await settings_svc.merge_queues(conn)).get(task.project)
        if task.deliverable is Deliverable.PR_MERGED
        else None
    )
    if queue and queue.mode == "land":
        snap = await checker._fetch_all(
            ref, await checker.login(conn, ref), landing=True
        )
    else:
        snap = await checker.snapshot(conn, ref, fresh=fresh)
    bound = orchestrator_bound(task, ref, snap)
    follow_up = bound and await follow_up_bound(conn, task, ref, snap)
    if (
        why := implausible(
            snap, task, declared_branch(task), bound=bound, follow_up=follow_up
        )
    ) is not None:
        log.info("delivery rejected %s for task %s: %s", ref.url, task.id, why)
        return None
    merged = snap.pr_state is PrState.MERGED
    # Top-level accept_* stay merged-only (existing clients); authorization mirrors them.
    offer, blocked = await accept_offer(conn, task) if merged else (None, None)

    reported = task_reported_head(task)
    forge_head = snap.head_sha
    stale = bool(
        reported
        and forge_head
        and not (
            reported == forge_head
            or forge_head.startswith(reported)
            or reported.startswith(forge_head)
        )
    )
    if forge_head and any(c.sha != forge_head for c in snap.checks):
        stale = True

    return project_delivery(
        ref,
        snap,
        task=task,
        reported=reported,
        stale=stale,
        offer=offer,
        blocked=blocked,
        independent=await _independent_review(conn, task),
    )


def project_delivery(
    ref: PrRef,
    snap: ForgeSnapshot,
    *,
    task: Task | None = None,
    reported: str | None = None,
    stale: bool = False,
    offer: str | None = None,
    blocked: AcceptBlocked | None = None,
    independent: IndependentReviewSummary | None = None,
) -> Delivery:
    """The same readiness facts for a task read and the landing credential's final read."""
    forge_head = snap.head_sha
    merged = snap.pr_state is PrState.MERGED
    checked_at = snap.checked_at
    head = ShaFact(
        sha=forge_head or reported,
        ref=snap.head_ref,
        source=(
            FactOrigin.FORGE
            if forge_head
            else (FactOrigin.TASK if reported else FactOrigin.UNKNOWN)
        ),
        checked_at=checked_at if forge_head else None,
    )
    base = ShaFact(
        sha=snap.base_sha,
        ref=snap.base_ref,
        source=(
            FactOrigin.FORGE if snap.base_sha or snap.base_ref else FactOrigin.UNKNOWN
        ),
        checked_at=checked_at if snap.base_sha or snap.base_ref else None,
    )
    merge = MergeFact(
        mergeable=snap.mergeable,
        mergeable_state=snap.mergeable_state,
        source=(
            FactOrigin.FORGE
            if snap.mergeable is not None or snap.mergeable_state
            else FactOrigin.UNKNOWN
        ),
        checked_at=checked_at
        if snap.mergeable is not None or snap.mergeable_state
        else None,
    )
    required = (
        RequiredGates(contexts=snap.required_contexts, checked_at=checked_at)
        if snap.required_contexts is not None
        else None
    )
    review = DeliveryReviewEvidence(
        independent=independent,
        forge_review_count=snap.forge_review_count,
        forge_reviews_for_head=snap.forge_reviews_for_head,
        agentic_finding_count=snap.agentic_findings,
        approved_by=snap.landing_reviews.approved_by if snap.landing_reviews else None,
        changes_requested=snap.landing_reviews.changes_requested
        if snap.landing_reviews
        else None,
        sha=forge_head,
        source=(
            FactOrigin.FORGE
            if snap.forge_review_count is not None
            else (FactOrigin.TASK if independent else FactOrigin.UNKNOWN)
        ),
        checked_at=checked_at if snap.forge_review_count is not None else None,
    )
    disclosures = [
        "Read-only forge observation; Argus does not merge or accept from this read.",
        AUTH_NOTES,
    ]
    if snap.partial:
        disclosures.append("Partial forge read: " + ", ".join(snap.partial) + ".")
    if stale:
        disclosures.append(
            "Stale: task-reported head disagrees with forge head, or checks are off-head."
        )

    return Delivery(
        pr=ref.url,
        pr_state=snap.pr_state,
        merged_at=snap.merged_at,
        checked_at=checked_at,
        flags=[MERGED_PENDING_REVIEW] if merged else [],
        accept_decision_id=offer,
        accept_blocked=blocked,
        task=DeliveryTask(id=task.id, state=task.state.value, project=task.project)
        if task
        else None,
        head=head,
        base=base,
        merge=merge,
        checks=snap.checks,
        checks_combined=snap.checks_combined,
        required_gates=required,
        review=review,
        checklist=_checklist(task) if task else None,
        authorization=DeliveryAuthorization(
            allow_merge=allow_merge_from_input(task),
            accept_decision_id=offer,
            accept_blocked=blocked,
        )
        if task
        else None,
        stale=stale,
        partial=list(snap.partial),
        disclosures=disclosures,
    )
