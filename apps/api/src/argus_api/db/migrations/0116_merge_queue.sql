-- Merge queue entries (docs/specs/merge-queue.spec.md 3.6). `id` is the FIFO order:
-- an entry that is verified again keeps its row, and so its place.
CREATE TABLE merge_queue_entries (
    id             INTEGER PRIMARY KEY,
    project        TEXT NOT NULL REFERENCES projects (slug),
    pr             TEXT NOT NULL,
    pr_number      INTEGER NOT NULL,
    head_sha       TEXT NOT NULL,
    state          TEXT NOT NULL DEFAULT 'waiting'
                   CHECK (state IN ('waiting', 'running', 'done')),
    verdict        TEXT CHECK (verdict IN ('passed', 'failed', 'timed_out', 'conflict',
                                           'infra_error', 'cancelled')),
    reason         TEXT,
    base_sha       TEXT,
    tree_sha       TEXT,
    checks_json    TEXT NOT NULL DEFAULT '[]',
    -- The one retry an infra_error gets, and restarts in a row (3.5).
    infra_retries  INTEGER NOT NULL DEFAULT 0,
    interruptions  INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT,
    CHECK ((state = 'done') = (verdict IS NOT NULL))
) STRICT;

-- A cancelled head may enter again (reopened PR, queue switched back on).
CREATE UNIQUE INDEX merge_queue_entries_head ON merge_queue_entries (project, pr, head_sha)
    WHERE verdict IS NOT 'cancelled';
-- At most one verification on the node.
CREATE UNIQUE INDEX merge_queue_entries_running ON merge_queue_entries (state)
    WHERE state = 'running';
CREATE INDEX merge_queue_entries_waiting ON merge_queue_entries (id) WHERE state = 'waiting';
