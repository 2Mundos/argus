-- Evidenced no-op completion of a PR deliverable (docs/specs/task-deliverable.spec.md
-- 3.4.1): `allow_noop` is the task's opt-in; `delivery_outcome` records `noop` when the
-- task completed without a PR. Both default to the pre-existing behaviour.
ALTER TABLE tasks ADD COLUMN allow_noop INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN delivery_outcome TEXT CHECK (delivery_outcome IS NULL OR delivery_outcome = 'noop');
