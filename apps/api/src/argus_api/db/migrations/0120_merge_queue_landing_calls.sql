-- How often the merge of a running entry was sent (docs/specs/merge-queue.spec.md 3.8),
-- counted before each call, so that a restart does not start the count again.
ALTER TABLE merge_queue_entries ADD COLUMN landing_calls INTEGER NOT NULL DEFAULT 0;
