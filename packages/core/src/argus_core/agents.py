"""Agent identity and liveness models (worker lifecycle 3.4)."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field, field_validator


class Role(StrEnum):
    ORCHESTRATOR = "orchestrator"
    WORKER = "worker"


class AgentState(StrEnum):
    """Stored state. Whether an active agent is busy or idle is derived from the
    tasks it holds, never stored, so it cannot drift."""

    ACTIVE = "active"
    DRAINING = "draining"  # finishes current work, claims nothing new
    GONE = "gone"  # left cleanly
    LOST = "lost"  # missed heartbeats; irreversible for this identity


LIVE = frozenset({AgentState.ACTIVE, AgentState.DRAINING})

# Heartbeat cadence and the loss threshold (worker lifecycle 3.4).
HEARTBEAT_INTERVAL_S = 30
LOST_AFTER_S = 3 * HEARTBEAT_INTERVAL_S


class AgentRuntime(BaseModel):
    """What an agent says it runs, sent on heartbeat. Self-reported: it proves a
    live process said so, not that the engine or model works."""

    worker_version: str | None = Field(default=None, max_length=100)
    engine: str | None = Field(default=None, max_length=100)
    executor: str | None = Field(default=None, max_length=100)
    # The node the worker runs on (`ARGUS_NODE_ID`, else its hostname): where its
    # task workspace lives. Self-reported, like the rest of this object.
    node_id: str | None = Field(default=None, max_length=200)
    # Capabilities the worker will act on. `steer` means it injects operator steers.
    features: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("features")
    @classmethod
    def _features(cls, value: list[str]) -> list[str]:
        kept: list[str] = []
        for item in value:
            item = item.strip()
            if not item or len(item) > 40:
                raise ValueError("a feature name must be 1 to 40 characters")
            if item not in kept:
                kept.append(item)
        return kept


class Agent(BaseModel):
    id: str
    name: str
    role: Role
    instance_id: str | None
    capabilities: list[str]
    state: AgentState
    claimed_tasks: int
    last_heartbeat_at: datetime
    created_at: datetime
    ended_at: datetime | None
    end_reason: str | None
    archived_at: datetime | None = None  # set while an operator has archived it
    runtime: AgentRuntime | None = None  # last reported on heartbeat
    # Earliest quiet_at among claimed tasks; null when none are quiet.
    quiet_since: datetime | None = None
    # Earliest paused_at among claimed tasks with pause_reason (session continuity 3.2).
    paused_since: datetime | None = None
    # Derived on read, never stored: the project of the current claimed task
    # (most recently updated; null while the worker holds none), and the
    # provider/model of its latest model run, delegate layer first. The model
    # is the observed model when reported, else the configured or requested
    # one (`model_observed` says which).
    current_project: str | None = None
    provider: str | None = None
    model: str | None = None
    model_observed: bool = False


class BootstrapTokenCreate(BaseModel):
    role: Role = Role.WORKER
    instance_id: str | None = None
    ttl_s: int = Field(default=3600, ge=60, le=7 * 24 * 3600)


class AgentRegister(BaseModel):
    bootstrap_token: str
    name: str = Field(default="", max_length=100)
    capabilities: list[str] = []
