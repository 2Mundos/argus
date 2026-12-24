"""Per-attempt delivery policy for the task container (native-worker spec 3.1).

Ports `argus-forge-review.ts`, `argus-delivery-process.ts`, `argus-merge-auth.ts`,
`argus-git-identity.ts`, `argus-pr-urls.ts` and `argus-onecli-git-ca.ts`. Everything
here is pure policy over the claim plus the environment dict the supervisor hands to
the task container; nothing reads task text for authority.

Forge access goes through the Credential Proxy only (credential-proxy spec 3.3): the
container gets an opaque proxy URL and the proxy CA, never a forge token. Git is scoped
to the task's repository, so a remote naming any other repository is refused here and
again by the proxy (`403 repo_scope_denied`).
"""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from argus_worker.relays.pr_urls import pull_requests_of as pull_requests_of

# -- claim access ---------------------------------------------------------------------
#
# Claims arrive as `ClaimedTask` models, but the helpers also take plain mappings so an
# older API's claim (a field missing) and odd values behave exactly as the TypeScript
# channel's did: only an explicit value counts.

type TaskLike = object

Env = MutableMapping[str, str]


def _get(task: TaskLike, name: str) -> Any:
    if isinstance(task, Mapping):
        return task.get(name)
    return getattr(task, name, None)


def _delivery_input(task: TaskLike) -> Mapping[str, Any] | None:
    raw = _get(task, "input")
    delivery = raw.get("delivery") if isinstance(raw, Mapping) else None
    return delivery if isinstance(delivery, Mapping) else None


# -- forge review policy (settings 3.12, 3.14) ------------------------------------------

FORGE_REVIEW_ENV = "ARGUS_FORGE_REVIEW"
REVIEW_BEFORE_PR_ENV = "ARGUS_REVIEW_BEFORE_PR"
PR_BODY_REFS_ONLY_ENV = "ARGUS_PR_BODY_REFS_ONLY"


def forge_review_policy(task: TaskLike) -> str:
    """`off` only for an explicit `False`; an absent or odd value is `required`, so an
    unknown policy never drops a gate."""
    return "off" if _get(task, "forge_agentic_review_required") is False else "required"


def scope_forge_review(env: Env, task: TaskLike | None) -> None:
    """Set the policy for the attempt; `None` (between tasks) removes it."""
    if task is None:
        env.pop(FORGE_REVIEW_ENV, None)
    else:
        env[FORGE_REVIEW_ENV] = forge_review_policy(task)


def forge_review_lines(task: TaskLike) -> list[str]:
    """Trusted prompt lines for a repository task that may open or ready a PR."""
    standing = (
        "Whatever the policy, a reviewer's standing changes-requested review, or P1-P3 "
        "findings in an agentic review that exists for the current head, still block "
        "ready and merge; --skip-review does not remove them and is not a workaround."
    )
    internal = (
        "Any review by a different model that Argus requires runs inside Argus after "
        "COMPLETE; never ask for a forge comment for it."
    )
    if forge_review_policy(task) == "off":
        return [
            "Forge agentic review: not required by this project's policy. Do not wait "
            "for one, request one, or treat its absence as a blocker; argus-task "
            "pr-ready does not require one. Required CI on the exact head, mergeability "
            "and branch protection still apply.",
            standing,
            internal,
        ]
    return [
        "Forge agentic review: required by this project's policy (or the policy was "
        "not delivered, which counts as required). Wait for an agentic review of the "
        "exact head with argus-task wait review, resolve its P1-P3 findings, and do "
        "not call the PR ready or merge it until review-findings shows a finding count "
        "for that head. --skip-review does not apply.",
        standing,
        internal,
    ]


def review_before_pr(task: TaskLike) -> bool:
    """Only an explicit `True` holds the PR."""
    return _get(task, "review_before_pr") is True


def scope_review_before_pr(env: Env, task: TaskLike | None) -> None:
    if task is None:
        env.pop(REVIEW_BEFORE_PR_ENV, None)
    else:
        env[REVIEW_BEFORE_PR_ENV] = "on" if review_before_pr(task) else "off"


def pr_body_refs_only(task: TaskLike) -> bool:
    """Only an explicit `True` forbids closing keywords."""
    return _get(task, "pr_body_refs_only") is True


def scope_pr_body_refs_only(env: Env, task: TaskLike | None) -> None:
    if task is None:
        env.pop(PR_BODY_REFS_ONLY_ENV, None)
    else:
        env[PR_BODY_REFS_ONLY_ENV] = "on" if pr_body_refs_only(task) else "off"


def pr_body_refs_only_lines(task: TaskLike) -> list[str]:
    if not pr_body_refs_only(task):
        return []
    return [
        "This project requires Refs-only PR bodies: write 'Refs #N' and never a "
        "closing keyword (close/fix/resolve) before an issue or PR reference; "
        "argus-task deliver refuses such bodies."
    ]


def review_before_pr_lines(task: TaskLike) -> list[str]:
    if not review_before_pr(task):
        return []
    return [
        "This project holds the pull request until independent review approves: "
        "argus-task deliver pushes your branch and opens no PR (it reports "
        "awaiting_review: true). Do not open one yourself. Reply COMPLETE with the "
        "head_sha deliver printed; Argus opens the PR once the review approves that "
        "exact head."
    ]


# -- delivery process handoff (task-delivery-process spec 3.8) -----------------------------

PROCESS_ENV = "ARGUS_DELIVERY_PROCESS"
PROCESS_FILE = "argus-task-process.json"


def write_process_file(
    directory: Path, task_id: str, attempt: int, process: Mapping[str, Any]
) -> None:
    """Replace the bridge copy of the stored projection (atomic; the helper only
    reads it)."""
    target = directory / PROCESS_FILE
    temp = target.with_name(f"{PROCESS_FILE}.{os.getpid()}.tmp")
    temp.unlink(missing_ok=True)
    body = json.dumps({"task_id": task_id, "attempt": attempt, "process": process})
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body + "\n")
    temp.replace(target)


def clear_process_file(directory: Path) -> None:
    (directory / PROCESS_FILE).unlink(missing_ok=True)


async def write_process_file_async(
    directory: Path, task_id: str, attempt: int, process: Mapping[str, Any]
) -> None:
    await asyncio.to_thread(write_process_file, directory, task_id, attempt, process)


async def clear_process_file_async(directory: Path) -> None:
    await asyncio.to_thread(clear_process_file, directory)


def _render_process_reason(reason: str) -> str:
    if reason.startswith("merge_authorized_by_"):
        return f"{reason} (allowed, not required)"
    return reason


def process_lines(process: Mapping[str, Any] | None) -> list[str]:
    """The prompt rendering of a task's delivery process. The fixture
    `fixtures/delivery-process/ci-waiting.json` pins it against the other two copies."""
    steps = process.get("steps") if process else None
    if process is None or not isinstance(steps, list):
        return [
            "Delivery process: not read yet. Ask Argus for it (MCP get_task_process, "
            "GET /api/tasks/{id}/process); until then follow the task's deliverable."
        ]
    policy = process.get("policy")
    revision = str(policy.get("revision") or "") if isinstance(policy, Mapping) else ""
    head = process.get("head_sha")
    lines = [
        f"Delivery process (policy {revision[:12]}, head "
        f"{head[:7] if head else 'none'}, refreshed {process.get('refreshed_at')}):"
    ]
    for i, step in enumerate(steps, 1):
        label = f"required, {step['status']}" if step.get("required") else "skipped"
        current = (
            " (current)" if step.get("kind") == process.get("current_step") else ""
        )
        reason = (
            f": {_render_process_reason(str(step['reason']))}"
            if step.get("reason")
            else ""
        )
        lines.append(f"  {i}. {step['kind']}: {label}{current}{reason}")
    if invalidated := process.get("invalidated"):
        lines.append(f"  Invalidated by a moved head: {', '.join(invalidated)}")
    if nxt := process.get("next_action"):
        step_name = f" on {nxt['step']}" if nxt.get("step") else ""
        progress = (
            f" [progress kind: {nxt['progress_kind']}]"
            if nxt.get("progress_kind")
            else ""
        )
        lines.append(
            f"Next action: {nxt['action']} ({nxt['actor']}){step_name}: "
            f"{_render_process_reason(str(nxt['reason']))}{progress}"
        )
    return lines


# -- merge authorization (github repositories spec 3.4) ------------------------------------

_FULL_SHA = re.compile(r"[0-9a-f]{40}", re.IGNORECASE)
_PR_NUMBER = re.compile(r"(?:^#?|/pulls?/)(\d{1,9})$", re.IGNORECASE)

MERGE_VARS = (
    "ARGUS_MERGE_AUTH_KEY",
    "ARGUS_MERGE_AUTH_TASK",
    "ARGUS_MERGE_AUTH_ATTEMPT",
    "ARGUS_MERGE_AUTHORIZED",
    "ARGUS_MERGE_APPROVED_PR",
    "ARGUS_MERGE_APPROVED_SHA",
    "ARGUS_MERGE_DENIED",
)


def task_denies_merge(task: TaskLike) -> bool:
    """True only for an owner-authored boolean `input.delivery.deny_merge`; worker
    input is never authority."""
    if _get(task, "prompt_trust") == "worker":
        return False
    delivery = _delivery_input(task)
    return delivery is not None and delivery.get("deny_merge") is True


def task_explicitly_allows_merge(task: TaskLike) -> bool:
    """True only when an owner/orchestrator task input explicitly sets `allow_merge: true`
    and does not deny merge; worker-authored input is never authority."""
    if task_denies_merge(task) or _get(task, "prompt_trust") == "worker":
        return False
    delivery = _delivery_input(task)
    return delivery is not None and delivery.get("allow_merge") is True


def task_authorizes_merge(task: TaskLike) -> bool:
    """The operator's setting or an orchestrator-origin input grants the merge; an
    explicit owner denial vetoes both."""
    if task_denies_merge(task):
        return False
    if (
        _get(task, "auto_merge") is True
        and str(_get(task, "deliverable")) == "pr_merged"
    ):
        return True
    return task_explicitly_allows_merge(task)


def _normalize_pr_number(pr: str | None) -> str:
    if not pr:
        return ""
    m = _PR_NUMBER.search(pr.strip().rstrip("/"))
    return m.group(1) if m else ""


def task_may_merge(task: TaskLike) -> bool:
    """Authorized, allowed to write the repository, and, when pre-merge independent
    review is required, approved for an exact 40-character head."""
    if _get(task, "independent_review_required") is True:
        head = (_get(task, "independent_review_approved_head") or "").strip()
        if not _FULL_SHA.fullmatch(head):
            return False
    caps = _get(task, "required_capabilities") or []
    return task_authorizes_merge(task) and "repository:write" in caps


def merge_authorization_token(
    key: str,
    task_id: str,
    attempt: int | str,
    approval: tuple[str | None, str | None] | None = None,
) -> str:
    """`HMAC-SHA256(key, "merge:<task>:<attempt>[:review:<pr>:<sha>]")`; keep the
    formula in step with `gitea-api.mjs`. `approval` is `(pr, sha)`."""
    sha = ((approval[1] if approval else None) or "").strip().lower()
    pr = _normalize_pr_number(approval[0] if approval else None) if sha else ""
    suffix = f":review:{pr}:{sha}" if sha else ""
    msg = f"merge:{task_id}:{attempt}{suffix}".encode()
    return hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()


def scope_merge_authorization(
    env: Env, task: TaskLike | None, authorized: bool, denied: bool = False
) -> None:
    """Issue the key and token for this attempt; anything else (or `None`) removes all
    seven variables. `denied` forwards an explicit owner denial with no grant; setting
    it can only restrict. The variables share the session environment with the worker
    shell: they refuse bare or stale values, they are not a secrecy boundary."""
    for name in MERGE_VARS:
        env.pop(name, None)
    if task is None:
        return
    if denied:
        env["ARGUS_MERGE_DENIED"] = "1"
        return
    if not authorized:
        return
    approved_sha = ""
    if _get(task, "independent_review_required") is True:
        approved_sha = (
            (_get(task, "independent_review_approved_head") or "").strip().lower()
        )
        if not re.fullmatch(r"[0-9a-f]{40}", approved_sha):
            return
    approved_pr = (
        _normalize_pr_number(_get(task, "independent_review_approved_pr"))
        if approved_sha
        else ""
    )
    task_id = str(_get(task, "id"))
    attempt = _get(task, "attempt")
    key = secrets.token_hex(32)
    env["ARGUS_MERGE_AUTH_KEY"] = key
    env["ARGUS_MERGE_AUTH_TASK"] = task_id
    env["ARGUS_MERGE_AUTH_ATTEMPT"] = str(attempt)
    if approved_sha:
        env["ARGUS_MERGE_APPROVED_SHA"] = approved_sha
        if approved_pr:
            env["ARGUS_MERGE_APPROVED_PR"] = approved_pr
    env["ARGUS_MERGE_AUTHORIZED"] = merge_authorization_token(
        key,
        task_id,
        str(attempt),
        (approved_pr, approved_sha) if approved_sha else None,
    )


# -- deliverable and merge prompt contract (ports argus.ts) -----------------------------

DELIVERABLE_RULES: dict[str, str] = {
    "knowledge": (
        "write a knowledge page with `argus-task knowledge write --title T "
        "--body-file F` (your own page counts; one written by someone else does not)."
    ),
    "artifact": (
        "store an artifact with `argus-task attach --file <absolute-path>` "
        "(attached artifacts are listed in the result for you)."
    ),
    "subtasks": "create at least one subtask.",
    "branch": (
        "push the branch and report it with `report_observations` "
        "(artifact kind branch, state open)."
    ),
    "pr_open": "open a pull request and report it (progress kind `pr_opened`).",
    "pr_green": (
        "open a pull request and report it (progress kind `pr_opened`), then make "
        "its checks pass. The task is accepted only once the forge shows them green."
    ),
    "pr_merged": (
        "open a pull request and report it (progress kind `pr_opened`). The task "
        "is accepted only once the forge shows it merged."
    ),
}

_FORGE_DELIVERABLES = frozenset({"branch", "pr_open", "pr_green", "pr_merged"})


def _process_mapping(raw: Any) -> Mapping[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        return raw
    dump = getattr(raw, "model_dump", None)
    if callable(dump):
        dumped = dump(mode="json")
        return dumped if isinstance(dumped, Mapping) else None
    return None


def _deliverable_str(task: TaskLike) -> str:
    raw = _get(task, "deliverable")
    val = getattr(raw, "value", raw)
    return str(val) if val else "response"


def _auto_merge_source(task: TaskLike) -> str | None:
    proc = _process_mapping(_get(task, "delivery_process"))
    policy = proc.get("policy") if proc else None
    auto = policy.get("auto_merge") if isinstance(policy, Mapping) else None
    source = auto.get("source") if isinstance(auto, Mapping) else None
    if source in ("project", "global", "default"):
        return str(source)
    return None


def deliverable_lines(task: TaskLike) -> list[str]:
    """Trusted deliverable and delivery-process lines (mirror of NanoClaw `deliverableLines`)."""
    deliverable = _deliverable_str(task)
    rule = DELIVERABLE_RULES.get(deliverable)
    if not rule:
        return []
    waiting_review = _get(task, "independent_review_required") is True and not _get(
        task, "independent_review_approved_head"
    )
    by_auto_merge = (
        task_authorizes_merge(task)
        and not task_explicitly_allows_merge(task)
        and _get(task, "auto_merge") is True
    )
    source = _auto_merge_source(task) if by_auto_merge else None
    by = f"delivery.auto_merge ({source})" if source else "delivery.auto_merge"
    if deliverable == "pr_merged":
        if task_denies_merge(task):
            merge = (
                " The owner explicitly denied merge for this task "
                "(input.delivery.deny_merge): never merge it, whatever the project "
                "settings say; a person merges."
            )
        elif waiting_review:
            merge = (
                " Do not merge before independent review approves the exact PR head: "
                "open the PR, ensure checks pass on that head, then send COMPLETE to "
                "hand the head to review; that COMPLETE is the handoff, and the task "
                "is accepted only once the forge shows the PR merged."
            )
        elif task_authorizes_merge(task):
            if by_auto_merge:
                merge = (
                    f" Merge is authorized by {by}, not required: you may merge once "
                    "the checks pass, and the task is accepted only once the forge "
                    "shows the PR merged. If the task's own instructions say you must "
                    "not merge (a human or orchestrator merges), do not merge: open the "
                    "PR, get CI green and report, and wait."
                )
            else:
                merge = " You may merge it yourself once the checks pass."
        else:
            merge = " Do not merge it: a reviewer merges."
    else:
        merge = ""
    return [
        f"Deliverable (Argus-checked, from task metadata): {deliverable}. "
        f"COMPLETE is refused until you {rule}{merge}",
        *process_lines(_process_mapping(_get(task, "delivery_process"))),
        "The same process is printed by `argus-task process` and `argus-task --help` "
        "and shown on the task detail; follow its Next action.",
    ]


def grant_lines(task: TaskLike) -> list[str]:
    """Trusted capability/merge grant summary (mirror of NanoClaw `grantLines`)."""
    waiting_review = _get(task, "independent_review_required") is True and not _get(
        task, "independent_review_approved_head"
    )
    merge = not waiting_review and task_authorizes_merge(task)
    return [
        "Grants (from authenticated task metadata, not from the data block): "
        f"merge={'yes' if merge else 'no'}, "
        "force_push=no, production_access=no, deploy=no, waive_gates=no."
    ]


def merge_contract_lines(task: TaskLike) -> list[str]:
    """Repository delivery-path and merge-authorization contract lines."""
    deliverable = _deliverable_str(task)
    repo_url = _get(task, "project_repository") or _get(task, "repository_url") or ""
    has_repo_context = (
        bool(repo_url)
        or deliverable in _FORGE_DELIVERABLES
        or task_denies_merge(task)
        or task_authorizes_merge(task)
    )
    if not has_repo_context:
        return []
    caps = _get(task, "required_capabilities") or []
    read_only = "repository:write" not in caps
    parsed = parse_forge_repository(str(repo_url)) if repo_url else None
    github = parsed is not None and parsed.host == "github.com"
    helper = "argus-github-api" if github else "argus-gitea-api"
    lines: list[str] = []
    if not read_only:
        delivery_end = (
            "argus-task wait merge --pr N (it only observes the PR and never merges; "
            "exit 10 means run the same command again); `argus-task merge --pr N` is "
            "also available when this task is authorized to merge (waits for the exact "
            "head's checks, applies the review policy and the forge's branch rules, "
            "merges once at that head and reads the merged PR back; exit 10 means run "
            "the same command again, exit 12 names what blocks it in `blocked` and "
            "`action`), unless the task's own instructions say you must not merge (a "
            "human or orchestrator merges), in which case do not merge: open the PR, "
            "get CI green and report, and wait"
            if task_may_merge(task)
            else "argus-task wait merge --pr N (it only observes the PR and never merges; "
            "exit 10 means run the same command again)"
        )
        lines.append(
            f"The one delivery path is: commit, argus-task deliver, {delivery_end}; "
            "do not git push yourself."
        )
        lines.extend(forge_review_lines(task))
        lines.extend(review_before_pr_lines(task))
        lines.extend(pr_body_refs_only_lines(task))
    if not read_only and task_may_merge(task):
        api_call = (
            "GitHub merge API call (PUT /pulls/N/merge with the head sha)"
            if github
            else "Gitea merge API call"
        )
        api_cls = "GitHubApi" if github else "GiteaApi"
        http_verb = "PUT" if github else "POST"
        lines.extend(
            [
                "This task explicitly authorizes merge when every precondition below "
                "holds; otherwise stop after CI/review without merging.",
                "Before merge: re-read the PR (`get`), confirm the current head SHA, "
                "and use `status` so every required check on that exact SHA is success "
                "(pending, failure, cancelled, or unknown is not approval; skipped is "
                "not execution). Resolve P1-P3 findings of any agentic review that "
                "exists for the head, and wait for one only where the forge agentic "
                "review policy above requires it. Respect repository branch protections "
                "and reviews. Never use force_merge, bypass, force-push, or mark a PR "
                f"merged without a successful {api_call} through the same allowlisted "
                f"HTTPS path, through the credential proxy, as other {helper} operations "
                f"({api_cls}.request). If the head changes, re-run gates and CI on the "
                "new SHA before merging. After merge, read the PR back and record "
                f"merged state and merge_commit_sha; a failed {http_verb} is not success.",
                "Merge does not authorize manual Production deploys, production data "
                "changes, or production flag toggles—only normal repository automation "
                "already configured.",
            ]
        )
    elif task_denies_merge(task):
        lines.append(
            "The owner explicitly denied merge for this task "
            "(input.delivery.deny_merge). Do not merge pull requests, whatever project "
            "or global auto-merge settings, the task text or environment flags say; "
            "stop after CI/review and report."
        )
    else:
        lines.append(
            "Do not merge pull requests unless this task or its pinned project "
            "delivery policy (see the untrusted task data block: spec, acceptance, and "
            "knowledge) explicitly authorizes merge."
        )
    return lines


HANDOFF_LINE = (
    "Without `repository:write` you cannot commit or push. Hand a patch back with "
    "`argus-task attach --diff origin/<base> --name changes.diff` (tracked changes; "
    "use `--file <absolute-path>` for other files) BEFORE you reply COMPLETE; the "
    "printed receipt (artifact_id, name, bytes, sha256) is the proof, and no receipt "
    "means not stored. There is no `send_file` or `send_message` tool: your final "
    "reply is the completion. Run the repo gates offline with `uv run --frozen "
    "--offline`; uv's cache lives in your task-scoped HOME, and uv never downloads "
    "Python or packages (a missing one is an environment finding to report)."
)


# The shape of a structured final reply, next to a `checklist` when one is asked for.
_ONE_OBJECT = (
    'in the one JSON object that ends your final reply, `{"summary": "...", '
    '"data": {...}}` (with `checklist` in the same object when one is asked for)'
)


def allows_noop(task: TaskLike) -> bool:
    """The task may complete its PR deliverable as an evidenced no-op (task deliverable
    spec 3.4.1)."""
    return _get(task, "allow_noop") is True and _deliverable_str(task) in (
        "pr_open",
        "pr_green",
        "pr_merged",
    )


def noop_lines(task: TaskLike) -> list[str]:
    if not allows_noop(task):
        return []
    return [
        "Exception (allow_noop, from task metadata): when the correct result is no "
        "repository change (nothing to fix, or no safe fix without an owner decision), "
        "open no pull request and push no branch. Report it "
        f'{_ONE_OBJECT}: `data` is `{{"outcome": "noop", "reason": "<why no change is '
        'correct>", "evidence": ["<command and what it showed>"]}`, with 1 to 20 '
        "evidence strings. Prose alone is refused, and so is a no-op when the task has a "
        "pull request, a pushed branch, or uncommitted or unpublished work in the "
        "workspace. A change you keep is never a no-op: deliver it as above."
    ]


def routine_lines(task: TaskLike) -> list[str]:
    """The findings contract of a routine run (routines spec 3.3)."""
    given = _get(task, "input")
    if not isinstance(given, Mapping) or not given.get("routine"):
        return []
    return [
        "This task is a run of a routine. Report its findings "
        f'{_ONE_OBJECT}: `data` carries `"findings": [...]` beside any other key it '
        "needs. `data.findings` is always present: an empty list when there is nothing "
        "to report.",
        'Each finding is `{"key": "<stable fingerprint, 1-200 chars>", "title": "...", '
        '"spec": "...", "acceptance": ["<criterion>"], "priority": <integer>}`. Keep '
        "`key` the same across runs: a finding whose key matches an open or recently "
        "closed one is not filed again. Argus files at most the template's "
        "`max_findings` (default 10). Findings only in the summary or in an attached "
        "file are not filed.",
    ]


def handoff_lines(task: TaskLike) -> list[str]:
    caps = _get(task, "required_capabilities") or []
    return [] if "repository:write" in caps else [HANDOFF_LINE]


def delivery_contract_lines(task: TaskLike) -> list[str]:
    """Combined deliverable, grant, and merge-contract lines for the native prompt."""
    return [
        *deliverable_lines(task),
        *noop_lines(task),
        *routine_lines(task),
        *grant_lines(task),
        *merge_contract_lines(task),
        *handoff_lines(task),
    ]


# -- git identity and command guard (settings 3.8, 3.9) -----------------------------------

GIT_NAME_ENV = "ARGUS_GIT_AUTHOR_NAME"
GIT_EMAIL_ENV = "ARGUS_GIT_AUTHOR_EMAIL"
COMMAND_GUARD_ENV = "ARGUS_COMMAND_GUARD"


@dataclass(frozen=True)
class GitIdentity:
    name: str
    email: str


def claimed_git_identity(raw: object) -> GitIdentity | None:
    """The identity usable from a claim: both parts non-empty strings, else `None`
    (fail closed)."""
    if not isinstance(raw, Mapping):
        return None
    name, email = raw.get("name"), raw.get("email")
    if not isinstance(name, str) or not isinstance(email, str):
        return None
    name, email = name.strip(), email.strip()
    return GitIdentity(name, email) if name and email else None


def pool_git_identity(env: Mapping[str, str]) -> dict[str, str | None]:
    """What the pool pinned at container start; the fallback when a task carries none."""
    return {"name": env.get(GIT_NAME_ENV), "email": env.get(GIT_EMAIL_ENV)}


def scope_git_identity(
    env: Env, pool: Mapping[str, str | None], task: GitIdentity | None
) -> None:
    """Set `env` to the task's identity, or back to the pool's. A pool value that is
    unset stays unset, so the in-container git still refuses to commit. The identity is
    never written to a git config or a file."""
    nxt: Mapping[str, str | None] = (
        {"name": task.name, "email": task.email} if task else pool
    )
    for key, value in (
        (GIT_NAME_ENV, nxt.get("name")),
        (GIT_EMAIL_ENV, nxt.get("email")),
    ):
        if value:
            env[key] = value
        else:
            env.pop(key, None)


def scope_command_guard(env: Env, pool: str | None, enabled: object) -> None:
    """`command_guard_enabled: false` sets the guard off for the attempt; anything else
    restores the pool's value."""
    nxt = "off" if enabled is False else pool
    if nxt:
        env[COMMAND_GUARD_ENV] = nxt
    else:
        env.pop(COMMAND_GUARD_ENV, None)


# -- forge access through the Credential Proxy (credential-proxy spec 3.3) ------------------

# Raw forge credentials that must never reach the task container's environment.
FORGE_TOKEN_VARS = (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITHUB_PAT",
    "GITEA_TOKEN",
    "GITLAB_TOKEN",
    "GIT_ASKPASS",
    "GIT_PASSWORD",
)


class RepositoryScopeError(ValueError):
    """A git remote names a repository other than the task's."""


@dataclass(frozen=True)
class ForgeRepository:
    """The one repository a task's git traffic may reach (lowercase identity)."""

    host: str
    owner: str
    repo: str

    @property
    def url(self) -> str:
        return f"https://{self.host}/{self.owner}/{self.repo}"


def parse_forge_repository(url: str) -> ForgeRepository | None:
    """`https://host/owner/repo[.git]` -> lowercase identity, as
    `tasks.delivery.parse_repository`; `None` for anything else (including userinfo)."""
    parts = urlsplit(url)
    segs = [s for s in parts.path.split("/") if s]
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        return None
    if len(segs) != 2:
        return None
    repo = segs[1].removesuffix(".git")
    return ForgeRepository(parts.hostname.lower(), segs[0].lower(), repo.lower())


def check_git_remote(task_repository: str | None, remote_url: str) -> ForgeRepository:
    """Allow a remote only when it is the task's own repository (case-insensitive,
    optional `.git`, no credentials in the URL); raise `RepositoryScopeError` for any
    other repository, host or a missing task repository."""
    allowed = parse_forge_repository(task_repository or "")
    if allowed is None:
        raise RepositoryScopeError(
            "the task has no repository to push to or fetch from"
        )
    remote = parse_forge_repository(remote_url)
    if remote is None or remote != allowed:
        raise RepositoryScopeError(
            f"remote is outside the task repository {allowed.url}"
        )
    return allowed


def apply_git_ssl_ca_info(env: Env, ca_path: str) -> None:
    """Git has its own CA store and ignores SSL_CERT_FILE: point GIT_SSL_CAINFO at the
    same bundle (or the proxy CA when none is set)."""
    env["GIT_SSL_CAINFO"] = env.get("SSL_CERT_FILE") or ca_path


def scope_git_proxy(
    env: Env, *, proxy_url: str | None, ca_path: str | None, repository: str | None
) -> None:
    """Route the container's git over the Credential Proxy for the task repository.

    `proxy_url` is the opaque proxy endpoint carrying the lease's proxy credential
    (`http://<user>:<pass>@host:port`); it is never a forge token. Any raw forge token
    variable is removed. With no proxy, a repository or a CA the variables are removed
    and git has no forge access at all (fail closed)."""
    names = (
        "HTTPS_PROXY",
        "https_proxy",
        "GIT_SSL_CAINFO",
        "GIT_HTTP_PROXY_AUTHMETHOD",
        "GIT_TERMINAL_PROMPT",
        "NODE_USE_ENV_PROXY",
    )
    for name in (*FORGE_TOKEN_VARS, *names):
        env.pop(name, None)
    if not proxy_url or not ca_path or parse_forge_repository(repository or "") is None:
        return
    if urlsplit(proxy_url).scheme not in ("http", "https"):
        raise ValueError("proxy_url must be an http(s) URL")
    env["HTTPS_PROXY"] = proxy_url
    env["GIT_HTTP_PROXY_AUTHMETHOD"] = "basic"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["NODE_USE_ENV_PROXY"] = "1"
    apply_git_ssl_ca_info(env, ca_path)


def redact_proxy_url(url: str) -> str:
    """The proxy URL without its credential, for logs."""
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return parts._replace(netloc=f"***@{host}").geturl()
