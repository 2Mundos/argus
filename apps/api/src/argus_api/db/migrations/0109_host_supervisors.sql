-- Track host-side worker supervisors for `worker` runtime pools
-- (host-worker-supervisor.spec.md 3.1).
CREATE TABLE host_supervisors (
    pool              TEXT PRIMARY KEY REFERENCES pools (name) ON DELETE CASCADE,
    node_id           TEXT NOT NULL,
    pid               INTEGER,
    version           TEXT,
    last_heartbeat_at TEXT NOT NULL
) STRICT;
