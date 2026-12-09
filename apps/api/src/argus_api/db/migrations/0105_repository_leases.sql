-- Proxy-delivered repository leases backed by a project's forge integration
-- (docs/specs/credential-proxy.spec.md 3.3, docs/specs/native-worker.spec.md 3.6).
CREATE TABLE repository_leases (
    id             TEXT PRIMARY KEY,
    integration_id TEXT NOT NULL REFERENCES integrations (id) ON DELETE CASCADE,
    agent_id       TEXT NOT NULL REFERENCES agents (id),
    task_id        TEXT NOT NULL REFERENCES tasks (id),
    attempt        INTEGER NOT NULL,
    leased_at      TEXT NOT NULL,
    released_at    TEXT,
    release_reason TEXT
) STRICT;
CREATE UNIQUE INDEX repository_leases_active_agent ON repository_leases (agent_id)
    WHERE released_at IS NULL;
CREATE INDEX repository_leases_active_integration ON repository_leases (integration_id)
    WHERE released_at IS NULL;
