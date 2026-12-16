-- Phase 6 NanoClaw retirement (docs/specs/native-worker.spec.md 3.6 item 7):
-- preserve every historical row in tasks, instances, events and model_executions;
-- archive non-system NanoClaw pools at zero replicas (kept visible read-only);
-- convert a NanoClaw system orchestrator pool to built-in; normalize stored
-- execution chains (global and per-project), pool capability prefixes and
-- orchestrator.runtime. Idempotent WHERE clauses make re-application a no-op.
-- argus: foreign keys off

-- Non-system NanoClaw pools: zero replicas and mark retired while keeping rows
-- readable for operator visibility.
UPDATE pools
   SET desired_replicas = 0,
       max_replicas = 0,
       config = json_set(
           CASE WHEN json_valid(config) THEN config ELSE '{}' END,
           '$.retired', json('true'),
           '$.retired_reason', 'phase6_nanoclaw'
       )
 WHERE runtime = 'nanoclaw'
   AND (system IS NULL OR system != 'orchestrator')
   AND (
       desired_replicas != 0
       OR max_replicas != 0
       OR NOT json_valid(config)
       OR json_extract(config, '$.retired') IS NOT 1
       OR json_extract(config, '$.retired_reason') IS NOT 'phase6_nanoclaw'
   );

-- System orchestrator pool: convert from NanoClaw Docker container to built-in
-- in-process runtime and clear NanoClaw-only config fields.
UPDATE pools
   SET target = 'inprocess',
       runtime = 'builtin',
       image = 'builtin',
       capabilities = '[]',
       config = json_set(
           CASE WHEN json_valid(config) THEN config ELSE '{}' END,
           '$.docker', json('{}'),
           '$.kubernetes', json('null'),
           '$.nanoclaw', json('null'),
           '$.worker', json('null'),
           '$.template', json('null'),
           '$.retired_from', 'nanoclaw'
       )
 WHERE system = 'orchestrator'
   AND runtime = 'nanoclaw';

-- Normalize any stored nanoclaw:* capability prefixes on pools to worker:*.
UPDATE pools
   SET capabilities = REPLACE(capabilities, '"nanoclaw:', '"worker:')
 WHERE capabilities LIKE '%"nanoclaw:%';

-- Normalize global and per-project execution chains (and any legacy review.chains
-- row) from runtime "nanoclaw" / nanoclaw:* capability ids to "worker" / worker:*.
UPDATE settings
   SET value = REPLACE(
           REPLACE(
               REPLACE(value,
                   '"runtime": "nanoclaw"', '"runtime": "worker"'),
               '"runtime":"nanoclaw"', '"runtime":"worker"'),
           '"nanoclaw:', '"worker:')
 WHERE key IN ('execution.chains', 'review.chains')
   AND (
       value LIKE '%"runtime":"nanoclaw"%'
       OR value LIKE '%"runtime": "nanoclaw"%'
       OR value LIKE '%"nanoclaw:%'
   );

-- Explicit orchestrator.runtime = "nanoclaw" becomes "builtin".
UPDATE settings
   SET value = '"builtin"'
 WHERE key = 'orchestrator.runtime'
   AND value = '"nanoclaw"';
