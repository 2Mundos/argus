-- argus: foreign keys off
-- Serving-account records per attempt (docs/specs/model-observability.spec.md 3.8).
-- 0106 made `lease_id` globally unique and required a snapshot row: an agent's held
-- lease served by a second task or attempt recorded nothing for it, and dropping the
-- snapshot of a voided runtime-prepare claim failed on the foreign key. Now one record
-- per (attempt snapshot, lease), and dropping a snapshot detaches its records
-- (`task_attempt_id` NULL) instead of deleting them: the selection evidence of a
-- voided claim stays, and no attempt reads it. Every existing row is copied unchanged.
DROP TRIGGER attempt_accounts_released;
CREATE TABLE attempt_accounts_new (
    id               INTEGER PRIMARY KEY,
    task_id          TEXT NOT NULL REFERENCES tasks (id),
    task_attempt_id  INTEGER REFERENCES task_attempts (id) ON DELETE SET NULL,
    attempt          INTEGER NOT NULL,
    lease_id         TEXT NOT NULL,
    account_id       TEXT NOT NULL,
    account_name     TEXT NOT NULL,
    provider         TEXT NOT NULL,
    role             TEXT NOT NULL CHECK (role = 'engine'),
    configured_model TEXT,
    leased_at        TEXT NOT NULL,
    released_at      TEXT,
    release_reason   TEXT,
    UNIQUE (task_attempt_id, lease_id)
) STRICT;
INSERT INTO attempt_accounts_new
    (id, task_id, task_attempt_id, attempt, lease_id, account_id, account_name,
     provider, role, configured_model, leased_at, released_at, release_reason)
SELECT id, task_id, task_attempt_id, attempt, lease_id, account_id, account_name,
       provider, role, configured_model, leased_at, released_at, release_reason
FROM attempt_accounts;
DROP TABLE attempt_accounts;
ALTER TABLE attempt_accounts_new RENAME TO attempt_accounts;
CREATE INDEX attempt_accounts_task ON attempt_accounts (task_id, id);
CREATE INDEX attempt_accounts_lease ON attempt_accounts (lease_id);

-- Every way a lease ends (release, replace, route advance) closes its open records.
CREATE TRIGGER attempt_accounts_released AFTER UPDATE OF released_at ON account_leases
WHEN OLD.released_at IS NULL AND NEW.released_at IS NOT NULL
BEGIN
    UPDATE attempt_accounts
       SET released_at = NEW.released_at, release_reason = NEW.release_reason
     WHERE lease_id = NEW.id AND released_at IS NULL;
END;
