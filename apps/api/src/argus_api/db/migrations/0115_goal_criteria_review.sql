-- Agent review of a spec goal's proposed criteria before an admin confirms them
-- (docs/specs/goals.spec.md 3.1.2). One row per review task; the newest row counts.
CREATE TABLE goal_criteria_reviews (
    task_id        TEXT PRIMARY KEY REFERENCES tasks (id),
    goal_id        TEXT NOT NULL REFERENCES goals (id),
    state          TEXT NOT NULL
                   CHECK (state IN ('running', 'proposed', 'failed', 'superseded', 'confirmed')),
    -- The criteria and excluded items sent for review: anything the result leaves
    -- out is added back as an excluded item.
    items_json     TEXT NOT NULL,
    proposal_json  TEXT,
    error          TEXT,
    requested_by   TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    finished_at    TEXT
) STRICT;

CREATE INDEX goal_criteria_reviews_goal ON goal_criteria_reviews (goal_id, created_at);
CREATE UNIQUE INDEX goal_criteria_reviews_running ON goal_criteria_reviews (goal_id)
    WHERE state = 'running';

-- No spec draft has a review yet, so none may keep a confirmation.
UPDATE goal_revisions SET criteria_confirmed = 0, confirmed_by = NULL, confirmed_at = NULL
WHERE goal_id IN (SELECT id FROM goals WHERE source_kind = 'spec'
                  AND (state = 'draft' OR previous_state = 'draft'));
UPDATE goals SET criteria_confirmed = 0, criteria_confirmed_by = NULL, criteria_confirmed_at = NULL
WHERE source_kind = 'spec' AND (state = 'draft' OR previous_state = 'draft');

-- A draft of a whole file stored the file's first heading as its section, which would
-- limit the review to it. The text of a chosen section starts with that section's
-- heading and holds no other heading of the same or a higher level.
UPDATE goal_revisions SET source_json = json_set(source_json, '$.section', NULL)
WHERE json_array_length(source_json, '$.excluded_sections') = 0
  AND (json_extract(source_json, '$.excerpt') NOT LIKE '#%'
       OR EXISTS (SELECT 1 FROM json_each('["# ","## ","### ","#### ","##### ","###### "]') h
                  WHERE length(h.value) <= instr(json_extract(source_json, '$.excerpt'), ' ')
                  AND instr(json_extract(source_json, '$.excerpt'), char(10) || h.value) > 0))
  AND goal_id IN (SELECT id FROM goals WHERE source_kind = 'spec'
                  AND (state = 'draft' OR previous_state = 'draft'));
UPDATE goals SET source_json = json_set(source_json, '$.section', NULL)
WHERE source_kind = 'spec' AND (state = 'draft' OR previous_state = 'draft')
  AND json_array_length(source_json, '$.excluded_sections') = 0
  AND (json_extract(source_json, '$.excerpt') NOT LIKE '#%'
       OR EXISTS (SELECT 1 FROM json_each('["# ","## ","### ","#### ","##### ","###### "]') h
                  WHERE length(h.value) <= instr(json_extract(source_json, '$.excerpt'), ' ')
                  AND instr(json_extract(source_json, '$.excerpt'), char(10) || h.value) > 0));

INSERT INTO task_kinds (
    name, description, input_schema, result_schema,
    default_capabilities, default_lease_ttl_s, default_max_attempts,
    default_timeout_s, default_review, default_knowledge, created_at, updated_at
) VALUES (
    'goal_criteria_review',
    'Read-only review of the criteria extracted from a spec. Runs on subscription accounts only.',
    '{"type":"object","required":["goal_id"],"additionalProperties":false,"properties":{"goal_id":{"type":"string","minLength":1},"path":{"type":["string","null"]},"commit_sha":{"type":["string","null"]},"section":{"type":["string","null"]}}}',
    '{"type":"object","required":["checked_commit","criteria","excluded"],"additionalProperties":false,"properties":{"checked_commit":{"type":"string","pattern":"^[0-9a-f]{40}$"},"criteria":{"type":"array","maxItems":100,"items":{"type":"object","required":["outcome","evidence_requirement","item_ids","status"],"additionalProperties":false,"properties":{"outcome":{"type":"string","minLength":1,"maxLength":500,"pattern":"\\S"},"evidence_requirement":{"type":"string","minLength":1,"maxLength":1000,"pattern":"\\S"},"source_ref":{"type":"string","maxLength":200},"human_only":{"type":"boolean"},"item_ids":{"type":"array","items":{"type":"string"}},"status":{"enum":["open","already_met"]},"evidence":{"type":"array","maxItems":3,"items":{"type":"object","required":["reference","summary"],"additionalProperties":false,"properties":{"reference":{"type":"string","minLength":1,"maxLength":500,"pattern":"\\S"},"summary":{"type":"string","minLength":1,"maxLength":1000,"pattern":"\\S"}}}}},"if":{"properties":{"status":{"const":"already_met"}}},"then":{"required":["evidence"],"properties":{"evidence":{"minItems":1}}}}},"excluded":{"type":"array","items":{"type":"object","required":["item_id","kind","reason"],"additionalProperties":false,"properties":{"item_id":{"type":"string","minLength":1},"kind":{"enum":["non_goal","glossary","open_question","constraint","current_state","rationale","history","duplicate","other"]},"reason":{"type":"string","minLength":1,"maxLength":500,"pattern":"\\S"}}}}}}',
    '[]',
    120,
    3,
    3600,
    'none',
    NULL,
    '2026-12-26T00:00:00.000000Z',
    '2026-12-26T00:00:00.000000Z'
);
