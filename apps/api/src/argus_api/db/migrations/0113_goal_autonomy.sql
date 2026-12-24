-- Multi-dispatch tracking per goal cycle and pre-spend abort backoff on
-- pending assessments (docs/specs/goals.spec.md 3.4).

ALTER TABLE goal_pending_assessments ADD COLUMN not_before TEXT;
ALTER TABLE goal_pending_assessments ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0
    CHECK (retry_count >= 0);

CREATE TABLE goal_cycle_dispatches (
    id              INTEGER PRIMARY KEY,
    cycle_id        TEXT NOT NULL REFERENCES goal_cycles (id),
    goal_id         TEXT NOT NULL REFERENCES goals (id),
    task_id         TEXT NOT NULL REFERENCES tasks (id),
    dispatch_kind   TEXT NOT NULL CHECK (dispatch_kind IN ('create_task', 'retry_task', 'unblock_task')),
    dispatch_digest TEXT,
    created_at      TEXT NOT NULL
) STRICT;

CREATE INDEX goal_cycle_dispatches_cycle ON goal_cycle_dispatches (cycle_id, id);
CREATE UNIQUE INDEX goal_cycle_dispatches_dedup
    ON goal_cycle_dispatches (cycle_id, dispatch_kind, dispatch_digest)
    WHERE dispatch_digest IS NOT NULL;
