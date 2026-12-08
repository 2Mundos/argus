"""Shared constants, delivery/ref helpers, findings formatting, and gate blocks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import aiosqlite
from argus_core.continuation import ArtifactKind
from argus_core.decisions import (
    GATE_DISABLED_GATE,
    NO_REVIEWER_GATE,
    REVIEW_FAILED_GATE,
    REVIEW_FAILED_OPTIONS,
    REVIEW_OPTIONS,
    REVIEWER_FAILED_GATE,
    Audience,
    DecisionKind,
)
from argus_core.delivery import FailedReviewer
from argus_core.settings import IndependentReviewSetting
from argus_core.tasks import (
    HARNESS_PROVIDERS,
    Action,
    TaskResult,
    TaskState,
)

from argus_api import model_policy
from argus_api.db import Tx, ts
from argus_api.decisions import store as decisions
from argus_api.errors import ValidationFailedError
from argus_api.events import record
from argus_api.tasks import continuation as cont
from argus_api.tasks import deliverable, review_policy


def get_model_policy_path() -> Path:
    from argus_api.tasks import independent_review

    return independent_review.model_policy_path


NO_INDEPENDENT_REVIEWER = "no_independent_reviewer"


NO_REVIEW_HEAD = "no_review_head"


REVIEW_FAILED = "review_failed"


AWAITING_FORGE = "awaiting_forge"


AWAITING_PR_OPEN = "awaiting_pr_open"


PR_OPEN_FAILED = "pr_open_failed"


PR_OPEN_HEAD_MISMATCH = "pr_open_head_mismatch"


PR_OPEN_UNAPPROVED = "pr_open_unapproved"


PR_OPEN_BLOCKS = (
    AWAITING_PR_OPEN,
    PR_OPEN_FAILED,
    PR_OPEN_HEAD_MISMATCH,
    PR_OPEN_UNAPPROVED,
)


_GATE_BLOCKS = (
    NO_INDEPENDENT_REVIEWER,
    NO_REVIEW_HEAD,
    REVIEW_FAILED,
    AWAITING_FORGE,
    *PR_OPEN_BLOCKS,
)


FORGE_FRESH_S = 120  # how old the forge read may be when the write uses it


PASSED_EVENT = "review.independent_passed"


WAITING_EVENT = "review.independent_awaiting_forge"


_GATE_WHY = {
    NO_REVIEWER_GATE: "no independent reviewer could be selected",
    REVIEWER_FAILED_GATE: "the reviewer failed to deliver a verdict",
    GATE_DISABLED_GATE: "independent review was switched off",
}


CHILD_FAILED_EVENT = "review.independent_child_failed"


RETRY_EVENT = "review.independent_retry"


CODE_REVIEW_KIND = "code_review"


REVIEW_KEYS = ("verdict", "findings", "head_sha", "fixed_head_sha", "tests")


VERIFICATION_KIND = "review_verification"


CHANGES_EVENT = "review.independent_changes_requested"


RESPONDED_EVENT = "review.findings_responded"


VERIFY_REQUESTED_EVENT = "review.finding_verification_requested"


VERIFIED_EVENT = "review.finding_verified"


VERIFY_SKIPPED_EVENT = "review.finding_verification_skipped"


REFUTED_EVENT = "review.independent_findings_refuted"


FIX_PUSHED_EVENT = "review.independent_fix_pushed"


FIX_VERDICT = "fixed"


_ROUND_VERDICTS = ("request_changes", FIX_VERDICT)


_SHA = re.compile(r"^[0-9a-f]{7,40}$")


_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


_ENGINE_PROVIDER = {
    **HARNESS_PROVIDERS,
    "agent": "cursor",
    "opencode": "openai",
}


_APPROVAL_LIFECYCLE_EVENTS = (
    PASSED_EVENT,
    review_policy.SKIPPED_EVENT,
    FIX_PUSHED_EVENT,
    "review.independent_void",
    "review.independent_changes_requested",
    "review.independent_requested",
    "review.independent_waived",
    CHILD_FAILED_EVENT,
)


_CHILD_OUTCOME_EVENTS = (
    PASSED_EVENT,
    FIX_PUSHED_EVENT,
    CHANGES_EVENT,
    REFUTED_EVENT,
    "review.independent_escalated",
    "review.independent_void",
)


FINDING_SHAPE = (
    "Each finding is an object: `id` (short slug, unique in the result: f1, f2, …),"
    " `priority` (P1, P2 or P3), `file` (repository-relative path), optional `lines`"
    " (N or N-M), `title` (one line, up to 120 characters), `description` (up to 2000"
    " characters), `evidence` {`kind`, `detail`} and, only for a finding raised again,"
    " `repeat_of` (`<child id>:<finding id>` of the earlier round's finding). Evidence"
    " `kind` is `test` (a failing test or command and its output), `reproduction`"
    " (steps run and what was seen) or `reading` (code reasoning only); `detail` is up"
    " to 2000 characters. A string finding, or a missing or empty field, is refused."
)


RESPONSE_SHAPE = (
    "Answer every finding by id in `data.review_responses` of your next COMPLETE:"
    ' `[{"id":"f1","status":"fixed"|"disputed","evidence":"..."}]`. `fixed` names the'
    " test or check that shows it; `disputed` explains why the finding is wrong, with a"
    " test, command output or code reference. A finding left unanswered is recorded as"
    " unanswered."
)


def normalise_result(kind: str, result: TaskResult) -> tuple[TaskResult, bool]:
    """Move a code_review's top-level verdict keys into `data` when `data` is absent.

    Only the three review keys move, nothing is invented: a missing one is left for the
    kind's schema to name. Other kinds drop the envelope untouched. Returns whether it
    moved anything."""
    if result.envelope is None:
        return result, False
    if kind != CODE_REVIEW_KIND or result.data is not None:
        return result.model_copy(update={"envelope": None}), False
    extra = sorted(set(result.envelope) - set(REVIEW_KEYS))
    if extra:
        raise ValidationFailedError(
            "result does not match its kind's schema",
            details=[
                f"top level: unexpected key {k}; the review envelope takes only"
                " verdict, findings, head_sha, fixed_head_sha and tests"
                for k in extra
            ],
        )
    return result.model_copy(
        update={"data": dict(result.envelope), "envelope": None}
    ), True


def _same_pr(a: str | None, b: str | None) -> bool:
    """True when both name the same PR (case-insensitive URL, or bare number matching
    the URL's trailing PR number). Different PR numbers never match."""
    if not a or not b:
        return False
    left = a.strip().lower().rstrip("/")
    right = b.strip().lower().rstrip("/")
    if left == right:
        return True
    lnum = left.lstrip("#")
    rnum = right.lstrip("#")
    if lnum.isdigit() and "/" in right:
        return right.rsplit("/", 1)[-1] == lnum
    if rnum.isdigit() and "/" in left:
        return left.rsplit("/", 1)[-1] == rnum
    return False


def _same_sha(a: str | None, b: str | None) -> bool:
    """Exact lowercase SHA equality; never approves a different or truncated SHA."""
    if not a or not b:
        return False
    return a.strip().lower() == b.strip().lower()


def _delivery_refs(
    row: aiosqlite.Row, result: TaskResult
) -> tuple[str | None, str | None]:
    """(pr_url_or_number, head_sha) when the task delivers code, else (None, None).

    Prefers the current completion's `result.data` and current attempt's progress
    over older continuation artifacts, picks the newest PR artifact by `observed_at`,
    and never carries an older PR's `head_sha` onto a replacement PR."""
    have = cont.load(row)
    art_pr: str | None = None
    art_sha: str | None = None
    prs = [a for a in have.artifacts if a.kind is ArtifactKind.PR]
    if prs:
        newest_pr = max(enumerate(prs), key=lambda p: (p[1].observed_at, p[0]))[1]
        art_pr = newest_pr.url or newest_pr.ref
        art_sha = newest_pr.head_sha
    commit_sha: str | None = None
    commits = [a for a in have.artifacts if a.kind is ArtifactKind.COMMIT]
    for a in sorted(commits, key=lambda c: c.observed_at, reverse=True):
        if a.head_sha:
            commit_sha = a.head_sha
            break
        if _SHA.fullmatch(a.ref):
            commit_sha = a.ref
            break

    data = result.data or {}
    data_pr = data["pr"] if isinstance(data.get("pr"), str) else None
    data_sha: str | None = None
    for key in ("head_sha", "sha", "commit"):
        val = data.get(key)
        if isinstance(val, str) and _SHA.fullmatch(val):
            data_sha = val
            break

    prog_pr: str | None = None
    prog_sha: str | None = None
    progress = row["progress_data"]
    if progress:
        try:
            pdata = json.loads(progress)
        except (TypeError, json.JSONDecodeError):
            pdata = {}
        if isinstance(pdata, dict):
            for key in ("sha", "head_sha"):
                val = pdata.get(key)
                if isinstance(val, str) and _SHA.fullmatch(val):
                    prog_sha = val
                    break
            if (
                isinstance(pdata.get("url"), str)
                and row["progress_kind"] == "pr_opened"
            ):
                prog_pr = pdata["url"]

    pr_url = data_pr or prog_pr or art_pr
    same_as_art_pr = pr_url is None or art_pr is None or _same_pr(pr_url, art_pr)
    head_sha = (
        data_sha
        or prog_sha
        or (art_sha if same_as_art_pr else None)
        or (commit_sha if same_as_art_pr else None)
    )
    if pr_url or head_sha:
        return pr_url, head_sha.lower() if head_sha else None
    # Fallback: the delivery extractor's PR reference (text/artifacts).
    return None, None


def _forge_head(pr: str | None, forge: deliverable.ForgeRead | None) -> str | None:
    """The forge's head for `pr` when the completion's forge read names that same PR.

    The forge reports the PR URL with its host and owner lowercased, while the worker
    may write them as it spelled them, so the comparison ignores case."""
    known = forge.delivery if forge is not None else None
    if known is None or known.head is None or not known.head.sha:
        return None
    if pr is not None and not _same_pr(pr, known.pr):
        return None
    return known.head.sha.lower()


async def _history_head(conn: aiosqlite.Connection, task_id: str) -> str | None:
    """The newest commit the task itself reported in its milestones (`ci_passed`,
    `branch`, ...), read from its progress history. The last resort before the gate
    blocks: the task's own record, not a guess, and it names a commit it pushed."""
    async with conn.execute(
        "SELECT data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = 'task.progress' ORDER BY id DESC",
        (task_id,),
    ) as cur:
        async for (raw,) in cur:
            data = json.loads(raw) if raw else None
            milestone = data.get("data") if isinstance(data, dict) else None
            if not isinstance(milestone, dict):
                continue
            for key in ("sha", "head_sha"):
                val = milestone.get(key)
                if isinstance(val, str) and _FULL_SHA.fullmatch(val):
                    return val.lower()
    return None


async def has_code_delivery(
    conn: aiosqlite.Connection,
    row: aiosqlite.Row,
    result: TaskResult,
    forge: deliverable.ForgeRead | None = None,
) -> tuple[str | None, str | None] | None:
    """None when the task delivers no code; else (pr, head_sha).

    Prefers the live head the forge reports for the task's PR (`forge`, read before
    the write) over older stored heads so review rounds always inspect the live head;
    without one the reviewer has no commit to read and the gate blocks (`no_review_head`)."""
    pr, sha = _delivery_refs(row, result)
    if pr is None and sha is None:
        # Try the full delivery extractor (needs a Task-shaped read).
        from argus_api.tasks import delivery
        from argus_api.tasks import service as tasks_svc

        task = await tasks_svc.get_task(conn, row["id"])
        # Attach the just-completed result so extract sees it (row may lag).
        task = task.model_copy(update={"result": result})
        ref = await delivery.reference(conn, task)
        if ref is None:
            return None
        pr = ref.url
    if (live_sha := _forge_head(pr, forge)) is not None:
        sha = live_sha
    if sha is None and pr is not None:
        sha = await _history_head(conn, row["id"])
    return pr, sha.lower() if sha else None


def delivery_branch(row: aiosqlite.Row) -> str:
    """The branch the task delivers on: its newest branch artifact, else the branch
    the channel creates for it (task workspace spec 3)."""
    branches = [a for a in cont.load(row).artifacts if a.kind is ArtifactKind.BRANCH]
    if branches:
        return max(branches, key=lambda a: a.observed_at).ref
    return f"argus/task-{row['id'][:8]}"


async def review_rounds(conn: aiosqlite.Connection, parent_id: str) -> int:
    """How many completed `code_review` children ended with request_changes or a fix."""
    async with conn.execute(
        "SELECT result FROM tasks WHERE parent_id = ? AND kind = ? AND state = ?",
        (parent_id, CODE_REVIEW_KIND, TaskState.SUCCEEDED),
    ) as cur:
        rows = await cur.fetchall()
    n = 0
    for (raw,) in rows:
        if not raw:
            continue
        try:
            data = json.loads(raw).get("data") or {}
        except json.JSONDecodeError:
            continue
        if data.get("verdict") in _ROUND_VERDICTS:
            n += 1
    return n


def check_findings(kind: str, data: dict[str, Any] | None) -> None:
    """Finding ids are unique in one result (review finding verification spec 3.1)."""
    if kind != CODE_REVIEW_KIND or not data:
        return
    ids = [
        f["id"]
        for f in data.get("findings") or []
        if isinstance(f, dict) and isinstance(f.get("id"), str)
    ]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        raise ValidationFailedError(
            "result does not match its kind's schema",
            details=[f"findings: id {i} is used more than once" for i in dup],
        )


def take_responses(
    kind: str, result: TaskResult
) -> tuple[TaskResult, list[Any] | None]:
    """Split `data.review_responses` off an implementer's result (spec 3.2): it is not
    part of any kind's result schema. None when the result carries none."""
    if (
        kind in (CODE_REVIEW_KIND, VERIFICATION_KIND)
        or not isinstance(result.data, dict)
        or "review_responses" not in result.data
    ):
        return result, None
    data = dict(result.data)
    raw = data.pop("review_responses")
    return result.model_copy(update={"data": data}), raw if isinstance(
        raw, list
    ) else []


def _result_data(raw: str | None) -> dict[str, Any]:
    try:
        data = (json.loads(raw) if raw else {}).get("data")
    except (json.JSONDecodeError, AttributeError):
        return {}
    return data if isinstance(data, dict) else {}


def _structured(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for f in data.get("findings") or [] if isinstance(f, dict)]


async def _review_children(
    conn: aiosqlite.Connection, parent_id: str
) -> list[aiosqlite.Row]:
    """The parent's `code_review` children, oldest first (round 1)."""
    async with conn.execute(
        "SELECT id, state, result FROM tasks WHERE parent_id = ? AND kind = ?"
        " ORDER BY rowid",
        (parent_id, CODE_REVIEW_KIND),
    ) as cur:
        return list(await cur.fetchall())


async def _event_data(
    conn: aiosqlite.Connection, parent_id: str, *kinds: str
) -> list[tuple[str, dict[str, Any]]]:
    marks = ",".join("?" * len(kinds))
    async with conn.execute(
        "SELECT kind, data FROM events WHERE subject_type = 'task' AND subject_id = ?"  # noqa: S608
        f" AND kind IN ({marks}) ORDER BY id",
        (parent_id, *kinds),
    ) as cur:
        out = []
        for r in await cur.fetchall():
            try:
                data = json.loads(r["data"] or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                out.append((r["kind"], data))
        return out


async def responses_by_child(
    conn: aiosqlite.Connection, parent_id: str
) -> dict[str, dict[str, dict[str, Any]]]:
    """child id -> finding id -> `{status, evidence}` the implementer answered."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for _, data in await _event_data(conn, parent_id, RESPONDED_EVENT):
        if isinstance(data.get("child_id"), str) and isinstance(
            data.get("responses"), dict
        ):
            out[data["child_id"]] = data["responses"]
    return out


async def record_responses(
    tx: Tx, row: aiosqlite.Row, raw: list[Any] | None, actor: str
) -> None:
    """Record the implementer's answers to the findings last sent back (spec 3.2).

    One entry per finding: a missing one is `unanswered` and never refuses the
    completion. Nothing is recorded when no round's findings await an answer."""
    pending = None
    for kind, data in await _event_data(
        tx.conn, row["id"], CHANGES_EVENT, RESPONDED_EVENT
    ):
        if kind == CHANGES_EVENT:
            pending = data.get("child_id")
        elif data.get("child_id") == pending:
            pending = None
    if not isinstance(pending, str):
        return
    async with tx.conn.execute(
        "SELECT result FROM tasks WHERE id = ?", (pending,)
    ) as cur:
        child = await cur.fetchone()
    findings = _structured(_result_data(child["result"] if child else None))
    given: dict[str, dict[str, Any]] = {}
    for entry in raw or []:
        if (
            isinstance(entry, dict)
            and entry.get("status") in ("fixed", "disputed")
            and isinstance(entry.get("id"), str)
            and entry["id"] not in given
        ):
            given[entry["id"]] = {
                "status": entry["status"],
                "evidence": str(entry.get("evidence") or "")[:2000],
            }
    responses = {
        f["id"]: given.get(f["id"], {"status": "unanswered", "evidence": ""})
        for f in findings
        if isinstance(f.get("id"), str)
    }
    await record(
        tx,
        actor,
        "task",
        row["id"],
        RESPONDED_EVENT,
        {"child_id": pending, "responses": responses},
    )


def _finding_lines(
    f: dict[str, Any],
    rounds: dict[str, int],
    responses: dict[str, dict[str, dict[str, Any]]],
) -> list[str]:
    where = f"{f.get('file', '?')}" + (f":{f['lines']}" if f.get("lines") else "")
    evidence = f.get("evidence") if isinstance(f.get("evidence"), dict) else {}
    head = f"- [{f['id']}] {f.get('priority', '?')} `{where}`: {f.get('title', '')}"
    lines = [head, f"  {f.get('description', '')}"]
    if evidence:
        lines.append(f"  Evidence ({evidence.get('kind')}): {evidence.get('detail')}")
    earlier = str(f.get("repeat_of") or "")
    if earlier:
        child, _, fid = earlier.partition(":")
        before = responses.get(child, {}).get(fid, {}).get("status", "unanswered")
        n = rounds.get(child)
        lines.append(
            f"  Raised again (round {n if n else '?'}); your earlier response: {before}."
        )
    return lines


async def _findings_text(
    conn: aiosqlite.Connection,
    parent_id: str,
    findings: list[Any],
    refuted: list[tuple[dict[str, Any], str]] | None = None,
) -> str:
    """The Review findings section handed to the implementer: ids, responses to earlier
    rounds, repeats marked, and the findings the verifier refuted (spec 3.2, 3.3)."""
    rounds = {
        c["id"]: n for n, c in enumerate(await _review_children(conn, parent_id), 1)
    }
    responses = await responses_by_child(conn, parent_id)
    lines: list[str] = []
    for f in findings:
        if isinstance(f, dict) and isinstance(f.get("id"), str):
            lines += _finding_lines(f, rounds, responses)
        elif isinstance(f, dict):
            lines.append(f"- {json.dumps(f, ensure_ascii=False)}")
        else:
            lines.append(f"- {f}")
    text = "\n".join(lines) if lines else "- (no details)"
    if any(isinstance(f, dict) and "id" in f for f in findings):
        text += f"\n\n{RESPONSE_SHAPE}"
    if refuted:
        text += (
            "\n\nRefuted by the verifier (not required; listed with the refutation):\n"
            + "\n".join(
                f"- [{f['id']}] {f.get('priority', '?')} {f.get('title', '')}: {why}"
                for f, why in refuted
            )
        )
    return text


async def _prior_rounds_text(conn: aiosqlite.Connection, parent_id: str) -> str:
    """What the next reviewer receives: the earlier findings and the responses (spec 3.2)."""
    responses = await responses_by_child(conn, parent_id)
    blocks: list[str] = []
    for n, child in enumerate(await _review_children(conn, parent_id), 1):
        data = _result_data(child["result"])
        if (
            child["state"] != TaskState.SUCCEEDED
            or data.get("verdict") != "request_changes"
        ):
            continue
        lines = []
        for f in _structured(data):
            if not isinstance(f.get("id"), str):
                continue
            got = responses.get(child["id"], {}).get(f["id"])
            answer = (
                f"{got['status']}: {got['evidence']}".rstrip(": ")
                if got
                else "no response yet"
            )
            lines.append(
                f"- `{child['id']}:{f['id']}` {f.get('priority', '?')} {f.get('title', '')}"
                f" (`{f.get('file', '?')}`) — implementer: {answer}"
            )
        if lines:
            blocks.append(f"Round {n}:\n" + "\n".join(lines))
    if not blocks:
        return ""
    return (
        "\n\nEarlier rounds of this review, with the implementer's responses:\n\n"
        + "\n\n".join(blocks)
        + "\n\nDrop a finding the implementer disputed, or raise it again with"
        " `repeat_of` (`<child id>:<finding id>` as listed above) and new evidence."
        " Do not raise a disputed finding again without new evidence."
    )


async def _send_findings(
    tx: Tx,
    parent: aiosqlite.Row,
    child: aiosqlite.Row,
    findings: list[Any],
    rounds: int,
    actor: str,
    *,
    refuted: list[tuple[dict[str, Any], str]] | None = None,
) -> None:
    """Send a request_changes verdict's findings to the implementer (a new attempt)."""
    from argus_api.tasks import service as tasks_svc

    notes = await _findings_text(tx.conn, parent["id"], findings, refuted)
    spec = parent["spec"] + (
        f"\n\n## Review findings (attempt {parent['attempt']})\n\n{notes}"
    )
    await tasks_svc._apply(
        tx,
        parent,
        Action.REJECT,
        actor,
        set_={"spec": spec, "block_reason": None},
        data={"notes": notes, "independent_review": True},
        open_review_decision=False,
    )
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        CHANGES_EVENT,
        {"child_id": child["id"], "round": rounds},
    )


async def _block(
    tx: Tx, parent: aiosqlite.Row, reason: str, actor: str, **data: Any
) -> None:
    """Leave the parent in_review with a visible block_reason (no silent skip)."""
    await tx.conn.execute(
        "UPDATE tasks SET block_reason = ?, updated_at = ? WHERE id = ?",
        (reason, ts(tx.now), parent["id"]),
    )
    await record(
        tx,
        actor,
        "task",
        parent["id"],
        "review.independent_blocked",
        {"reason": reason, **data},
    )


async def _open_blocked_decision(
    tx: Tx,
    parent: aiosqlite.Row,
    reason: str,
    question: str,
    actor: str,
    skipped: list[dict[str, Any]] | None = None,
) -> None:
    """Open at most one actionable `review` decision (retry_reviewer,
    approve_without_review, cancel) when the independent review gate blocks."""
    if parent["state"] != TaskState.IN_REVIEW:
        return
    if await decisions.open_ids(tx.conn, "task", parent["id"], (DecisionKind.REVIEW,)):
        return
    if await has_active_reviewer(tx.conn, parent["id"]):
        return
    failed = [
        {k: a.get(k) for k in ("child_id", "state", "error_class", "alternative")}
        for a in await failed_reviewers(tx.conn, parent["id"])
    ]
    await decisions.open_decision(
        tx,
        subject_type="task",
        subject_id=parent["id"],
        kind=DecisionKind.REVIEW,
        question=question,
        options=list(REVIEW_FAILED_OPTIONS),
        audience=Audience.HUMAN,
        requested_by=actor,
        payload={
            "gate": REVIEW_FAILED_GATE,
            "reason": reason,
            "failed": failed,
            **({"skipped": skipped} if skipped else {}),
        },
    )


async def _no_head(tx: Tx, parent: aiosqlite.Row, pr: str | None, actor: str) -> None:
    """No commit to review: block `no_review_head` and leave exactly one operator
    decision with the review-failed choices (retry, approve without review, cancel)."""
    await _block(tx, parent, NO_REVIEW_HEAD, actor, pr=pr)
    await _open_blocked_decision(
        tx,
        parent,
        NO_REVIEW_HEAD,
        (
            f"Argus cannot name the commit to review for {parent['title']!r}"
            f" (pull request {pr or 'unknown'}: the forge reported no head)."
            " Retry the review, approve without independent review, or cancel?"
        ),
        actor,
    )


async def has_active_reviewer(
    conn: aiosqlite.Connection, parent_id: str, *, except_id: str | None = None
) -> bool:
    async with conn.execute(
        "SELECT 1 FROM tasks WHERE parent_id = ? AND id IS NOT ? AND kind IN (?, ?)"
        " AND state NOT IN (?, ?, ?) LIMIT 1",
        (
            parent_id,
            except_id,
            CODE_REVIEW_KIND,
            VERIFICATION_KIND,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        ),
    ) as cur:
        return await cur.fetchone() is not None


async def open_manual_review(
    tx: Tx, parent: aiosqlite.Row, gate: str, actor: str
) -> str | None:
    """Keep the in_review invariant: a parent waits on an open review decision or an
    active reviewer, never neither. Opens the regular review decision, with `gate`
    (`MANUAL_REVIEW_GATES`) in its payload, when the parent has neither; otherwise a
    no-op, so every loss path may call it. Returns the new decision id."""
    if parent["state"] != TaskState.IN_REVIEW:
        return None
    if await decisions.open_ids(tx.conn, "task", parent["id"], (DecisionKind.REVIEW,)):
        return None
    if await has_active_reviewer(tx.conn, parent["id"]):
        return None
    failed = [
        {k: a.get(k) for k in ("child_id", "state", "error_class", "alternative")}
        for a in await failed_reviewers(tx.conn, parent["id"])
    ]
    return await decisions.open_decision(
        tx,
        subject_type="task",
        subject_id=parent["id"],
        kind=DecisionKind.REVIEW,
        question=(
            f"Review the result of {parent['title']!r} (attempt {parent['attempt']})."
            f" The independent review did not complete ({_GATE_WHY[gate]}); review it"
            " manually."
        ),
        options=list(REVIEW_OPTIONS),
        audience=Audience.HUMAN,
        requested_by=actor,
        payload={"gate": gate, "failed": failed},
    )


async def clear_gate_block(tx: Tx, task_id: str) -> None:
    """Drop a gate block_reason once the operator's review decision settled the task."""
    marks = ",".join("?" * len(_GATE_BLOCKS))
    await tx.conn.execute(
        f"UPDATE tasks SET block_reason = NULL WHERE id = ?"  # noqa: S608
        f" AND block_reason IN ({marks})",
        (task_id, *_GATE_BLOCKS),
    )


async def _manual_unless_escalating(
    tx: Tx,
    parent: aiosqlite.Row,
    none_eligible: str,
    actor: str,
    skipped: list[dict[str, Any]] | None = None,
) -> None:
    """A blocked spawn leaves the parent with one actionable review decision
    (retry_reviewer, approve_without_review, cancel), except where the caller
    escalates itself (`none_eligible` is REVIEW_FAILED)."""
    if none_eligible != REVIEW_FAILED:
        await _open_blocked_decision(
            tx,
            parent,
            NO_INDEPENDENT_REVIEWER,
            (
                f"No eligible independent reviewer is available for {parent['title']!r}"
                f" (attempt {parent['attempt']}). Retry the reviewer, approve without"
                " independent review, or cancel?"
            ),
            actor,
            skipped,
        )


async def _gate_events(conn: aiosqlite.Connection, parent_id: str) -> list[Any]:
    async with conn.execute(
        "SELECT kind, data FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind IN (?, ?) ORDER BY id",
        (parent_id, CHILD_FAILED_EVENT, RETRY_EVENT),
    ) as cur:
        return list(await cur.fetchall())


async def failed_reviewers(
    conn: aiosqlite.Connection, parent_id: str
) -> list[dict[str, Any]]:
    """Data of the `review.independent_child_failed` events since the last operator
    retry, oldest first. The retry starts a new window and its own bound."""
    out: list[dict[str, Any]] = []
    for row in await _gate_events(conn, parent_id):
        if row["kind"] == RETRY_EVENT:
            out = []
        else:
            out.append(json.loads(row["data"]))
    return out


async def failed_reviewer_summaries(
    conn: aiosqlite.Connection, parent_id: str
) -> list[FailedReviewer]:
    return [
        FailedReviewer(
            child_task_id=d["child_id"],
            state=d["state"],
            error_class=d.get("error_class"),
            account=d.get("account"),
            model=d.get("model"),
        )
        for d in await failed_reviewers(conn, parent_id)
    ]


async def _child_facts(
    conn: aiosqlite.Connection, child: aiosqlite.Row
) -> dict[str, Any]:
    """Alternative, account and model the child last ran on, when known."""
    alternative = None
    async with conn.execute(
        "SELECT selection FROM task_execution_routes WHERE task_id = ?", (child["id"],)
    ) as cur:
        picked = await cur.fetchone()
    if picked and picked["selection"]:
        alternative = json.loads(picked["selection"])["alternative"]["id"]
    elif child["execution_route"]:
        alternative = (
            json.loads(child["execution_route"]).get("review", {}).get("selected")
        )
    async with conn.execute(
        "SELECT account_id, provider, observed_model, configured_model"
        " FROM model_executions WHERE task_id = ? ORDER BY recorded_at DESC, id DESC"
        " LIMIT 1",
        (child["id"],),
    ) as cur:
        run = await cur.fetchone()
    return {
        "alternative": alternative or None,
        "account": run["account_id"] if run else None,
        "provider": run["provider"] if run else None,
        "model": (run["observed_model"] or run["configured_model"]) if run else None,
    }


async def _load_settings(
    conn: aiosqlite.Connection, project: str
) -> tuple[IndependentReviewSetting, model_policy.Policy]:
    from argus_api.settings import service as settings_svc

    setting = await settings_svc.get_review(conn, get_model_policy_path(), project)
    policy, _ = await settings_svc.effective_model_policy(
        conn, get_model_policy_path(), project
    )
    return setting, policy


async def _current_target(
    conn: aiosqlite.Connection,
    parent: aiosqlite.Row,
    child_input: dict[str, Any],
    forge: deliverable.ForgeRead | None = None,
) -> tuple[str | None, str | None]:
    """(pr, head_sha) a respawned reviewer targets: the parent's current delivery
    when it names a different PR with a head (a follow-up PR bound after the ended
    reviewer was spawned), else what the ended reviewer was assigned."""
    old_pr, old_sha = child_input.get("pr"), child_input.get("head_sha")
    result = (
        TaskResult.model_validate_json(parent["result"])
        if parent["result"]
        else TaskResult(summary=".")
    )
    refs = await has_code_delivery(conn, parent, result, forge)
    if refs is None:
        return old_pr, old_sha
    pr, sha = refs
    if pr and sha and (not old_pr or not _same_pr(old_pr, pr)):
        return pr, sha
    return old_pr, old_sha


async def _child_already_processed(
    conn: aiosqlite.Connection, parent_id: str, child_id: str
) -> bool:
    marks = ",".join("?" * len(_CHILD_OUTCOME_EVENTS))
    async with conn.execute(
        f"SELECT data FROM events WHERE subject_type = 'task'"  # noqa: S608
        f" AND subject_id = ? AND kind IN ({marks})",
        (parent_id, *_CHILD_OUTCOME_EVENTS),
    ) as cur:
        for (raw,) in await cur.fetchall():
            if raw and json.loads(raw).get("child_id") == child_id:
                return True
    return False
