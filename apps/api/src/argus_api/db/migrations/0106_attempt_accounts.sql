-- The engine account Argus selected for an attempt (docs/specs/model-observability.spec.md
-- "Serving account"). Append-only: one row per engine lease taken for an attempt, so a
-- failover appends and never rewrites. Selection evidence only: Argus chose the account,
-- which is not proof the provider served the run. Ids, names and provider only; no
-- config, host or credential. No FK to `accounts` or `account_leases`: the record
-- outlives a deleted account. Attempts before this migration have no row (unknown).
CREATE TABLE attempt_accounts (
    id               INTEGER PRIMARY KEY,
    task_id          TEXT NOT NULL REFERENCES tasks (id),
    task_attempt_id  INTEGER NOT NULL REFERENCES task_attempts (id),
    attempt          INTEGER NOT NULL,
    lease_id         TEXT NOT NULL UNIQUE,
    account_id       TEXT NOT NULL,
    account_name     TEXT NOT NULL,
    provider         TEXT NOT NULL,
    role             TEXT NOT NULL CHECK (role = 'engine'),
    configured_model TEXT,
    leased_at        TEXT NOT NULL,
    released_at      TEXT,
    release_reason   TEXT
) STRICT;
CREATE INDEX attempt_accounts_task ON attempt_accounts (task_id, id);

-- Every way a lease ends (release, replace, route advance) closes its record.
CREATE TRIGGER attempt_accounts_released AFTER UPDATE OF released_at ON account_leases
WHEN OLD.released_at IS NULL AND NEW.released_at IS NOT NULL
BEGIN
    UPDATE attempt_accounts
       SET released_at = NEW.released_at, release_reason = NEW.release_reason
     WHERE lease_id = NEW.id AND released_at IS NULL;
END;
