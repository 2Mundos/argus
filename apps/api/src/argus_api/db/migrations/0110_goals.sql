-- Persistent goals: revisions, criteria, goal-task links, typed evidence,
-- verdicts, pending assessments, cycle reservations, and per-step usage
-- (docs/specs/goals.spec.md).

CREATE TABLE goals (
    id                      TEXT PRIMARY KEY,
    project                 TEXT NOT NULL REFERENCES projects (slug),
    title                   TEXT NOT NULL,
    state                   TEXT NOT NULL
                            CHECK (state IN ('draft', 'active', 'paused', 'completed', 'cancelled')),
    previous_state          TEXT
                            CHECK (previous_state IS NULL OR previous_state IN ('draft', 'active', 'paused', 'completed')),
    mode                    TEXT NOT NULL
                            CHECK (mode IN ('track_only', 'automatic')),
    version                 INTEGER NOT NULL DEFAULT 1,
    revision                INTEGER NOT NULL DEFAULT 1,
    source_kind             TEXT NOT NULL CHECK (source_kind IN ('spec', 'text')),
    source_json             TEXT NOT NULL,
    criteria_confirmed      INTEGER NOT NULL DEFAULT 0 CHECK (criteria_confirmed IN (0, 1)),
    criteria_confirmed_by   TEXT,
    criteria_confirmed_at   TEXT,
    cycle_budget            INTEGER NOT NULL DEFAULT 6
                            CHECK (cycle_budget >= 1 AND cycle_budget <= 50),
    cycles_used             INTEGER NOT NULL DEFAULT 0 CHECK (cycles_used >= 0),
    pause_reason            TEXT,
    next_action             TEXT,
    latest_change           TEXT,
    final_report_json       TEXT,
    origin_conversation_id  TEXT REFERENCES conversations (id),
    origin_message_id       TEXT,
    created_by              TEXT NOT NULL,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    activated_at            TEXT,
    completed_at            TEXT,
    cancelled_at            TEXT
) STRICT;

CREATE INDEX goals_project_state ON goals (project, state, updated_at DESC);

CREATE TABLE goal_revisions (
    id                  TEXT PRIMARY KEY,
    goal_id             TEXT NOT NULL REFERENCES goals (id),
    revision            INTEGER NOT NULL,
    source_json         TEXT NOT NULL,
    criteria_json       TEXT NOT NULL,
    criteria_confirmed  INTEGER NOT NULL DEFAULT 0 CHECK (criteria_confirmed IN (0, 1)),
    confirmed_by        TEXT,
    confirmed_at        TEXT,
    note                TEXT,
    created_by          TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    UNIQUE (goal_id, revision)
) STRICT;

CREATE INDEX goal_revisions_goal ON goal_revisions (goal_id, revision);

CREATE TABLE goal_criteria (
    goal_id               TEXT NOT NULL REFERENCES goals (id),
    id                    TEXT NOT NULL,
    revision              INTEGER NOT NULL,
    position              INTEGER NOT NULL,
    outcome               TEXT NOT NULL,
    evidence_requirement  TEXT NOT NULL,
    source_ref            TEXT,
    human_only            INTEGER NOT NULL DEFAULT 0 CHECK (human_only IN (0, 1)),
    status                TEXT NOT NULL CHECK (status IN ('open', 'needs_review', 'verified')),
    verified_revision     INTEGER,
    verified_evidence_id  TEXT,
    tested_revision       TEXT,
    verified_by           TEXT,
    verified_at           TEXT,
    verdict_rationale     TEXT,
    PRIMARY KEY (goal_id, id)
) STRICT;

CREATE INDEX goal_criteria_order ON goal_criteria (goal_id, position, id);

CREATE TABLE goal_task_links (
    goal_id     TEXT NOT NULL REFERENCES goals (id),
    task_id     TEXT NOT NULL REFERENCES tasks (id),
    provenance  TEXT NOT NULL CHECK (provenance IN ('launched_by_goal', 'linked_existing')),
    linked_by   TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (goal_id, task_id)
) STRICT;

CREATE INDEX goal_task_links_task ON goal_task_links (task_id);

CREATE TABLE goal_task_criteria (
    goal_id       TEXT NOT NULL REFERENCES goals (id),
    task_id       TEXT NOT NULL REFERENCES tasks (id),
    criterion_id  TEXT NOT NULL,
    PRIMARY KEY (goal_id, task_id, criterion_id)
) STRICT;

CREATE INDEX goal_task_criteria_task ON goal_task_criteria (task_id);

CREATE TABLE goal_evidence (
    id                  TEXT PRIMARY KEY,
    goal_id             TEXT NOT NULL REFERENCES goals (id),
    revision            INTEGER NOT NULL,
    kind                TEXT NOT NULL
                        CHECK (kind IN (
                            'task_artifact',
                            'task_delivery',
                            'independent_review',
                            'human_observation',
                            'external_check'
                        )),
    criterion_ids_json  TEXT NOT NULL,
    task_id             TEXT REFERENCES tasks (id),
    artifact_id         TEXT,
    reference           TEXT,
    tested_revision     TEXT,
    summary             TEXT NOT NULL,
    submitted_by        TEXT NOT NULL,
    created_at          TEXT NOT NULL
) STRICT;

CREATE INDEX goal_evidence_goal ON goal_evidence (goal_id, created_at, id);

CREATE TABLE goal_verdicts (
    id               TEXT PRIMARY KEY,
    goal_id          TEXT NOT NULL REFERENCES goals (id),
    criterion_id     TEXT NOT NULL,
    revision         INTEGER NOT NULL,
    verdict          TEXT NOT NULL CHECK (verdict IN ('verify', 'reject', 'revoke')),
    evidence_id      TEXT REFERENCES goal_evidence (id),
    tested_revision  TEXT,
    reviewer         TEXT NOT NULL,
    rationale        TEXT NOT NULL,
    created_at       TEXT NOT NULL
) STRICT;

CREATE INDEX goal_verdicts_goal ON goal_verdicts (goal_id, created_at, id);

CREATE TABLE goal_pending_assessments (
    goal_id       TEXT PRIMARY KEY REFERENCES goals (id),
    reasons_json  TEXT NOT NULL,
    queued_at     TEXT NOT NULL,
    updated_at    TEXT NOT NULL
) STRICT;

CREATE TABLE goal_cycles (
    id                    TEXT PRIMARY KEY,
    goal_id               TEXT NOT NULL REFERENCES goals (id),
    goal_version          INTEGER NOT NULL,
    goal_revision         INTEGER NOT NULL,
    cycle_number          INTEGER NOT NULL,
    agent_id              TEXT NOT NULL,
    state                 TEXT NOT NULL
                          CHECK (state IN ('reserved', 'running', 'completed', 'released', 'aborted')),
    had_model_spend       INTEGER NOT NULL DEFAULT 0 CHECK (had_model_spend IN (0, 1)),
    dispatched_task_id    TEXT REFERENCES tasks (id),
    dispatch_kind         TEXT CHECK (dispatch_kind IS NULL OR dispatch_kind IN ('create_task', 'retry_task', 'unblock_task')),
    dispatch_digest       TEXT,
    outcome               TEXT,
    summary               TEXT,
    failure_criterion_id  TEXT,
    failure_class         TEXT,
    reserved_at           TEXT NOT NULL,
    finished_at           TEXT,
    UNIQUE (goal_id, id)
) STRICT;

CREATE INDEX goal_cycles_goal_state ON goal_cycles (goal_id, state, reserved_at DESC);
CREATE INDEX goal_cycles_live ON goal_cycles (state, reserved_at)
    WHERE state IN ('reserved', 'running');

CREATE TABLE goal_usage (
    id            INTEGER PRIMARY KEY,
    goal_id       TEXT NOT NULL REFERENCES goals (id),
    cycle_id      TEXT NOT NULL REFERENCES goal_cycles (id),
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cost_usd      REAL,
    model         TEXT,
    at            TEXT NOT NULL,
    measurement   TEXT NOT NULL DEFAULT 'measured'
                  CHECK (measurement IN ('measured', 'unpriced', 'unknown'))
) STRICT;

CREATE INDEX goal_usage_at ON goal_usage (at);
CREATE INDEX goal_usage_goal ON goal_usage (goal_id, at);
