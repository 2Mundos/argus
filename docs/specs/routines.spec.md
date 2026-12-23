---
status: implemented
created: 2026-10-26
updated: 2026-12-23
---

# Routines

# 1. Purpose and Scope

A **routine** is recurring work on a schedule: a cron expression plus a task
template, owned by a project. When it is due, Argus creates a task from the
template; workers claim it like any other task. A routine run may report findings
that become new tasks.

Example: project `radar`, routine `error-log`, every hour: "Read the production
logs since the last run and identify live errors. For each new error, propose a
task." The run reads the logs, and Argus files one task per new error,
deduplicated across runs.

Readable by any valid token. Managed by orchestrators and admins.

# 2. Non-Goals

- No separate scheduler service, queue or cron daemon: one in-process loop
  ([single node](single-node.spec.md) 3.1).
- No sub-minute schedules and no precise timing: a run starts within one loop tick
  of its due time.
- No backfill: a missed window is run once, not once per missed slot.
- No new way to execute work. A run is an ordinary task; leases, accounts, models,
  review and failure classes apply unchanged.
- No credentials in routines, only ids: a template may name project integrations
  an admin granted (3.1); the secrets stay in the store. Other access comes from the
  pool that has the capability (`required_capabilities`), as for any task.

# 3. Decisions Made

## 3.1 Data model

Table **`routines`**: `id`, `project` (FK), `slug` (unique per project), `title`,
`schedule` (5-field cron or `@hourly` | `@daily` | `@weekly`), `timezone` (IANA,
default `UTC`), `template` (json), `findings` (`off` | `approval` | `auto`),
`enabled`, `next_run_at`, `last_run_at`, `last_task_id`, `created_by`, timestamps.

`template` holds the task fields a creator may set today: `kind`, `title`, `spec`,
`acceptance`, `input`, `required_capabilities`, `priority`, `review`,
`deliverable`, `allow_noop` (an evidenced no-op may complete a PR deliverable,
[task deliverable](task-deliverable.spec.md) 3.4.1), `max_attempts`, `timeout_s`, `budget_usd`, difficulty and model
pins, `integrations` (project integration ids, at most 8; see below), plus the
finding intake's `dedup_window` and `max_findings` (3.3), which stay out of the
run task. A field the template leaves out takes the
[task defaults](task-defaults.spec.md) of the project at each run. It is validated with the task create rules when the routine is
saved, so a bad template fails on save, not at 3 a.m.

`integrations` is a credential grant, so only an admin may save a template that
carries it (`403 integration_admin_only`, on create and on replace; a manager may
still remove it). On save each id is checked against the routine's project as a
task's are ([integrations](integrations.spec.md) 3.6; `422 integration_invalid`).
A grant records `routine.integrations_granted {project, slug, integrations}` (ids
only). Each run is an ordinary task that selects them.

## 3.2 Scheduler

- One asyncio loop, every 30 s. In one write transaction it selects enabled
  routines with `next_run_at <= tx.now`, creates their run tasks, and sets
  `next_run_at` to the next slot after `tx.now` (so downtime gives one catch-up run).
- **Overlap**: if `last_task_id` is not terminal, the run is skipped and
  `routine.skipped {reason: previous_running}` is recorded. Runs never pile up.
- A run task has `created_by: routine:<id>`, `prompt_trust: orchestrator` (the
  template was written by a manager), `input.routine = {id, slug, run_at,
  previous_run_at}`, and the title suffixed with the run time.
- Events: `routine.created`, `routine.updated`, `routine.run {task_id}`,
  `routine.skipped`, `routine.disabled`.
- Global setting `routines.enabled` ([settings](settings.spec.md)), default `true`,
  pauses every routine without editing them.

## 3.3 Findings

A run reports findings in its result data:

```json
{ "findings": [ { "key": "...", "title": "...", "spec": "...", "acceptance": [...], "priority": 0 } ] }
```

- `key` is a stable fingerprint the run computes (for `error-log`: the error class
  plus the normalized top frame). Argus files a finding only if no task in the
  project with the same `(routine, key)` is non-terminal or was closed in the last
  `dedup_window` (template field, default 7 days). A repeat adds a
  `routine.finding_seen {task_id}` event to the existing task instead.
- Finding tasks are children of the run task with `input.routine_finding = {routine,
  key}`, in the routine's project.
- **Trust.** Findings come from untrusted data (log lines are attacker-controlled
  text), so finding tasks always get `prompt_trust: worker`, whatever the mode:
  - `off`: findings are stored in the run result only.
  - `approval` (default): tasks start in `awaiting_approval`, as worker children do
    today ([prompt-data isolation](prompt-data-isolation.spec.md)).
  - `auto`: tasks go straight to `ready`. Setting `auto` is admin only.
- **Promotion.** A finding task is a `response` deliverable with no capabilities, so a
  worker cannot push a fix. The human approval is the trust point: an admin answering
  the task's open `approval` decision with `approve` and `promote: "pr"` (dashboard
  "approve with PR"; `answer_decision`'s `promote`) also sets `deliverable: pr_merged`
  and `required_capabilities: ["repository:write"]` in the same action, before the
  task becomes claimable. The task completes only after the owner merges the PR: the
  worker opens it, then waits with `argus-task wait merge`; the worker never merges.
  The same transaction appends a fixed Argus delivery rule to the task's spec (after
  the finding text): commit, run the gates, deliver, watch exact-head CI
  (`argus-task wait ci`), fix failing checks and actionable review findings on the same
  PR, and only then wait for the merge. A PR opening alone never completes the task. Plain `approve` ("approve as investigation") keeps today's
  behaviour, which stays the default. Nothing a run writes can request it: the entry
  fields in the next list are ignored beyond those five, `auto` tasks never go through
  an approval and are never promoted, and the answer is refused (`403` for a
  non-admin, `422 promote_not_finding` for a task not filed by intake or no longer
  awaiting approval, `422 deliverable_repository` for a project with no repository,
  `422 promote_not_approval` on any other decision or choice). The change is recorded
  as `task.promoted {decision_id, decided_by, deliverable, required_capabilities}`
  by the decider. Intake marks the decision `payload.promote = ["pr"]` when the
  project has a repository, so the UI offers the choice only where it can succeed.
- At most `max_findings` per run (template field, default 10); the rest are counted
  in `routine.findings_truncated`.
- **Worker contract.** The native prompt states this contract for every task whose
  `input.routine` is set: the findings travel in the `data` object of the one JSON
  object that ends the final reply (`{"summary", "checklist", "data": {"findings":
  [...]}}`), beside a no-op's marker when the run changed nothing
  ([task deliverable](task-deliverable.spec.md) 3.4.1). `data.findings` is always
  present (an empty list when there is nothing to report), and the entry fields,
  `max_findings` and the dedup rule are stated. Findings only in the summary or in an
  attached file are not filed. A reply whose JSON is broken reports no `data`
  ([native worker](native-worker.spec.md) 3.10): its text is the summary, a PR
  deliverable is refused with the expected form, and any other run records
  `routine.findings_missing`.

As shipped (migration `0063_routine_findings.sql` indexes the `(routine, key)`
lookup on `tasks.input`):

- Intake runs in the transaction that moves a run task to `succeeded` (after its
  review, if it has one), with the routine's current mode; a failed or cancelled
  run, an `off` routine or a deleted routine files nothing.
- Template fields `max_findings` (integer, 1..100, default 10) and `dedup_window`
  (integer seconds, 60..31536000, default 604800 = 7 days; booleans and strings are
  refused) are validated on save, returned as saved, and never reach a task body.
- Each entry takes `key` (1..200 characters), `title`, `spec`, `acceptance`
  (strings) and `priority` (integer, -1000..1000) and nothing else: other fields
  (`project`, `prompt_trust`, `kind`, `input`, ...) are ignored. The child is a
  `generic` task created by `system` with `parent_id` the run, the routine's
  project and `input = {routine_finding: {routine, key}}`; the task create rules
  apply. Entries are taken in order; a later entry with a key already seen in the
  same result is dropped.
- An entry that is not an object, fails those rules or cannot be created is
  skipped; a run's skips are one `routine.findings_skipped {task_id, skipped:
  [{index, error}]}` on the routine (`index` null when `findings` is not a list),
  with the error location and message but not the value. A malformed result never
  fails the completion.
- A succeeded run of a routine whose mode is not `off` without `result.data.findings`
  (no `data`, no `findings`, or `null`) records `routine.findings_missing {task_id}` on
  the routine, so the Routines page and the orchestrator can see the worker did not
  follow the contract. An empty list is a report and records nothing.
- Dedup counts only finding tasks Argus created (`created_by: system`), so a task
  an agent creates with `input.routine_finding` suppresses nothing. "Closed" is the
  terminal task's last transition (`updated_at`), compared with `tx.now -
  dedup_window`. `routine.finding_seen {task_id}` is recorded on the existing task
  by `system`, with the repeating run's task id.
- Repeats and skipped entries do not use up `max_findings`. Once it is reached,
  the remaining entries (and any past the first 1000) are not examined:
  `routine.findings_truncated {task_id, count}` on the routine counts them.
- Concurrent completions are serialized by the single writer, so one key yields
  one task.

## 3.4 API, MCP, dashboard

- `GET /api/projects/{slug}/routines`, `GET /api/routines/{id}` and
  `GET /api/projects/{slug}/routines/{routine}` (by slug; with the last runs).
- `PATCH /api/projects/{slug}/routines` (admin) changes named template fields of
  several routines at once, all or none
  ([MCP operations](mcp-operations.spec.md) 3.2f).
- `PUT /api/projects/{slug}/routines/{routine}` creates or replaces; `PATCH` for
  `enabled`; `DELETE` removes the routine (its run tasks stay).
- `POST /api/routines/{id}/run` runs it now, still subject to the overlap rule.
- `GET` responses include `next_run_at` and the next three slots, so an operator
  can check a cron expression before it fires.
- MCP: `list_routines`, `get_routine`, `upsert_routine`, `set_routine_enabled`,
  `run_routine`, over the same routes.
- Dashboard: a Routines section per project, listing schedule, next run, last run
  with its task state, findings filed, and enable/run-now actions.

The table (3.1), the scheduler (3.2), run now, finding intake (3.3), the
failure rule (3.5) and the management routes and MCP tools above ship (migrations
`0062_routines.sql`, `0063_routine_findings.sql`), and so does the dashboard
Routines page (`#routines`, per project; "findings filed" reads the last run's `findings_filed`
count from `GET /routines/{id}`, and *unknown* only when the run's count is absent). As shipped: a worker
reads routines only in projects where it holds a lease, like other project reads;
only an admin may set `findings: auto`, replace an `auto` routine or re-enable one,
while managers may disable or delete it; the body's `project`/`slug`, if given,
must match the path; a template's title defaults to the routine's; `next_run_at` is
null while disabled, but the three-slot preview is always computed; `DELETE`
records `routine.deleted`. For runs:

- `run_at` is `tx.now` of the transaction that starts the run; the title suffix is
  that time on the routine's clock, `(YYYY-MM-DD HH:MM <timezone>)`, with the
  title cut to fit 200 characters. `routine.run` and `routine.skipped` carry
  `trigger` (`schedule` | `manual`); a skip also carries `previous_task_id`.
- A scheduled skip still moves `next_run_at` to the next slot. A template that no
  longer passes the create rules at run time (a removed kind) is skipped with
  `routine.skipped {reason: create_failed, error}`, without holding back other
  routines.
- `POST /api/routines/{id}/run` (managers; `run_routine` over MCP) answers `200
  {routine_id, task_id, skipped: null}` when it creates a run, and `200
  {routine_id, task_id: null, skipped: previous_running}` when the overlap rule
  skips it (the skip is recorded too). It works on a disabled routine and while
  `routines.enabled` is off, never changes `next_run_at`, and is `404` for an
  unknown routine and `422` for a template that no longer validates.
- While `routines.enabled` is off the scheduler touches nothing, so turning it on
  gives each due routine one catch-up run.

## 3.5 Failure

A failed run is a failed task, retried by the normal rules. After 3 consecutive
failed runs the routine is disabled with `routine.disabled {reason:
consecutive_failures}` and appears in the inbox.

As shipped: the check runs in the transaction that moves a run task to `failed`.
It counts the routine's latest 3 run tasks created since the routine was last
saved or re-enabled, so a success, an edit or a re-enable starts the count afresh;
a cancelled run breaks the streak. Disabling records `routine.disabled {reason:
consecutive_failures, task_ids}` as `system` and opens a human `policy` decision on
the routine (inbox group `routine:<project>`). Approving it re-enables the routine;
rejecting leaves it disabled; enabling, saving with `enabled: true` or deleting the
routine cancels the open question.

# 4. Open Questions

- "Some orchestrator will pick": phase 1 lets any worker with the capabilities
  claim a run. Should a routine be able to require an orchestrator-role agent
  instead (for runs that plan rather than do)?
- Is a 7-day dedup window right for errors, or should a recurring error after a fix
  reopen (a regression) rather than be suppressed?
- Cron parsing: a small dependency (`croniter`) or a minimal in-repo parser for the
  five fields and the three aliases.
- Should a run see the previous run's result (for "since last run" cursors), or is
  `previous_run_at` enough?

# 5. Constraints

- All writes through `Database.write()`; due-time checks and `next_run_at` use
  `tx.now`; no network call inside the transaction.
- The scheduler only creates tasks; it never reads logs or calls providers itself.
- Task creation by routines counts toward no agent's hourly cap, but each run is
  bounded by `max_findings`, and overlap prevents concurrent runs.

# 6. Implementation Consequences

- Migration `NNNN_routines.sql`: `routines` table and an index on
  `(enabled, next_run_at)`; a unique index on finding tasks' `(routine, key)` lookup
  path (or a small `routine_findings` table).
- `routines` module: validation, slot computation, the loop started from
  `main.py` next to the other loops, finding intake on task completion.
- REST routes, MCP tools, the dashboard section.
- [Worker lifecycle](worker-lifecycle.spec.md) gains `routine:<id>` as a
  `created_by` value; [settings](settings.spec.md) gains `routines.enabled`.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_routines_api.py apps/api/tests/test_routine_runs.py apps/api/tests/test_routine_schedule.py apps/api/tests/test_routine_findings.py`
  - `pnpm --filter @argus/dashboard test` runs the dashboard suite, including `apps/dashboard/src/views/Routines.test.tsx`.
- Verified: unit and fake-API level (schedule, run creation, findings, REST routes) against an in-memory database; the dashboard section under vitest with a mocked API.
- Not verified: routines firing on a long-running node over real time, runs executed by real harness CLIs or real inference, the dashboard in a real browser, and any production node.
