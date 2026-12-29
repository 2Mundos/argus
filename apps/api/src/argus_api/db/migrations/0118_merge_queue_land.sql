-- Landing (docs/specs/merge-queue.spec.md 3.8).
-- The task that asked for its pull request to be merged; NULL is verified only.
ALTER TABLE merge_queue_entries ADD COLUMN task_id TEXT REFERENCES tasks (id);
-- Set just before the merge call. A running entry that has it is never verified again
-- before the forge was read back, whatever happened to the process in between.
ALTER TABLE merge_queue_entries ADD COLUMN landing_base TEXT;
-- The commit the queue merged.
ALTER TABLE merge_queue_entries ADD COLUMN landed_sha TEXT;

-- A project whose queue lands nothing until an admin resumes it.
CREATE TABLE merge_queue_halts (
    project   TEXT PRIMARY KEY REFERENCES projects (slug),
    entry_id  INTEGER NOT NULL REFERENCES merge_queue_entries (id),
    reason    TEXT NOT NULL,
    halted_at TEXT NOT NULL
) STRICT;
