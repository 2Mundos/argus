-- Session continuity (docs/specs/session-continuity.spec.md 3.2): an ask or
-- quota pause holds the claimed attempt in place. Orthogonal to paused_disk_at.
-- Cleared on every attempt-ending transition and on resume.
ALTER TABLE tasks ADD COLUMN pause_reason TEXT;
ALTER TABLE tasks ADD COLUMN paused_at TEXT;
ALTER TABLE tasks ADD COLUMN pause_account_id TEXT;
-- The QUESTION that opened an ask pause; answer clears only when it matches.
ALTER TABLE tasks ADD COLUMN pause_decision_id TEXT;
