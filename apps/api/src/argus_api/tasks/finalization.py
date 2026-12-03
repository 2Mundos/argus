"""What follows an attempt's execution (task finalization spec): when the claim
ended, the worker's checkpoint follow-up, and the derived step shown on the read."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

import aiosqlite
from argus_core.agents import LOST_AFTER_S
from argus_core.delivery import PrState
from argus_core.tasks import PriorWorkspace
from pydantic import BaseModel, ConfigDict, Field, field_validator

from argus_api import events
from argus_api.db import Database, Tx, ts
from argus_api.errors import ConflictError, NotFoundError
from argus_api.tasks.reads import get_task

if TYPE_CHECKING:  # delivery imports the fleet, which imports this package
    from argus_api.tasks import delivery

# A follow-up that reported `running` and then stayed silent this long is `unknown`.
CHECKPOINT_STALE_S = 600
# Claim endings the worker itself reported: only these time the agent's execution.
WORKER_ENDS = frozenset({"complete", "fail", "block"})


class CheckpointReport(BaseModel):
    state: Literal["running", "saved", "nothing_to_save", "failed"]
    detail: str | None = Field(default=None, max_length=200)
    """The `checkpoint:` reference (saved) or the `env_checkpoint_*` reason (failed)."""


class CheckpointResolutionRecord(BaseModel):
    """The node-side evidence of `resolveStaleCheckpoint` (`resolution.json`, these
    fields only): which checkpoint it verified, against which published commit."""

    model_config = ConfigDict(extra="forbid")

    checkpoint_id: str = Field(pattern=r"^[0-9]{14}-[0-9a-f]{12}$")
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    published_sha: str = Field(pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")
    node_id: str = Field(min_length=1, max_length=200)
    task_id: str = Field(min_length=1, max_length=200)
    repository_url: str = Field(min_length=1, max_length=500)

    def digest(self) -> str:
        """sha256 of the canonical JSON: sorted keys, no whitespace."""
        canonical = json.dumps(
            self.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class Publication:
    """What the forge said about the task's PR, read outside any write transaction."""

    ref: "delivery.PrRef"
    snap: "delivery.ForgeSnapshot"
    head_in_merge: bool | None = None
    """The forge's answer to "is the PR head contained in the merge commit"; None when
    it could not say."""


class CheckpointAttestation(BaseModel):
    """Admin attestation that one ended attempt left no unpublished work."""

    reason: str = Field(min_length=1, max_length=500)
    owner_agent_id: str | None = Field(default=None, min_length=1, max_length=200)
    override_failed: bool = False
    """Supersede a recorded `failed` checkpoint state; no other state is replaced."""
    resolved_checkpoint: str | None = Field(
        default=None, pattern=r"^checkpoint:[0-9]{14}-[0-9a-f]{12}:[0-9a-f]{64}$"
    )
    """The `checkpoint:` reference of a recorded `saved` state; must equal the recorded one."""
    published_sha: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$"
    )
    """The commit the work was published as; must equal the forge-observed merge commit."""
    resolution: CheckpointResolutionRecord | None = None
    """The record the node that holds the bytes wrote when it verified them."""
    resolution_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    """sha256 of the record's canonical JSON; recomputed here from `resolution`."""

    @field_validator("reason")
    @classmethod
    def _non_blank_reason(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned


class CheckpointAttestationResult(BaseModel):
    task_id: str
    attempt: int
    attempt_id: int
    owner_agent_id: str
    owner_status: Literal["live", "stale", "ended", "unknown"]
    checkpoint_state: Literal["nothing_to_save"]
    previous_state: str | None = None
    attested_at: datetime
    actor: str
    reason: str
    resolved_checkpoint: str | None = None
    published_sha: str | None = None


class CheckpointFacts(BaseModel):
    state: Literal["running", "saved", "nothing_to_save", "failed", "unknown"]
    started_at: datetime | None
    ended_at: datetime | None
    duration_s: int | None
    detail: str | None


class Finalization(BaseModel):
    attempt: int
    step: Literal["executing", "finalizing_checkpoint", "finished", "unknown"]
    claim_ended_at: datetime | None
    claim_end_action: str | None
    execution_s: int | None
    checkpoint: CheckpointFacts | None


OwnerStatus = Literal["live", "stale", "ended", "unknown"]


class WorkspaceFacts(BaseModel):
    """Who holds the task's current workspace and whether its work is recoverable.
    Never a path or a checkpoint reference: the API knows neither."""

    owner_agent_id: str
    owner_node_id: str | None = None
    """The node the owner last reported on heartbeat; null when it reported none."""
    owner_status: OwnerStatus = "unknown"
    """`live` while the owner is active or draining and heard from within the loss
    threshold; `stale` when it has gone silent past it; `ended` when gone or lost;
    `unknown` when there is no agent row."""
    checkpoint: Literal["available", "unavailable", "unknown"]


_CHECKPOINT_STATUS: dict[str | None, Literal["available", "unavailable"]] = {
    "saved": "available",
    "failed": "unavailable",
    "nothing_to_save": "unavailable",
}


_REPORTED_STATES = frozenset({"running", "saved", "nothing_to_save", "failed"})


def _owner_node_id(runtime: str | None) -> str | None:
    """The `node_id` in an agent's self-reported runtime JSON, or None."""
    if not runtime:
        return None
    try:
        value = json.loads(runtime)
    except (TypeError, ValueError):
        return None
    node = value.get("node_id") if isinstance(value, dict) else None
    return node if isinstance(node, str) and node else None


def _owner_status(
    state: str | None, heartbeat: str | None, now: datetime
) -> OwnerStatus:
    """Whether the owner is still around, from its stored state and heartbeat."""
    if state is None:
        return "unknown"
    if state in ("gone", "lost"):
        return "ended"
    if state not in ("active", "draining"):
        return "unknown"
    if heartbeat is None:
        return "stale"
    silent = (now - datetime.fromisoformat(heartbeat)).total_seconds()
    return "stale" if silent > LOST_AFTER_S else "live"


def workspace_facts(row: aiosqlite.Row | None, now: datetime) -> WorkspaceFacts | None:
    """The newest attempt's worker and checkpoint status; None with no attempt.
    `running`, no step recorded and any unrecognised state are `unknown`."""
    if row is None:
        return None
    return WorkspaceFacts(
        owner_agent_id=row["agent_id"],
        owner_node_id=_owner_node_id(row["owner_runtime"]),
        owner_status=_owner_status(
            row["owner_state"], row["owner_last_heartbeat_at"], now
        ),
        checkpoint=_CHECKPOINT_STATUS.get(row["checkpoint_state"], "unknown"),
    )


async def prior_workspaces(
    conn: aiosqlite.Connection, task_id: str, attempt: int, now: datetime
) -> list[PriorWorkspace]:
    """The workspace owner and checkpoint step of every earlier claim row of
    `task_id` across all retry generations, oldest first (ordered by
    `task_attempts.id`, excluding the current claim's row). The claim hands it
    to the channel, so a worker on another instance knows where earlier work
    may live."""
    async with conn.execute(
        "SELECT t.*, a.state AS owner_state,"
        " a.last_heartbeat_at AS owner_last_heartbeat_at, a.runtime AS owner_runtime"
        " FROM task_attempts t LEFT JOIN agents a ON a.id = t.agent_id"
        " WHERE t.task_id = ? AND t.id < ("
        "  SELECT max(id) FROM task_attempts WHERE task_id = ? AND attempt = ?)"
        " ORDER BY t.id",
        (task_id, task_id, attempt),
    ) as cur:
        rows = await cur.fetchall()
    return [
        PriorWorkspace(
            attempt=row["attempt"],
            owner_agent_id=row["agent_id"],
            owner_node_id=_owner_node_id(row["owner_runtime"]),
            owner_status=_owner_status(
                row["owner_state"], row["owner_last_heartbeat_at"], now
            ),
            checkpoint_state=row["checkpoint_state"]
            if row["checkpoint_state"] in _REPORTED_STATES
            else None,
            completed=row["claim_end_action"] == "complete",
        )
        for row in rows
    ]


async def record_claim_end(tx: Tx, task_id: str, attempt: int, action: str) -> None:
    """The claim of `attempt` ended now, by `action` (called where a task leaves
    `claimed`). Only the attempt's newest row, and only once."""
    await tx.conn.execute(
        "UPDATE task_attempts SET claim_ended_at = ?, claim_end_action = ?"
        " WHERE claim_ended_at IS NULL AND id = ("
        " SELECT max(id) FROM task_attempts WHERE task_id = ? AND attempt = ?)",
        (ts(tx.now), action, task_id, attempt),
    )


async def report_checkpoint(
    tx: Tx, agent_id: str, task_id: str, attempt: int, report: CheckpointReport
) -> None:
    """The worker's checkpoint step for an attempt whose claim has ended. Fenced by
    the attempt's own row (spec 3.3); it never writes `tasks`."""
    async with tx.conn.execute(
        "SELECT * FROM task_attempts WHERE id = ("
        " SELECT max(id) FROM task_attempts WHERE task_id = ? AND attempt = ?)",
        (task_id, attempt),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"task {task_id} has no attempt {attempt}")
    if row["agent_id"] != agent_id:
        raise ConflictError(
            f"attempt {attempt} of task {task_id} was not held by this agent",
            code="not_attempt_holder",
        )
    if row["claim_ended_at"] is None:
        raise ConflictError(
            f"attempt {attempt} of task {task_id} is still running", code="claim_open"
        )
    state = row["checkpoint_state"]
    if report.state == "running":
        if state is None:
            await tx.conn.execute(
                "UPDATE task_attempts SET checkpoint_state = 'running',"
                " checkpoint_started_at = ? WHERE id = ?",
                (ts(tx.now), row["id"]),
            )
        return
    if state == report.state:
        return
    if state != "running":
        raise ConflictError(
            "the checkpoint step is "
            + ("not started" if state is None else f"already {state}"),
            code="checkpoint_closed" if state else "checkpoint_not_started",
        )
    await tx.conn.execute(
        "UPDATE task_attempts SET checkpoint_state = ?, checkpoint_ended_at = ?,"
        " checkpoint_detail = ? WHERE id = ?",
        (report.state, ts(tx.now), report.detail, row["id"]),
    )
    if report.state == "failed" and row["claim_end_action"] == "complete":
        # The accepted completion stands; the failed step is only an audit note.
        await events.record(
            tx,
            agent_id,
            "task",
            task_id,
            "task.checkpoint_failed_after_completion",
            {"attempt": attempt, "attempt_id": row["id"], "detail": report.detail},
        )


FENCE_REFUSALS = frozenset(
    {
        "env_workspace_prior_unverified",
        "env_workspace_prior_unavailable",
        # Refused at runtime preparation, before any workspace exists.
        "runtime_base_not_allowed",
    }
)


async def record_refused_claim(tx: Tx, task_id: str, attempt: int, reason: str) -> None:
    """The workspace fence refused this claim before the worker created or changed
    anything, so it holds no unpublished work: record `nothing_to_save` with the claim end,
    durably, instead of relying on a follow-up report that can be lost. Only the fence's
    own reasons, and only a step nobody reported yet (task workspace 3.7)."""
    if reason not in FENCE_REFUSALS:
        return
    await tx.conn.execute(
        "UPDATE task_attempts SET checkpoint_state = 'nothing_to_save',"
        " checkpoint_started_at = ?, checkpoint_ended_at = ?, checkpoint_detail = ?"
        " WHERE checkpoint_state IS NULL AND claim_ended_at IS NOT NULL AND id = ("
        " SELECT max(id) FROM task_attempts WHERE task_id = ? AND attempt = ?)",
        (
            ts(tx.now),
            ts(tx.now),
            f"{reason}: refused before a workspace was created"[:200],
            task_id,
            attempt,
        ),
    )


def is_resolution(body: CheckpointAttestation) -> bool:
    return any(
        v is not None
        for v in (
            body.resolved_checkpoint,
            body.published_sha,
            body.resolution,
            body.resolution_digest,
        )
    )


async def observe_publication(
    db: Database,
    checker: "delivery.PrChecker",
    task_id: str,
    body: CheckpointAttestation,
) -> Publication | None:
    """The forge's own account of the task's PR for a resolution, read before the write
    (no network inside a write transaction). None when the request is not a resolution;
    a resolution whose PR Argus cannot name or read is refused: nothing is assumed."""
    if not is_resolution(body):
        return None
    from argus_api.tasks import delivery

    async with db.read() as conn:
        task = await get_task(conn, task_id)
        ref = await delivery.reference(conn, task)
        if ref is None:
            raise ConflictError(
                f"task {task_id} has no pull request Argus can verify",
                code="publication_unproven",
            )
        snap = await checker.snapshot(conn, ref)
        contained = None
        if snap.pr_state is PrState.MERGED and snap.head_sha and snap.merge_sha:
            contained = await checker.head_in_merge(
                conn, ref, snap.head_sha, snap.merge_sha
            )
    return Publication(ref, snap, contained)


def _verify_resolution(
    task_id: str,
    body: CheckpointAttestation,
    publication: Publication | None,
    previous_detail: str | None,
    owner_node_id: str | None,
) -> Publication:
    """Every refusal of a resolution, in order. The forge snapshot is Argus's own read
    of the task's PR; the node record is the byte-level evidence of the node that holds
    the checkpoint. Neither the reason nor a flag is evidence, and a caller's commit is
    accepted only when it equals the merge commit the forge reported. The record is
    bound to facts Argus holds: the saved reference, the node its owner reported, and
    the forge's own proof that the PR head is contained in the merge commit."""
    record = body.resolution
    if (
        body.resolved_checkpoint is None
        or body.published_sha is None
        or record is None
        or body.resolution_digest is None
    ):
        raise ConflictError(
            "a resolution needs the checkpoint reference, the published commit and"
            " the node's resolution record with its digest",
            code="resolution_incomplete",
        )
    if previous_detail != body.resolved_checkpoint:
        raise ConflictError(
            f"task {task_id} saved a different checkpoint",
            code="checkpoint_ref_mismatch",
        )
    if (
        f"checkpoint:{record.checkpoint_id}:{record.manifest_sha256}"
        != body.resolved_checkpoint
        or record.published_sha != body.published_sha
        or record.task_id != task_id
    ):
        raise ConflictError(
            "the resolution record is for another checkpoint, commit or task",
            code="resolution_record_mismatch",
        )
    if owner_node_id is None or record.node_id != owner_node_id:
        raise ConflictError(
            "the resolution record names a node other than the one the checkpoint's"
            " owner reported",
            code="checkpoint_node_mismatch",
        )
    if record.digest() != body.resolution_digest:
        raise ConflictError(
            "the resolution digest does not match the record",
            code="resolution_digest_mismatch",
        )
    if publication is None:
        raise ConflictError(
            "no forge observation of the task's pull request",
            code="publication_unproven",
        )
    snap = publication.snap
    if snap.pr_state is not PrState.MERGED or not (snap.merged_at and snap.merge_sha):
        raise ConflictError(
            f"the forge does not report {publication.ref.url} as merged",
            code="publication_unproven",
        )
    from argus_api.tasks import delivery

    repo = delivery.canonical_identity(record.repository_url)
    if repo != (publication.ref.host, publication.ref.owner, publication.ref.repo):
        raise ConflictError(
            "the resolution record is for another repository",
            code="resolution_record_mismatch",
        )
    if snap.merge_sha != body.published_sha:
        raise ConflictError(
            f"published_sha is not the merge commit the forge reported ({snap.merge_sha})",
            code="publication_mismatch",
        )
    if not snap.head_sha:
        raise ConflictError(
            "the forge did not report the pull request's head commit",
            code="head_not_recorded",
        )
    if publication.head_in_merge is not True:
        raise ConflictError(
            "the forge did not confirm that the pull request's head commit is contained"
            f" in {snap.merge_sha}",
            code="head_not_in_publication",
        )
    return publication


async def attest_nothing_to_save(
    tx: Tx,
    task_id: str,
    attempt: int,
    body: CheckpointAttestation,
    actor: str,
    publication: Publication | None = None,
) -> CheckpointAttestationResult:
    """Admin recovery for one ended attempt whose checkpoint step was never reported.
    Refuses open claims, live owners, and attempts with a recorded checkpoint state, except
    that a `failed` one is replaced when `override_failed` is set; never writes `tasks` and records actor and reason in the audit event log."""
    async with tx.conn.execute(
        "SELECT id, state FROM tasks WHERE id = ?", (task_id,)
    ) as cur:
        task_row = await cur.fetchone()
    if task_row is None:
        raise NotFoundError(f"task not found: {task_id}")
    if body.owner_agent_id is not None:
        query = (
            "SELECT t.*, a.state AS owner_state,"
            " a.last_heartbeat_at AS owner_last_heartbeat_at,"
            " a.runtime AS owner_runtime"
            " FROM task_attempts t LEFT JOIN agents a ON a.id = t.agent_id"
            " WHERE t.task_id = ? AND t.attempt = ? AND t.agent_id = ?"
            " ORDER BY t.id DESC LIMIT 1"
        )
        params: tuple[object, ...] = (task_id, attempt, body.owner_agent_id)
    else:
        query = (
            "SELECT t.*, a.state AS owner_state,"
            " a.last_heartbeat_at AS owner_last_heartbeat_at,"
            " a.runtime AS owner_runtime"
            " FROM task_attempts t LEFT JOIN agents a ON a.id = t.agent_id"
            " WHERE t.task_id = ? AND t.attempt = ?"
            " ORDER BY t.id DESC LIMIT 1"
        )
        params = (task_id, attempt)
    async with tx.conn.execute(query, params) as cur:
        row = await cur.fetchone()
    if row is None:
        raise NotFoundError(f"task {task_id} has no attempt {attempt}")
    async with tx.conn.execute(
        "SELECT max(id) FROM task_attempts WHERE task_id = ?", (task_id,)
    ) as cur:
        newest_row = await cur.fetchone()
    newest_id = newest_row[0] if newest_row is not None else None
    is_open = (
        row["claim_ended_at"] is None
        and task_row["state"] == "claimed"
        and row["id"] == newest_id
    )
    if is_open:
        raise ConflictError(
            f"attempt {attempt} of task {task_id} is still running", code="claim_open"
        )
    owner_status = _owner_status(
        row["owner_state"], row["owner_last_heartbeat_at"], tx.now
    )
    if owner_status == "live":
        raise ConflictError(
            f"owner agent {row['agent_id']} is still live", code="owner_live"
        )
    previous_state = row["checkpoint_state"]
    previous_detail = row["checkpoint_detail"]
    resolving = is_resolution(body)
    evidence: dict[str, object] = {}
    if resolving:
        # A recorded `saved` state is replaced only on positive published evidence:
        # the forge's merge commit equals the published commit and the node's record
        # names exactly the saved checkpoint. A reason or flag alone never gets here.
        if previous_state != "saved":
            raise ConflictError(
                f"attempt {attempt} of task {task_id} has no saved checkpoint to resolve",
                code="checkpoint_not_saved",
            )
        from argus_api.tasks import delivery

        task = await get_task(tx.conn, task_id)
        seen = await delivery.reference(tx.conn, task)
        if publication is not None and seen != publication.ref:
            raise ConflictError(
                f"the pull request of task {task_id} changed during the read",
                code="publication_unproven",
            )
        proven = _verify_resolution(
            task_id,
            body,
            publication,
            previous_detail,
            _owner_node_id(row["owner_runtime"]),
        )
        evidence = {
            "resolved_checkpoint": body.resolved_checkpoint,
            "published_sha": body.published_sha,
            "resolution_digest": body.resolution_digest,
            "evidence_source": "forge_snapshot",
            "pr_url": proven.ref.url,
            "forge_head_sha": proven.snap.head_sha,
            "forge_merge_sha": proven.snap.merge_sha,
            "owner_node_id": _owner_node_id(row["owner_runtime"]),
            "forge_merged_at": proven.snap.merged_at.isoformat()
            if proven.snap.merged_at
            else None,
            "forge_checked_at": proven.snap.checked_at.isoformat(),
        }
    elif previous_state is not None and not (
        previous_state == "failed" and body.override_failed
    ):
        raise ConflictError(
            f"attempt {attempt} of task {task_id} already has checkpoint state"
            f" {row['checkpoint_state']}",
            code="checkpoint_already_recorded",
        )
    now_iso = ts(tx.now)
    verb = "resolved" if resolving else "attested"
    detail = f"{verb} by {actor}: {body.reason}"[:200]
    await tx.conn.execute(
        "UPDATE task_attempts SET checkpoint_state = 'nothing_to_save',"
        " checkpoint_started_at = ?, checkpoint_ended_at = ?,"
        " checkpoint_detail = ? WHERE id = ?",
        (now_iso, now_iso, detail, row["id"]),
    )
    await events.record(
        tx,
        actor,
        "task",
        task_id,
        "task.checkpoint_resolved" if resolving else "task.checkpoint_attested",
        {
            "attempt": attempt,
            "attempt_id": row["id"],
            "owner_agent_id": row["agent_id"],
            "owner_status": owner_status,
            "checkpoint_state": "nothing_to_save",
            "reason": body.reason,
            "previous_state": previous_state,
            "previous_detail": previous_detail,
            **evidence,
        },
    )
    return CheckpointAttestationResult(
        task_id=task_id,
        attempt=attempt,
        attempt_id=row["id"],
        owner_agent_id=row["agent_id"],
        owner_status=owner_status,
        checkpoint_state="nothing_to_save",
        previous_state=previous_state,
        attested_at=tx.now,
        actor=actor,
        reason=body.reason,
        resolved_checkpoint=body.resolved_checkpoint,
        published_sha=body.published_sha,
    )


def _seconds(start: str | None, end: str | None) -> int | None:
    if start is None or end is None:
        return None
    return max(
        0,
        int(
            (
                datetime.fromisoformat(end) - datetime.fromisoformat(start)
            ).total_seconds()
        ),
    )


def derive(
    row: aiosqlite.Row | None, task_state: str, now: datetime
) -> Finalization | None:
    """The step of the task's newest attempt (`row`), or None when nothing is known."""
    if row is None:
        return None
    ended = row["claim_ended_at"]
    if ended is None:
        if task_state != "claimed":
            return None  # an attempt from before the migration
        return Finalization(
            attempt=row["attempt"],
            step="executing",
            claim_ended_at=None,
            claim_end_action=None,
            execution_s=None,
            checkpoint=None,
        )
    action = row["claim_end_action"]
    cp_state = row["checkpoint_state"]
    checkpoint: CheckpointFacts | None = None
    step: Literal["executing", "finalizing_checkpoint", "finished", "unknown"]
    step = "finished"
    if cp_state is not None:
        shown = cp_state
        if cp_state == "running":
            silent = (
                now - datetime.fromisoformat(row["checkpoint_started_at"])
            ).total_seconds()
            step = "unknown" if silent > CHECKPOINT_STALE_S else "finalizing_checkpoint"
            shown = "unknown" if step == "unknown" else "running"
        checkpoint = CheckpointFacts(
            state=shown,  # type: ignore[arg-type]
            started_at=row["checkpoint_started_at"],
            ended_at=row["checkpoint_ended_at"],
            duration_s=_seconds(
                row["checkpoint_started_at"], row["checkpoint_ended_at"]
            ),
            detail=row["checkpoint_detail"],
        )
    return Finalization(
        attempt=row["attempt"],
        step=step,
        claim_ended_at=ended,
        claim_end_action=action,
        execution_s=_seconds(row["claimed_at"], ended)
        if action in WORKER_ENDS
        else None,
        checkpoint=checkpoint,
    )


async def newest(
    conn: aiosqlite.Connection, task_id: str, task_state: str, now: datetime
) -> tuple[Finalization | None, WorkspaceFacts | None]:
    async with conn.execute(
        "SELECT t.*, a.state AS owner_state,"
        " a.last_heartbeat_at AS owner_last_heartbeat_at, a.runtime AS owner_runtime"
        " FROM task_attempts t LEFT JOIN agents a ON a.id = t.agent_id"
        " WHERE t.task_id = ? ORDER BY t.id DESC LIMIT 1",
        (task_id,),
    ) as cur:
        row = await cur.fetchone()
    return derive(row, task_state, now), workspace_facts(row, now)
