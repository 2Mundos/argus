-- The QUESTION that opened an ask pause; answer clears only when it matches.
-- 0095 first shipped without this column and was later edited in place, so
-- databases that had already applied it never got it.
ALTER TABLE tasks ADD COLUMN pause_decision_id TEXT;
