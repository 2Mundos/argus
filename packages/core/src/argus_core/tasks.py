"""Task states, the transition function, and task models.

See docs/specs/worker-lifecycle.spec.md 3.2.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    field_validator,
    model_validator,
)

from argus_core.accounts import ENGINE_PROVIDERS, AccountLease, NativeSessionReport
from argus_core.continuation import ChecklistReport, EffectiveContinuation
from argus_core.difficulty import Difficulty, DifficultySource
from argus_core.execution_chains import ExecutionSelection
from argus_core.knowledge import KnowledgeRef
from argus_core.model_trace import Evidence, ModelsSummary
from argus_core.quota import FailureClass

if TYPE_CHECKING:  # a cycle: delivery_process reads this module's enums
    from argus_core.delivery_process import DeliveryProcess


def validate_account_providers(value: list[str] | None) -> list[str] | None:
    """A task's provider restriction: None, or a non-empty list of engine-capable
    providers (never `gitea`, never an unknown one), de-duplicated and sorted."""
    if value is None:
        return None
    if not value:
        raise ValueError("must be non-empty; use null for no restriction")
    if bad := sorted(set(value) - ENGINE_PROVIDERS):
        raise ValueError(
            f"not engine providers: {', '.join(bad)}"
            f" (known: {', '.join(sorted(ENGINE_PROVIDERS))})"
        )
    return sorted(set(value))


# The account provider a pinned engine or executor needs (task models spec 3.1).
HARNESS_PROVIDERS: dict[str, str] = {
    "claude": "anthropic",
    "codex": "openai",
    "muse": "muse",
    "agy": "google",
}
EXECUTOR_PROVIDERS: dict[str, str] = {
    "claude": "anthropic",
    "codex": "openai",
    "agent": "cursor",
    "opencode": "local",
    "copilot": "copilot",
    "agy": "google",
    "muse": "muse",
}
# An account id or name: what a harness account pin names (task models spec 3.4).
AccountRef = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]
ModelId = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
]


class HarnessModel(BaseModel):
    """A task's pinned harness engine and model (task models spec)."""

    model_config = ConfigDict(extra="forbid")

    engine: Literal["claude", "codex", "muse", "agy"]
    model: ModelId

    @property
    def provider(self) -> str:
        return HARNESS_PROVIDERS[self.engine]


class ExecutorModel(BaseModel):
    """A task's pinned delegated executor and model (task models spec)."""

    model_config = ConfigDict(extra="forbid")

    executor: Literal[
        "claude", "codex", "agent", "opencode", "copilot", "agy", "dsh", "muse"
    ]
    model: ModelId
    account_provider: Literal["local", "custom"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def check_account_provider(self) -> "ExecutorModel":
        if self.executor == "dsh" and self.account_provider is None:
            raise ValueError("dsh requires account_provider (local or custom)")
        if self.account_provider is not None and self.executor not in (
            "opencode",
            "dsh",
        ):
            raise ValueError("account_provider is supported only for opencode and dsh")
        return self

    @property
    def provider(self) -> str:
        return self.account_provider or EXECUTOR_PROVIDERS[self.executor]


def check_harness_providers(
    harness: HarnessModel | None, account_providers: list[str] | None
) -> str | None:
    """Why a harness pin cannot run under the task's provider restriction, or None."""
    if harness is None or account_providers is None:
        return None
    if harness.provider in account_providers:
        return None
    return (
        f"engine {harness.engine} needs provider {harness.provider},"
        " excluded by account_providers"
    )


class TaskState(StrEnum):
    AWAITING_APPROVAL = "awaiting_approval"
    PENDING = "pending"
    READY = "ready"
    CLAIMED = "claimed"
    BLOCKED = "blocked"
    IN_REVIEW = "in_review"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ProgressKind(StrEnum):
    """The closed set of structured progress milestones (progress-milestones spec 3.1)."""

    COMMIT_CREATED = "commit_created"
    PR_OPENED = "pr_opened"
    CI_RUNNING = "ci_running"
    CI_PASSED = "ci_passed"
    CI_FAILED = "ci_failed"
    GATE_FAILED = "gate_failed"
    WAITING_INPUT = "waiting_input"
    LOOPING = "looping"  # repeat guard, advisory only (repeat-call reminder draft)
    WAITING = "waiting"  # inside an argus-task wait (task-helpers spec 3.7)


_SHA = re.compile(r"[0-9a-f]{7,40}")
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,100}")
_MILESTONE_KEYS: dict[ProgressKind, frozenset[str]] = {
    ProgressKind.COMMIT_CREATED: frozenset({"branch", "sha"}),
    ProgressKind.PR_OPENED: frozenset({"number", "url"}),
    ProgressKind.CI_RUNNING: frozenset({"sha"}),
    ProgressKind.CI_PASSED: frozenset({"sha"}),
    ProgressKind.CI_FAILED: frozenset({"sha"}),
    ProgressKind.GATE_FAILED: frozenset({"gate"}),
    ProgressKind.WAITING_INPUT: frozenset(),
    ProgressKind.LOOPING: frozenset({"tool", "count"}),
    ProgressKind.WAITING: frozenset({"on", "ref", "since"}),
}


def _text(data: dict[str, Any], key: str, limit: int) -> str:
    value = data[key]
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        raise ValueError(f"data.{key} must be a string of 1-{limit} characters")
    return value


def validate_milestone(kind: str | None, data: dict[str, Any] | None) -> None:
    """Raise `ValueError` unless `kind` is a known milestone and `data` has exactly its shape."""
    if kind is None:
        if data:
            raise ValueError("data requires kind")
        return
    try:
        k = ProgressKind(kind)
    except ValueError:
        allowed = ", ".join(m.value for m in ProgressKind)
        raise ValueError(f"unknown kind {kind!r}; one of {allowed}") from None
    data = data or {}
    keys = _MILESTONE_KEYS[k]
    if set(data) != keys:
        raise ValueError(
            f"{k.value} data must have exactly: {sorted(keys) or 'no keys'}"
        )
    if "sha" in keys and not (
        isinstance(data["sha"], str) and _SHA.fullmatch(data["sha"])
    ):
        raise ValueError("data.sha must be 7-40 lowercase hex characters")
    if k is ProgressKind.COMMIT_CREATED:
        _text(data, "branch", 250)
    if k is ProgressKind.GATE_FAILED:
        _text(data, "gate", 200)
    if k is ProgressKind.LOOPING:
        if not _TOOL_NAME.fullmatch(str(data["tool"])):
            raise ValueError("data.tool must be a tool name of 1-100 safe characters")
        count = data["count"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("data.count must be a positive integer")
    if k is ProgressKind.WAITING:
        if data["on"] not in ("ci", "review"):
            raise ValueError("data.on must be ci or review")
        _text(data, "ref", 200)
        try:
            datetime.fromisoformat(_text(data, "since", 40))
        except ValueError:
            raise ValueError("data.since must be an ISO 8601 time") from None
    if k is ProgressKind.PR_OPENED:
        n = data["number"]
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError("data.number must be a positive integer")
        url = _text(data, "url", 500)
        parts = urlsplit(url)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "data.url must be an http(s) URL without userinfo, query or fragment"
            )


TERMINAL = frozenset({TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED})


class Action(StrEnum):
    APPROVE = "approve"
    DEPS_SATISFIED = "deps_satisfied"
    DEPS_ADDED = "deps_added"  # an unfinished dependency was added to a ready task
    CLAIM = "claim"
    COMPLETE = "complete"
    # The server handed a run that ended without COMPLETE to review (delivery 3.8).
    HANDOFF = "handoff"
    FAIL = "fail"
    EXPIRE = "expire"
    BLOCK = "block"
    REQUEUE = "requeue"  # a provider quota ended the attempt: ready again, no failure
    RELEASE = "release"  # an operator took the claim back: ready again, no failure
    UNBLOCK = "unblock"
    ACCEPT = "accept"
    REJECT = "reject"
    CANCEL = "cancel"
    FORCE_ACCEPT = "force_accept"  # the owner closes a non-terminal task as succeeded


class Review(StrEnum):
    NONE = "none"
    HUMAN = "human"
    ORCHESTRATOR = "orchestrator"


class ReviewDisposition(BaseModel):
    """How a task reached `succeeded` (task deliverable spec 3.10). `unmet` names the
    acceptance items that were not `done`; they stay `verification_missing`."""

    outcome: Literal[
        "accepted", "accepted_with_deviation", "not_reviewed", "force_accepted"
    ]
    # Why: the deviation and who authorized it, or why no review ran.
    reason: str | None = None
    unmet: list[str] = []
    decided_by: str
    decided_at: datetime
    attempt: int


class Deliverable(StrEnum):
    """What a task must leave behind to count as done (task deliverable spec 3.1).

    `branch` < `pr_open` < `pr_green` < `pr_merged` is a ladder; the others stand alone.
    """

    RESPONSE = "response"
    KNOWLEDGE = "knowledge"
    ARTIFACT = "artifact"
    SUBTASKS = "subtasks"
    BRANCH = "branch"
    PR_OPEN = "pr_open"
    PR_GREEN = "pr_green"
    PR_MERGED = "pr_merged"


# Deliverables that live in the project's repository: they need `repository:write`
# and a repository the project proves.
CODE_DELIVERABLES = frozenset(
    {
        Deliverable.BRANCH,
        Deliverable.PR_OPEN,
        Deliverable.PR_GREEN,
        Deliverable.PR_MERGED,
    }
)
# Deliverables whose evidence changes after the worker is done: closing the task
# reads the forge.
FORGE_DELIVERABLES = frozenset({Deliverable.PR_GREEN, Deliverable.PR_MERGED})


class PromptTrust(StrEnum):
    """Immutable origin of task content for prompt isolation.

    Orchestrator/admin-created tasks are `orchestrator`. Worker-created subtasks
    are always `worker` and never elevate, even under an orchestrator parent.
    Spec/acceptance/knowledge remain untrusted DATA in the worker prompt either way.
    """

    ORCHESTRATOR = "orchestrator"
    WORKER = "worker"


@dataclass(frozen=True)
class TransitionContext:
    """Task facts some transitions depend on."""

    failures: int = 0  # failures so far, before this action
    max_attempts: int = 3
    review: Review = Review.NONE
    deps_done: bool = True


class RetryClass(StrEnum):
    """What kind of failure ended an attempt; it picks the retry (failure classes 3.2)."""

    ADMISSION = "admission"
    ENVIRONMENT = "environment"
    TRANSIENT = "transient"
    SESSION = "session"
    TASK = "task"


# Block reasons a worker may send: the environment, not the task, is broken
# (failure classes 3.3, 3.4).
ENV_BLOCK_REASONS = frozenset(
    {
        "env_repository_unconfigured",
        "env_repository_unavailable",
        "env_repository_unreachable",
        "env_workspace_unconfigured",
        "env_workspace_permission",
        "env_workspace_invalid",
        "env_workspace_remote_mismatch",
        "env_checkpoint_unavailable",
        "env_checkpoint_invalid",
        "env_checkpoint_conflict",
        "env_checkpoint_busy",
        "env_checkpoint_limit",
        "env_workspace_branch_mismatch",
        "env_workspace_unpreserved_commits",
        "env_workspace_limit",
        "env_workspace_prior_unverified",
        "env_workspace_prior_unavailable",
        "env_executor_auth",
        "env_workspace_missing",
        "env_input_unavailable",
        "env_input_invalid",
        "env_input_limit",
        "env_integration_unavailable",
        "env_integration_unsupported",
        "env_integration_invalid",
        "env_integration_gateway_intercepts",
        "env_integration_route_unavailable",
        "env_guard_missing",
        "worker_env",
    }
)

# The other block reason a worker may send: nobody answered its question in time, so it
# gives the paused claim back (worker questions 3.6). Stored as `waiting for decision <id>`.
ANSWER_PENDING = "answer_pending"

# Argus's own block for a pool's consecutive OOM-killed sessions (failure classes
# 3.2.1); never one a worker may send, so it is not in ENV_BLOCK_REASONS.
ENV_OOM = "env_oom"

# Argus's own block for a provider that refused the credential (401/403,
# `token_expired`, `credential_rejected`, `auth_rejected`, not logged in) before the
# work could start (failure classes 3.2); not one a worker may send.
ENV_PROVIDER_AUTH = "env_provider_auth"

# The one map from a failure reason to its class; a reason not listed is `task`.
FAILURE_CLASS: dict[str, RetryClass] = {
    "quota": RetryClass.ADMISSION,
    "account_unavailable": RetryClass.ADMISSION,
    **dict.fromkeys(ENV_BLOCK_REASONS, RetryClass.ENVIRONMENT),
    ENV_OOM: RetryClass.ENVIRONMENT,
    ENV_PROVIDER_AUTH: RetryClass.ENVIRONMENT,
    # The disk guard stopped the session that wrote most (operations.spec.md 3.5).
    "env_disk_full": RetryClass.ENVIRONMENT,
    # The old runtime did not stop, or the image cannot run the route: a retry would
    # meet the same runtime (account-selection.spec.md 3.6).
    "runtime_switch_failed": RetryClass.ENVIRONMENT,
    "provider_failure": RetryClass.TRANSIENT,
    "channel_error": RetryClass.TRANSIENT,
    "execution_lease_missing": RetryClass.TRANSIENT,
    "session_lost": RetryClass.SESSION,
    "stalled": RetryClass.SESSION,
    "timeout": RetryClass.SESSION,
    "lease_expired": RetryClass.SESSION,
    "agent_ended": RetryClass.SESSION,
}


# Blocks a class may spend before the task ends `failed` with the reason (failure classes
# 3.2.2). Only the environment class is bounded this way: the other classes already
# spend `max_attempts`, and admission pauses wait on an account, not on a loop.
RETRY_BUDGET: dict[RetryClass, int] = {RetryClass.ENVIRONMENT: 5}


def retry_class(reason: str | None) -> RetryClass:
    return FAILURE_CLASS.get(reason or "", RetryClass.TASK)


def retry_delay_s(failures: int) -> int:
    """Backoff before a transient failure's retry; `failures` counts this one."""
    return min(60 * 2 ** max(failures - 1, 0), 900)


class LeaseObservation(BaseModel):
    """What the worker host saw for a claimed lease on one heartbeat (stall
    visibility 3.7). Each part is a closed enum; `unknown` means not observed."""

    workspace: Literal["ok", "missing", "unknown"] = "unknown"
    session: Literal["running", "gone", "unknown"] = "unknown"
    delegate: Literal["active", "silent", "unknown"] = "unknown"


StallCause = Literal[
    "workspace_missing",
    "session_gone",
    "silent_delegate_active",
    "no_progress",
    # The API's own disk guard paused the claim (operations.spec.md 3.5): derived
    # from the server-side flag, never from a worker's observation.
    "paused_disk",
    "unknown",
]


class InvalidTransitionError(Exception):
    def __init__(self, state: TaskState, action: Action) -> None:
        super().__init__(f"cannot {action} a task that is {state}")
        self.state = state
        self.action = action


def transition(state: TaskState, action: Action, ctx: TransitionContext) -> TaskState:
    """Return the state after `action`, or raise InvalidTransitionError."""
    S, A = TaskState, Action
    if action is A.CANCEL and state not in TERMINAL:
        return S.CANCELLED
    if action is A.FORCE_ACCEPT and state not in TERMINAL:
        return S.SUCCEEDED
    match state, action:
        case S.AWAITING_APPROVAL, A.APPROVE:
            return S.READY if ctx.deps_done else S.PENDING
        case S.PENDING, A.DEPS_SATISFIED:
            return S.READY
        case S.READY, A.DEPS_ADDED:
            return S.PENDING
        case S.READY, A.CLAIM:
            return S.CLAIMED
        case S.CLAIMED, A.COMPLETE:
            return S.SUCCEEDED if ctx.review is Review.NONE else S.IN_REVIEW
        case S.CLAIMED, A.HANDOFF:
            return S.IN_REVIEW
        case S.CLAIMED, A.FAIL | A.EXPIRE:
            return S.READY if ctx.failures + 1 < ctx.max_attempts else S.FAILED
        case S.CLAIMED, A.REQUEUE | A.RELEASE:
            return S.READY
        case S.CLAIMED | S.READY, A.BLOCK:  # a ready task may wait for quota (3.9)
            return S.BLOCKED
        case S.BLOCKED, A.UNBLOCK:
            return S.READY
        case S.IN_REVIEW, A.ACCEPT:
            return S.SUCCEEDED
        case S.IN_REVIEW, A.REJECT:
            return S.READY
    raise InvalidTransitionError(state, action)


class Usage(BaseModel):
    """What the work cost, as reported by the agent. Recorded, never enforced."""

    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)
    model: str | None = Field(default=None, max_length=100)
    account_id: str | None = None


# The host's diagnostic upload of an attempt (worker lifecycle 3.12.1): not a result.
STDERR_TAIL_ARTIFACT = "stderr-tail"


SUMMARY_MAX_LENGTH = 10_000


class TaskResult(BaseModel):
    """The one result envelope every task completes with (3.11)."""

    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_LENGTH)
    data: dict[str, Any] | None = None
    # Review keys a worker sent at the top level of its COMPLETE instead of under `data`;
    # the API moves them into `data` for a code_review only (independent review 3.5).
    envelope: dict[str, Any] | None = Field(
        default=None, exclude=True
    )  # wire input only
    # Artifact ids uploaded for this task; empty: completion lists the attempt's own.
    artifacts: list[str] = []
    usage: Usage | None = None
    # The worker's claim per checklist item; an item without proof is not done.
    checklist: list[ChecklistReport] = []


SPEC_MAX_LENGTH = 200_000
INPUT_MAX_CHARS = 100_000
MAX_DEPENDENCIES = 100  # task dependencies 3.1
BUDGET_MAX_USD = 10_000  # task cost 3.4


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    spec: str = Field(default="", max_length=SPEC_MAX_LENGTH)
    kind: str = "generic"
    acceptance: list[str] = []
    input: dict[str, Any] = {}
    # Omitted or null here and in `priority`, `deliverable` and `max_attempts`: the
    # project's task default, then the global one, the kind's and the built-in
    # value (task defaults spec 3.2). `[]` is explicit: no capability.
    required_capabilities: list[str] | None = None
    priority: int | None = None
    requires_approval: bool = False
    review: Review = Review.NONE
    # What the task must leave behind (task deliverable spec); checked at creation,
    # completion and, for a PR that must be green or merged, at accept.
    deliverable: Deliverable | None = None
    # Opt-in: a PR-deliverable task may complete with no PR when the result carries
    # an evidenced no-op marker (task deliverable spec 3.4.1). Not defaulted.
    allow_noop: bool = False
    parent_id: str | None = None
    depends_on: list[str] = Field(default=[], max_length=MAX_DEPENDENCIES)
    # Required; a subtask may omit it to inherit its parent's project.
    project: str | None = None
    knowledge: list[str] = []  # page ids pinned to the task, delivered on claim
    # Integration ids (Kubernetes or MCP) of the task's project whose credential the
    # worker installs for each attempt (integrations spec 3.6). Admin only; empty: none.
    integrations: list[str] = Field(default=[], max_length=8)
    max_attempts: int | None = Field(default=None, ge=1, le=20)
    lease_ttl_s: int = Field(default=120, ge=10, le=3600)
    # Wall-clock cap per attempt, counted from the claim; heartbeats and progress
    # notes do not extend it. Omitted: the task default; null or no default: the
    # kind's, then the server's.
    timeout_s: int | None = Field(default=None, ge=60, le=7 * 24 * 3600)
    # Omitted: the task default; null or no default: derived from the title and
    # spec (task difficulty spec). The source defaults to `declared`; an
    # orchestrator suggesting a level sends `inferred`.
    difficulty: Difficulty | None = None
    difficulty_source: DifficultySource | None = None
    # Restrict the task to these engine account providers (e.g. ["local"]); None:
    # unrestricted (local harness spec 3).
    account_providers: list[str] | None = None
    # Pinned engine/executor and model; None: policy and account priority.
    harness_model: HarnessModel | None = None
    executor_model: ExecutorModel | None = None
    # Pin the engine lease to one account (id or name; stored as its id), e.g. the
    # local Strata account or one custom account (task models spec 3.4).
    harness_account: AccountRef | None = None
    # Cap on estimated spend (task cost spec 3.4). Omitted: the task default
    # `task_default_budget_usd`; an explicit null: no budget.
    budget_usd: float | None = Field(default=None, gt=0, le=BUDGET_MAX_USD)
    # Optional goal link & target criteria (goals spec 3.4): links the created
    # task atomically as `launched_by_goal` and populates `goal_task_criteria`.
    goal_id: str | None = Field(default=None, min_length=1, max_length=100)
    goal_spec_update_version: int | None = Field(default=None, ge=1)
    goal_criterion_ids: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("input")
    @classmethod
    def _input_size(cls, value: dict[str, Any]) -> dict[str, Any]:
        # Compact JSON length, mirroring the knowledge body character cap.
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        if len(encoded) > INPUT_MAX_CHARS:
            raise ValueError(f"input exceeds {INPUT_MAX_CHARS} characters")
        delivery = value.get("delivery")
        if (
            isinstance(delivery, dict)
            and "deny_merge" in delivery
            and not isinstance(delivery["deny_merge"], bool)
        ):
            raise ValueError("input.delivery.deny_merge must be a boolean")
        return value

    @field_validator("account_providers")
    @classmethod
    def _engine_providers(cls, value: list[str] | None) -> list[str] | None:
        return validate_account_providers(value)

    @model_validator(mode="after")
    def _harness_allowed(self) -> "TaskCreate":
        if why := check_harness_providers(self.harness_model, self.account_providers):
            raise ValueError(f"harness_model: {why}")
        return self


class Failover(BaseModel):
    """The last switch of the account serving a task (account selection 3.6)."""

    from_account: str | None  # account names, never credentials
    to_account: str | None  # None: nothing usable was left (awaiting quota)
    reason: str  # sanitized: one line, no tokens or query strings
    at: datetime
    attempt: int
    reason_code: Literal["quota_exhausted", "auth_expired"] | None = None
    reset_status: Literal["stated", "ambiguous", "absent"] | None = None
    reset_text: str | None = None
    reset_at: datetime | None = None
    source: Literal["structured", "notice", "log"] | None = None
    outcome: Literal["switched", "awaiting_quota", "switch_failed"] | None = None
    apply: Literal["pending", "applied", "not_needed", "failed"] | None = None
    apply_error: str | None = None
    applied_at: datetime | None = None


class ServingAccount(BaseModel):
    id: str
    name: str
    provider: str
    # Custom accounts only (custom accounts spec 3): the configured engine model and
    # the host calls go to. Not provider-observed: the model actually served may differ.
    model: str | None = None
    host: str | None = None
    # Which attempt this describes and where it was read: the live engine lease
    # (`lease`) or the record kept for the latest attempt (`attempt`).
    attempt: int | None = None
    source: Literal["lease", "attempt"] = "lease"
    # Argus selected this account for the attempt. It is not proof the provider used
    # it; the model the provider reported is `observed_model`, separately.
    evidence: Literal["leased"] = "leased"
    leased_at: datetime | None = None
    released_at: datetime | None = None
    release_reason: str | None = None
    observed_model: str | None = None
    observed_evidence: Evidence = "not_reported"


class Task(BaseModel):
    id: str
    parent_id: str | None
    kind: str
    title: str
    spec: str
    acceptance: list[str]
    input: dict[str, Any]
    required_capabilities: list[str]
    priority: int
    state: TaskState
    requires_approval: bool
    review: Review
    prompt_trust: PromptTrust
    assignee_agent_id: str | None
    lease_expires_at: datetime | None
    lease_ttl_s: int
    timeout_s: int | None
    timeout_at: datetime | None  # this attempt's deadline while claimed
    attempt: int
    failures: int
    max_attempts: int
    result: TaskResult | None
    error: str | None
    # Which attempt reported `error` and when; null when unknown (older rows).
    error_attempt: int | None = None
    error_at: datetime | None = None
    # `current`: the error ends or holds the task as it stands. `previous`: it is an
    # earlier attempt's, and the task was requeued or claimed again since.
    error_scope: Literal["current", "previous"] | None = None
    block_reason: str | None
    # Session continuity: ask/quota pause on the current claimed attempt
    # (session-continuity.spec.md 3.2). Orthogonal to paused_disk_at.
    pause_reason: Literal["ask", "quota"] | None = None
    paused_at: datetime | None = None
    pause_account_id: str | None = None
    # QUESTION that opened an ask pause; only that answer clears it (3.2).
    pause_decision_id: str | None = None
    # Set when the task succeeds: accepted, with a deviation, or not reviewed.
    review_disposition: ReviewDisposition | None = None
    # The attempt that ended last was OOM-killed (failure classes 3.2.1).
    oom_kill: bool = False
    failure_class: FailureClass | None = None
    progress_message: str | None
    progress_percent: int | None
    progress_at: datetime | None
    progress_kind: ProgressKind | None = None
    progress_data: dict[str, Any] | None = None
    output_at: datetime | None = (
        None  # last accepted live-log batch (task-live-log spec)
    )
    depends_on: list[str]
    project: str
    knowledge: list[str]
    integrations: list[str] = []  # opted-in integration ids, never a secret
    difficulty: Difficulty = Difficulty.STANDARD
    difficulty_source: DifficultySource = DifficultySource.INFERRED
    deliverable: Deliverable = Deliverable.RESPONSE
    allow_noop: bool = False
    # `noop` when the task completed a PR deliverable with an evidenced no-op.
    delivery_outcome: Literal["noop"] | None = None
    account_providers: list[str] | None = None
    harness_model: HarnessModel | None = None
    executor_model: ExecutorModel | None = None
    harness_account: str | None = None
    budget_usd: float | None = None  # task cost spec 3.4
    # Set by the server when the internal orchestrator creates the task from a
    # conversation turn (internal-orchestrator.spec.md 3.6); never a tool argument.
    origin_conversation_id: str | None = None
    created_by: str
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None  # set while an operator has archived it
    version: str  # updated_at; pass it back as expected_version
    # The fields an edit may change in this state (docs/specs/task-edit.spec.md 3.4).
    editable_fields: list[str] = []
    # Derived on read, never stored: when the earliest exhausted account is usable
    # again (blocked as awaiting_quota), the account running the current attempt,
    # and the last account switch.
    refill_at: datetime | None = None
    serving_account: ServingAccount | None = None
    failover: Failover | None = None
    # Models per layer (model observability 3.6): derived, never stored here.
    models: ModelsSummary = ModelsSummary()
    # The continuation contract (task continuation spec): stored facts + derived view.
    continuation: EffectiveContinuation | None = None
    # Persisted delivery projection (task delivery process spec 3.1); null when unset.
    delivery_process: "DeliveryProcess | None" = None

    @computed_field  # deprecated: read `difficulty`
    @property
    def complexity(self) -> Literal["trivial", "standard", "hard"]:
        """The pre-difficulty three-level view, for clients that still read it:
        `simple` is `trivial` there, as both prefer the cheap executor."""
        if self.difficulty is Difficulty.SIMPLE:
            return "trivial"
        return self.difficulty.value  # type: ignore[return-value]


class QuotaResume(NativeSessionReport):
    """The native session the previous attempt left, offered once to the next claim
    (quota resume spec 3.3). `node` is the agent that held it; `cause` says why the
    attempt ended."""

    node: str
    from_attempt: int
    # Attempts recorded before `cause` existed were quota pauses.
    # Widened by session-continuity.spec.md 3.4.
    cause: Literal[
        "quota",
        "session_lost",
        "agent_ended",
        "released",
        "review_rejected",
        "auth_expired",
    ] = "quota"


class PriorWorkspace(BaseModel):
    """Where an earlier attempt's workspace lived and what is known of its work, offered
    to the next claim (task workspace spec 3.7). `checkpoint_state` is what the attempt's
    worker reported (`running`, `saved`, `nothing_to_save`, `failed`); null when it
    reported nothing. Never a path or a checkpoint reference."""

    attempt: int
    owner_agent_id: str
    owner_node_id: str | None = None
    owner_status: Literal["live", "stale", "ended", "unknown"] = "unknown"
    checkpoint_state: (
        Literal["running", "saved", "nothing_to_save", "failed"] | None
    ) = None
    completed: bool = False
    """The attempt's structured completion was accepted: a later `failed` checkpoint
    step is then an audit note, not unpublished work."""


class ClaimedTask(Task):
    """A claimed task plus knowledge worth reading first: pinned pages, then the
    best matches for the task in its project (references only)."""

    knowledge_refs: list[KnowledgeRef] = []
    # The engine account reserved in the claim's own transaction, when the claimer
    # held none: the worker applies it instead of leasing again.
    engine_lease: AccountLease | None = None
    execution: ExecutionSelection | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    executor_lease: AccountLease | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    # Effective model policy for the task's project at claim (settings.spec.md 3.4).
    # The channel prefers these over the host file; revision fences a stale snapshot.
    model_policy: dict[str, dict[str, list[str]]] | None = None
    model_policy_revision: str | None = None
    # The harness pin fell back for this attempt (task models spec 3.3): `from`,
    # `to` ({provider, model, account ids and names}), `reason`, `attempt`. The
    # channel then drops the pinned model and keeps a held fallback account.
    model_switch: dict[str, Any] | None = None
    # Steers the previous attempt was sent but never confirmed (task steering spec
    # 3.3): they may or may not have been applied. A count only, never the text.
    steer_unknown: int = 0
    # The project's repository as Argus resolves it at claim (project record, else
    # the pools' agreed allowlist); null when unknown or for `global`.
    project_repository: str | None = None
    # The previous attempt's quota-paused native session, not yet taken (quota
    # resume spec 3.3). The channel resumes it or reports why it did not.
    quota_resume: QuotaResume | None = None
    # Every earlier attempt's workspace owner and checkpoint step, oldest first (task
    # workspace spec 3.7); empty on a first attempt. A server that predates it omits it:
    # the channel then cannot tell where earlier work lives.
    prior_workspaces: list[PriorWorkspace] = []
    # Effective difficulty → executor chain for this task's level (task difficulty /
    # settings 3.7). Empty list: no delegated executor; the harness does the work.
    difficulty_executors: list[str] | None = None
    # Effective git author {name, email} for this task's project (project override
    # over global, settings 3.8); null when neither is set, and the worker's git
    # then refuses commit-class commands.
    git_identity: dict[str, str] | None = None
    # Effective `command_guard.enabled` for this task's project (settings 3.9); the
    # worker turns the command-guard hook off for the attempt when false.
    command_guard_enabled: bool = True
    # Effective `delivery.auto_merge` for this task's project (settings 3.10): with a
    # `pr_merged` deliverable the worker may merge its own PR.
    auto_merge: bool = False
    # Effective `review.acceptance` (settings 3.3): completed work waits in `in_review`
    # until its acceptance items are done, so a COMPLETE needs per-item evidence. False
    # from a server that predates it.
    acceptance_enabled: bool = False
    # Effective `review.forge_agentic` (settings 3.12): the project requires the forge's
    # agentic review for the exact head before a PR is ready or merged. Distinct from
    # `review.independent`, the backend `code_review` child. Null: not delivered.
    forge_agentic_review_required: bool | None = None
    # Effective `review.independent` requires a pre-merge independent review for this
    # task (pre-merge independent review spec 3.3). When true, merging is denied until
    # `independent_review_approved_head` matches the live PR and exact full head SHA.
    independent_review_required: bool = False
    independent_review_approved_pr: str | None = None
    independent_review_approved_head: str | None = None
    # Effective `review.before_pr` with independent review required (settings 3.14):
    # deliver pushes the branch and leaves the PR to Argus, which opens it once the
    # review approves the branch's exact head.
    review_before_pr: bool = False
    # Effective `delivery.pr_body_refs_only` (settings 3.17), sent only when true: PR
    # bodies say Refs and never use a closing keyword.
    pr_body_refs_only: bool = False


def _rebuild_task_models() -> None:
    # Whichever of this module and delivery_process loads second completes the models.
    from argus_core import delivery_process

    process = getattr(delivery_process, "DeliveryProcess", None)
    if process is None:
        return
    for model in (Task, ClaimedTask):
        model.model_rebuild(_types_namespace={"DeliveryProcess": process})


_rebuild_task_models()
