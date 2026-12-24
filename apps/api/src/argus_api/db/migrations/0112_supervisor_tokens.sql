-- A token for a pool's host worker supervisor, good for its sync only
-- (host-worker-supervisor.spec.md 3.6). SQLite cannot alter CHECK, so rebuild.
CREATE TABLE tokens_new (
    id          TEXT PRIMARY KEY,
    token_hash  TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL CHECK (kind IN ('bootstrap', 'agent', 'admin', 'supervisor')),
    role        TEXT NOT NULL CHECK (role IN ('orchestrator', 'worker', 'admin', 'supervisor')),
    label       TEXT,
    agent_id    TEXT REFERENCES agents (id),
    instance_id TEXT,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT,
    used_at     TEXT,
    revoked_at  TEXT,
    pool        TEXT REFERENCES pools (name) ON DELETE CASCADE,
    CHECK ((kind = 'agent') = (agent_id IS NOT NULL)),
    CHECK ((kind = 'admin') = (role = 'admin')),
    CHECK ((kind = 'supervisor') = (role = 'supervisor')),
    CHECK ((kind = 'supervisor') = (pool IS NOT NULL))
) STRICT;

INSERT INTO tokens_new (id, token_hash, kind, role, label, agent_id, instance_id,
                        created_by, created_at, expires_at, used_at, revoked_at)
SELECT id, token_hash, kind, role, label, agent_id, instance_id,
       created_by, created_at, expires_at, used_at, revoked_at
FROM tokens;

DROP TABLE tokens;
ALTER TABLE tokens_new RENAME TO tokens;

CREATE INDEX tokens_agent ON tokens (agent_id) WHERE revoked_at IS NULL;
CREATE INDEX tokens_instance ON tokens (instance_id) WHERE revoked_at IS NULL;
CREATE INDEX tokens_admin ON tokens (kind) WHERE kind = 'admin' AND revoked_at IS NULL;
CREATE INDEX tokens_pool ON tokens (pool) WHERE revoked_at IS NULL;
