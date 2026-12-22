-- Exact-commit cache of a repository's Markdown listing and spec frontmatter
-- status (docs/specs/project-specs.spec.md 3.2). Goal links are not stored.

CREATE TABLE project_spec_index_cache (
    repo_key           TEXT NOT NULL,
    commit_sha         TEXT NOT NULL,
    items_json         TEXT NOT NULL,
    truncated          INTEGER NOT NULL CHECK (truncated IN (0, 1)),
    statuses_complete  INTEGER NOT NULL CHECK (statuses_complete IN (0, 1)),
    indexed_at         TEXT NOT NULL,
    PRIMARY KEY (repo_key, commit_sha)
) STRICT;

CREATE INDEX project_spec_index_cache_indexed
    ON project_spec_index_cache (indexed_at);
