---
status: draft
created: 2026-11-29
updated: 2026-11-29
---

# Task delivery process

# 1. Purpose and Scope

Workers and operators need a single deterministic view of how a code task should move
from implementation through independent review to merge and acceptance. Settings are
split across [task defaults](task-defaults.spec.md), [settings](settings.spec.md),
[review policy](review-policy.spec.md) and per-task fields; the effective combination
and the next step should not be re-derived ad hoc in the worker, the inbox, or the
dashboard.

This spec adds a persisted **`delivery_process`** projection on each task: effective
policy fields with provenance and revision, the continuation PR identity when
validated, and a deterministic `next_action` with `reason`. The projection refreshes
when policy-relevant inputs change and when a worker run ends on the delegate layer.

In scope: the JSON column, core resolution and `next_action` rules, API read and
refresh, worker-run-ended handoff to `spawn_reviewer` without fabricating
`TaskResult`, `GET /api/tasks/{id}/process`, MCP `get_task_process`, `argus-task
process`, and listing the projection on task detail reads.

# 2. Non-Goals

- No new board cards or inbox actionable rows; the inbox keeps its own
  [NextAction](mcp-operations.spec.md).
- No change to lease, heartbeat or checkpoint fencing in `finalization.py`.
- No replacement of `POST /tasks/{id}/complete` for tasks that still finish through
  the worker completion path when independent review is off.
- No forge reads inside the projection refresh (forge stays in delivery and
  independent-review paths).

# 3. Decisions Made

## 3.1 Storage

Migration `0095_task_delivery_process.sql` adds:

```sql
ALTER TABLE tasks ADD COLUMN delivery_process TEXT
  CHECK (delivery_process IS NULL OR json_valid(delivery_process));
```

The column holds a JSON document matching `DeliveryProcess` in
`packages/core/src/argus_core/delivery_process.py`. `NULL` means not refreshed yet; the
API may compute on read and persist.

## 3.2 Effective policy fields

Each field is an `EffectivePolicyField` with `value`, `source` (`project`, `global`,
`default`, or `task` for deliverable when the stored task value is explicit), and a
per-field `revision` hash of the canonical JSON value.

| Field | Setting key or source |
| --- | --- |
| `independent_review` | `review.independent` |
| `review_policy` | `review.policy` |
| `auto_merge` | `delivery.auto_merge` |
| `acceptance` | `review.acceptance` |
| `before_pr` | `review.before_pr` |
| `deliverable` | task row, else `task_default_deliverable` |

Project overrides win over global, then registry default (`_setting` in
`settings/service.py`). The combined `policy.revision` is the SHA-256 of the sorted
per-field revisions (same pattern as [execution chains](execution-chains.spec.md)).

## 3.3 PR identity

`pr_identity` is set when the effective continuation has a `pr` artifact whose
`head_sha` is exactly 40 lowercase hex characters. Shorter SHAs or missing PRs are not
validated identity.

## 3.4 `next_action`

Computed in `compute_next_action` from `state`, `kind`, effective `deliverable`,
`independent_review.mode`, validated `pr_identity`, and whether a run-ended handoff
already spawned a reviewer (`handoff_child_id`).

| State | Typical action | Reason |
| --- | --- | --- |
| terminal | `none` | task ended |
| `in_review` | `wait_review` | acceptance or review gate |
| `claimed`, no validated PR, forge deliverable | `deliver` | push and bind a PR with full head |
| `claimed`, validated PR, IR on, no handoff yet | `send_complete` | finish the attempt to enter review |
| `claimed`, validated PR, IR on, handoff done | `wait_review` | independent reviewer active |
| `claimed`, IR off or non-forge deliverable | `send_complete` | complete when work is done |

`args` holds stable identifiers (`task_id`, optional `pr`, `head_sha`, `child_id`).

## 3.5 Worker run ended

After `POST /api/tasks/{id}/models` records executions, when any report for the
**current attempt** ends a **delegate** layer run (`succeeded`, `failed`, or
`cancelled`), `on_worker_run_ended`:

1. Refreshes `delivery_process`.
2. When the parent is `claimed`, independent review is on, the deliverable is forge
   code delivery, and continuation has validated PR identity: calls existing
   `independent_review.spawn_reviewer` with the PR URL and head SHA. It does **not**
   call worker `complete` or invent `TaskResult`.
3. Records `handoff_key` `{attempt}:{head_sha}:{pr_ref}` and `handoff_child_id` so a
   second terminal report does not spawn again (`spawn_reviewer` remains idempotent
   for the same head).

Without a full 40-character head SHA, handoff is skipped.

## 3.6 Reads

- `GET /api/tasks/{id}/process` returns the projection (refresh when stale is allowed;
  first read may persist).
- Task detail (`view=detail` and `GET /api/tasks/{id}`) includes `delivery_process`
  when present.
- MCP `get_task_process` calls the REST route.

## 3.7 `argus-task process`

Local command: read `<workspace>/.git/argus/process.json` when the channel wrote it on
claim; otherwise callers use `GET /api/tasks/{id}/process`. One JSON line on stdout.

# 4. Constraints

- English only in specs, code, and tests.
- Reuse `spawn_reviewer`; no new review child kind.

# 5. Implementation Consequences

- `packages/core/src/argus_core/delivery_process.py`
- `apps/api/src/argus_api/tasks/delivery_process.py`
- `apps/api/src/argus_api/modeltrace/routes.py`
- `apps/api/src/argus_api/tasks/routes.py`, `views.py`, `reads.py`
- `apps/api/src/argus_api/mcp_server.py`
- `integrations/nanoclaw/argus-task.mjs`
- Tests in `packages/core/tests/test_delivery_process.py` and
  `apps/api/tests/test_task_delivery_process.py`