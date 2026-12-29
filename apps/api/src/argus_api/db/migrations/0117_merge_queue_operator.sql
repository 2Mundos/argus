-- What an operator does with a merge queue entry (docs/specs/merge-queue.spec.md 3.6,
-- 3.7): records why it was rejected, cancels it, or has the head verified again.
ALTER TABLE merge_queue_entries ADD COLUMN cause TEXT
    CHECK (cause IN ('pull_request', 'base_combination', 'flaky_test', 'verifier'));
ALTER TABLE merge_queue_entries ADD COLUMN cause_note TEXT;
ALTER TABLE merge_queue_entries ADD COLUMN cancelled_by TEXT;
-- Set on the entry a retry replaced; it keeps its verdict, cause and logs as evidence.
ALTER TABLE merge_queue_entries ADD COLUMN retried_by TEXT;
-- Which `checks` setting the entry ran: evidence counts only the current one.
ALTER TABLE merge_queue_entries ADD COLUMN checks_digest TEXT;

-- One current entry per head. A head the queue cancelled may enter again; one that an
-- operator cancelled waits for a retry.
DROP INDEX merge_queue_entries_head;
CREATE UNIQUE INDEX merge_queue_entries_head ON merge_queue_entries (project, pr, head_sha)
    WHERE retried_by IS NULL AND (verdict IS NOT 'cancelled' OR cancelled_by IS NOT NULL);
CREATE INDEX merge_queue_entries_pr ON merge_queue_entries (project, pr, id);
