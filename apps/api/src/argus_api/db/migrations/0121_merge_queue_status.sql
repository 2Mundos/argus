-- NULL for shadow verdicts. A pending status can be sent without rerunning checks.
ALTER TABLE merge_queue_entries ADD COLUMN status_state TEXT
    CHECK (status_state IN ('pending', 'posted'));
ALTER TABLE merge_queue_entries ADD COLUMN verified_base TEXT;
-- The permitted person whose approval authorized this call in place of a model.
ALTER TABLE merge_queue_entries ADD COLUMN forge_approver TEXT;
