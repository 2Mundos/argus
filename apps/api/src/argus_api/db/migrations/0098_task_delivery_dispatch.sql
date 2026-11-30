CREATE TABLE task_delivery_dispatches (
  dedupe_key TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  attempt INTEGER NOT NULL,
  action TEXT NOT NULL CHECK (
    action IN ('review_handoff', 'merge_dispatch')
  ),
  pr TEXT NOT NULL,
  head_sha TEXT NOT NULL,
  process_revision TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending'
    CHECK (state IN ('pending', 'done', 'failed')),
  tries INTEGER NOT NULL DEFAULT 0,
  failure TEXT,
  created_at TEXT NOT NULL,
  closed_at TEXT
);

CREATE INDEX idx_task_delivery_dispatches_pending
  ON task_delivery_dispatches(task_id, state)
  WHERE state = 'pending';
