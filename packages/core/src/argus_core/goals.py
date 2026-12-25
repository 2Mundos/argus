"""Goals: persistent, bounded multi-task objectives (docs/specs/goals.spec.md)."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from argus_core.conversations import TurnUsage

GOAL_CYCLE_HEADER = "X-Argus-Goal-Cycle"

DEFAULT_CYCLE_BUDGET = 6
MIN_CYCLE_BUDGET = 1
MAX_CYCLE_BUDGET = 50
MAX_DISPATCHES_PER_CYCLE = 5
SPEC_MAX_BYTES = 256 * 1024  # bounded forge file reader cap (256 KiB)
SPEC_LIST_MAX_ITEMS = 2000  # bounded Markdown listing cap (project-specs spec 3.1)
SPEC_LIST_MAX_TREE_SCAN = 100_000  # CPU guard while scanning forge tree blobs
SPEC_STATUS_CONCURRENCY = 8  # parallel forge blob reads for spec status
SPEC_STATUS_MAX_TOTAL_BYTES = 16 * 1024 * 1024  # aggregate decoded status-read budget
SPEC_INDEX_CACHE_MAX_ROWS = 200  # oldest exact-commit spec indexes pruned after insert


class GoalState(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class GoalMode(StrEnum):
    TRACK_ONLY = "track_only"
    AUTOMATIC = "automatic"


class GoalSourceKind(StrEnum):
    SPEC = "spec"
    TEXT = "text"


class CriterionStatus(StrEnum):
    OPEN = "open"
    NEEDS_REVIEW = "needs_review"
    VERIFIED = "verified"


class GoalLinkProvenance(StrEnum):
    LAUNCHED_BY_GOAL = "launched_by_goal"
    LINKED_EXISTING = "linked_existing"


class EvidenceKind(StrEnum):
    TASK_ARTIFACT = "task_artifact"
    TASK_DELIVERY = "task_delivery"
    INDEPENDENT_REVIEW = "independent_review"
    HUMAN_OBSERVATION = "human_observation"
    EXTERNAL_CHECK = "external_check"


class VerdictKind(StrEnum):
    VERIFY = "verify"
    REJECT = "reject"
    REVOKE = "revoke"


class IdleReason(StrEnum):
    WAITING = "waiting"
    BLOCKED = "blocked"


class GoalCycleState(StrEnum):
    RESERVED = "reserved"
    RUNNING = "running"
    COMPLETED = "completed"
    RELEASED = "released"
    ABORTED = "aborted"


class CriterionInput(BaseModel):
    """One proposed or authored acceptance criterion."""

    id: str | None = Field(default=None, min_length=1, max_length=64)
    outcome: str = Field(min_length=1, max_length=500)
    evidence_requirement: str = Field(min_length=1, max_length=1000)
    source_ref: str | None = Field(default=None, max_length=200)
    human_only: bool = False

    @field_validator("outcome", "evidence_requirement")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("must not be blank")
        return s

    @field_validator("id", "source_ref")
    @classmethod
    def _strip_optional(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        return s or None


class GoalSource(BaseModel):
    """Pinned source of truth for a goal: either a repository Markdown spec or text."""

    kind: GoalSourceKind
    path: str | None = Field(default=None, max_length=500)
    ref: str | None = Field(default=None, max_length=200)
    commit_sha: str | None = Field(default=None, max_length=64)
    section: str | None = Field(default=None, max_length=200)
    excerpt: str | None = Field(default=None, max_length=262_144)
    excluded_sections: list[str] = Field(default_factory=list, max_length=200)
    objective: str | None = Field(default=None, max_length=20_000)


class GoalCriterion(BaseModel):
    id: str
    goal_id: str
    revision: int
    position: int
    outcome: str
    evidence_requirement: str
    source_ref: str | None = None
    human_only: bool = False
    status: CriterionStatus
    verified_revision: int | None = None
    verified_evidence_id: str | None = None
    tested_revision: str | None = None
    verified_by: str | None = None
    verified_at: datetime | None = None
    verdict_rationale: str | None = None
    linked_task_ids: list[str] = Field(default_factory=list)


class GoalTaskLink(BaseModel):
    task_id: str
    task_title: str | None = None
    task_state: str | None = None
    provenance: GoalLinkProvenance
    criterion_ids: list[str] = Field(default_factory=list)
    linked_by: str
    created_at: datetime


class GoalEvidence(BaseModel):
    id: str
    goal_id: str
    revision: int
    kind: EvidenceKind
    criterion_ids: list[str]
    task_id: str | None = None
    artifact_id: str | None = None
    reference: str | None = None
    tested_revision: str | None = None
    summary: str
    submitted_by: str
    created_at: datetime


class GoalVerdict(BaseModel):
    id: str
    goal_id: str
    criterion_id: str
    revision: int
    verdict: VerdictKind
    evidence_id: str | None = None
    tested_revision: str | None = None
    reviewer: str
    rationale: str
    created_at: datetime


class GoalRevision(BaseModel):
    revision: int
    source: GoalSource
    criteria_count: int
    criteria_confirmed: bool
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    note: str | None = None
    created_by: str
    created_at: datetime


class GoalDecisionRef(BaseModel):
    id: str
    question: str
    state: str
    created_at: datetime


class GoalAnsweredDecisionRef(BaseModel):
    id: str
    question: str
    choice: str | None = None
    text: str = ""
    answered_by: str | None = None
    answered_at: datetime | None = None


class GoalBlockingInfo(BaseModel):
    reason: str
    decision_ids: list[str] = Field(default_factory=list)
    blocking_task_ids: list[str] = Field(default_factory=list)


class GoalFinalReport(BaseModel):
    spec_update_task_id: str | None = None
    completed_at: datetime
    completed_by: str
    revision: int
    source: GoalSource
    criteria: list[GoalCriterion]
    verdicts: list[GoalVerdict]
    evidence: list[GoalEvidence]


class GoalSummary(BaseModel):
    id: str
    project: str
    title: str
    state: GoalState
    mode: GoalMode
    idle_reason: IdleReason | None = None
    version: int
    revision: int
    criteria_confirmed: bool
    verified_count: int
    needs_review_count: int
    open_count: int
    total_criteria: int
    cycles_used: int
    cycle_budget: int
    pending_assessment: bool = False
    pending_retry_at: datetime | None = None
    last_cycle_outcome: str | None = None
    pause_reason: str | None = None
    next_action: str | None = None
    latest_change: str | None = None
    origin_conversation_id: str | None = None
    source_kind: GoalSourceKind | None = None
    source_path: str | None = None
    spec_update_task_id: str | None = None
    spec_update_status: Literal["required", "pending", "failed", "merged"] | None = None
    created_at: datetime
    updated_at: datetime


class GoalDetail(GoalSummary):
    source: GoalSource
    criteria_confirmed_by: str | None = None
    criteria_confirmed_at: datetime | None = None
    criteria: list[GoalCriterion] = Field(default_factory=list)
    tasks: list[GoalTaskLink] = Field(default_factory=list)
    evidence: list[GoalEvidence] = Field(default_factory=list)
    verdicts: list[GoalVerdict] = Field(default_factory=list)
    revisions: list[GoalRevision] = Field(default_factory=list)
    open_decisions: list[GoalDecisionRef] = Field(default_factory=list)
    blocking: GoalBlockingInfo | None = None
    final_report: GoalFinalReport | None = None
    created_by: str
    activated_at: datetime | None = None
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None


class GoalList(BaseModel):
    items: list[GoalSummary]


class GoalHistoryEntry(BaseModel):
    id: int
    at: datetime
    actor: str
    kind: str
    revision: int | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class GoalHistoryPage(BaseModel):
    items: list[GoalHistoryEntry]


class TaskGoalCriterionRef(BaseModel):
    id: str
    outcome: str
    status: CriterionStatus


class TaskGoalLink(BaseModel):
    goal_id: str
    goal_title: str
    goal_project: str
    goal_state: GoalState
    provenance: GoalLinkProvenance
    criteria: list[TaskGoalCriterionRef] = Field(default_factory=list)


# -- Request and preview models ---------------------------------------------------


class GoalSpecPreviewRequest(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    ref: str | None = Field(default=None, max_length=200)
    section: str | None = Field(default=None, max_length=200)


class ProjectSpecStatus(StrEnum):
    """Canonical spec/draft frontmatter status, plus `unknown` when it cannot be read."""

    IMPLEMENTED = "implemented"
    PARTIAL = "partial"
    DRAFT = "draft"
    DEFERRED = "deferred"
    SUPERSEDED = "superseded"
    UNKNOWN = "unknown"


class GoalSpecPreviewResponse(BaseModel):
    ok: bool
    path: str
    ref: str | None = None
    commit_sha: str | None = None
    section: str | None = None
    excerpt: str | None = None
    excluded_sections: list[str] = Field(default_factory=list)
    proposed_criteria: list[CriterionInput] = Field(default_factory=list)
    error: str | None = None
    can_request_inspection_task: bool = False
    status: ProjectSpecStatus | None = None
    status_created: str | None = None
    status_updated: str | None = None


class ProjectSpecGoalRef(BaseModel):
    """An open or draft goal already started from one spec path."""

    id: str
    title: str
    state: GoalState


class ProjectSpecItem(BaseModel):
    """One Markdown file in a project's repository at the listed commit."""

    path: str
    size: int | None = None
    goals: list[ProjectSpecGoalRef] = Field(default_factory=list)
    status: ProjectSpecStatus | None = None
    status_created: str | None = None
    status_updated: str | None = None


class ProjectSpecsResponse(BaseModel):
    """Markdown files listed at one resolved commit (project-specs spec 3.1)."""

    ok: bool
    project: str
    ref: str | None = None
    commit_sha: str | None = None
    items: list[ProjectSpecItem] = Field(default_factory=list)
    truncated: bool = False
    error: str | None = None
    indexed_at: datetime | None = None
    cache_hit: bool = False
    statuses_complete: bool = True


class GoalSpecCompareResponse(BaseModel):
    pinned_commit: str | None = None
    latest_commit: str | None = None
    latest_ref: str | None = None
    changed: bool = False
    diff: str = ""
    latest_excerpt: str | None = None
    latest_excluded_sections: list[str] = Field(default_factory=list)
    proposed_criteria: list[CriterionInput] = Field(default_factory=list)
    error: str | None = None


class GoalInspectionTaskRequest(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    ref: str | None = Field(default=None, max_length=200)
    section: str | None = Field(default=None, max_length=200)


class GoalCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    source: GoalSource
    criteria: list[CriterionInput] = Field(min_length=1, max_length=100)
    mode: GoalMode = GoalMode.TRACK_ONLY
    cycle_budget: int = Field(
        default=DEFAULT_CYCLE_BUDGET, ge=MIN_CYCLE_BUDGET, le=MAX_CYCLE_BUDGET
    )
    confirm_criteria: bool = False
    origin_conversation_id: str | None = None
    origin_message_id: str | None = None

    @field_validator("title")
    @classmethod
    def _strip_title(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("title must not be blank")
        return s


class GoalDraftEdit(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    source: GoalSource | None = None
    criteria: list[CriterionInput] | None = Field(
        default=None, min_length=1, max_length=100
    )
    mode: GoalMode | None = None
    cycle_budget: int | None = Field(
        default=None, ge=MIN_CYCLE_BUDGET, le=MAX_CYCLE_BUDGET
    )
    expected_version: int = Field(ge=1)


class GoalRevisionCreate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    source: GoalSource | None = None
    criteria: list[CriterionInput] = Field(min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=1000)
    confirm_criteria: bool | None = None
    expected_version: int = Field(ge=1)


class GoalConfirmCriteria(BaseModel):
    confirmed: bool
    expected_version: int = Field(ge=1)


class GoalActivate(BaseModel):
    mode: GoalMode | None = None
    cycle_budget: int | None = Field(
        default=None, ge=MIN_CYCLE_BUDGET, le=MAX_CYCLE_BUDGET
    )
    expected_version: int = Field(ge=1)


class GoalPause(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    expected_version: int = Field(ge=1)


class GoalResume(BaseModel):
    cycle_budget: int | None = Field(
        default=None, ge=MIN_CYCLE_BUDGET, le=MAX_CYCLE_BUDGET
    )
    expected_version: int = Field(ge=1)


class GoalCancel(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    expected_version: int = Field(ge=1)


class GoalReopen(BaseModel):
    criterion_ids: list[str] = Field(default_factory=list, max_length=100)
    reason: str | None = Field(default=None, max_length=500)
    expected_version: int = Field(ge=1)


class GoalComplete(BaseModel):
    expected_version: int = Field(ge=1)


class GoalModeUpdate(BaseModel):
    mode: GoalMode | None = None
    cycle_budget: int | None = Field(
        default=None, ge=MIN_CYCLE_BUDGET, le=MAX_CYCLE_BUDGET
    )
    expected_version: int = Field(ge=1)


class GoalTaskLinkCreate(BaseModel):
    task_id: str = Field(min_length=1, max_length=100)
    criterion_ids: list[str] = Field(default_factory=list, max_length=100)
    provenance: GoalLinkProvenance = GoalLinkProvenance.LINKED_EXISTING


class GoalEvidenceCreate(BaseModel):
    kind: EvidenceKind
    criterion_ids: list[str] = Field(min_length=1, max_length=100)
    task_id: str | None = Field(default=None, max_length=100)
    artifact_id: str | None = Field(default=None, max_length=100)
    reference: str | None = Field(default=None, max_length=500)
    tested_revision: str | None = Field(default=None, max_length=100)
    summary: str = Field(min_length=1, max_length=4000)

    @field_validator("summary")
    @classmethod
    def _strip_summary(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("summary must not be blank")
        return s


class GoalCriterionVerdictCreate(BaseModel):
    verdict: VerdictKind
    evidence_id: str | None = Field(default=None, max_length=100)
    tested_revision: str | None = Field(default=None, max_length=100)
    rationale: str = Field(min_length=1, max_length=2000)

    @field_validator("rationale")
    @classmethod
    def _strip_rationale(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("rationale must not be blank")
        return s


class GoalEscalateCreate(BaseModel):
    question: str = Field(min_length=1, max_length=10_000)
    options: list[str] | None = Field(default=None, min_length=2, max_length=10)
    criterion_ids: list[str] = Field(default_factory=list, max_length=100)


# -- Built-in orchestrator goal turn channel models -------------------------------


class AgentGoalClaim(BaseModel):
    cycle_id: str
    goal: GoalDetail
    goal_version: int
    pending_reasons: list[str] = Field(default_factory=list)
    answered_decisions: list[GoalAnsweredDecisionRef] = Field(default_factory=list)
    cycle_number: int
    cycle_budget: int


class AgentGoalUsageReport(BaseModel):
    cycle_id: str
    usage: TurnUsage


class AgentGoalCycleFinish(BaseModel):
    outcome: Literal[
        "completed", "waiting", "blocked", "dispatched", "paused", "aborted"
    ]
    summary: str = Field(default="", max_length=4000)
    pause_reason: str | None = Field(default=None, max_length=500)
    no_progress: bool = False
    had_model_spend: bool = False
    failure_criterion_id: str | None = Field(default=None, max_length=64)
    failure_class: str | None = Field(default=None, max_length=100)
