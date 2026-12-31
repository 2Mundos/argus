---
status: implemented
created: 2026-11-29
updated: 2026-12-31
---

# Task delivery process

# 1. Purpose and Scope

A code task moves through a branch, a pull request, CI, independent code review, the
forge's agentic review, a merge and acceptance. Which of those apply depends on the
[deliverable](task-deliverable.spec.md), on [settings](settings.spec.md) at three
layers and on the task's own input. Workers, the inbox and the dashboard each
re-derived that combination, and each could get it wrong differently.

This spec adds one authoritative, persisted **delivery process** per task: the
effective policy with the source and revision of every field, every step in delivery
order with its status and the reason it is skipped, waiting or blocked, the evidence
each step rests on, the current step and a typed next action.

In scope: core resolution and step rules (`argus_core.delivery_process`), the
`tasks.delivery_process` column, `GET /api/tasks/{id}/process`, MCP
`get_task_process`, the projection on task reads, the dashboard badge, and the audit
event for a changed policy revision.

# 2. Non-Goals

- Driving finalization from the projection. The completion gate and `argus-task` keep
  their own checks; they, the merge gate and the task view read the stored forge facts,
  but the projection still decides no transition.
- Spawning reviewers or completing a worker attempt.
- New progress kinds. `next_action.progress_kind` uses only the existing
  `ProgressKind` values.
- Forge writes. The refresh reads the forge through `delivery_of`, never inside the
  write transaction.

# 3. Decisions Made

## 3.1 Storage

Migration `0097_task_delivery_process.sql` adds `tasks.delivery_process`, a JSON
document matching `DeliveryProcess`, or `NULL` when never refreshed. A stored document
that no longer validates reads as `NULL`. A refresh does not bump `updated_at`: it is
not an edit of the task.

Migration `0100_task_delivery_forge.sql` adds `tasks.delivery_forge`, the last forge
read (`Delivery`) behind the stored projection, or `NULL` when never refreshed. A
refresh that read the forge writes both columns; one that did not (a transition) keeps
the stored forge read. A stored value that no longer validates reads as `NULL`.

## 3.2 Precedence

`resolve_field` in `argus_core.delivery_process` is the only place that orders layers:
**task > project > global > default**. A layer is set when present, even with a falsy
value; the default layer is always present. `settings_svc._setting` resolves stored
settings through it, so settings reads and the projection cannot disagree.

## 3.3 Effective policy

Each field is an `EffectivePolicyField`: `value`, `source`, `revision` (SHA-256 of the
canonical JSON value) and `shadowed` (weaker layers that were set). `policy.revision`
hashes every field's name, source and revision, so moving a value to another layer
changes it.

| Field | Layers |
| --- | --- |
| `deliverable` | the task's value; `task` when the creator sent it, else the layer of `task_default_deliverable` named in `task.created` |
| `independent_review` | `review.independent`; a `code_review` task has a task layer `mode: off` |
| `review_policy` | `review.policy` |
| `forge_review` | `review.forge_agentic` |
| `ci` | default `true` (the ladder requires green checks) |
| `acceptance` | `review.acceptance` |
| `auto_merge` | `delivery.auto_merge` |
| `merge` | default `false`; `delivery.auto_merge` layers only for `pr_merged`; a task layer `false` for an owner's `deny_merge`, else `true` for `allow_merge` |
| `before_pr` | `review.before_pr` |

`merge` agrees with `readiness.decide_merge(...).authorized` for every combination;
worker-trust input is never authority (task deliverable 3.3.1).

When `policy.revision` differs from the stored one, the refresh records
`task.delivery_process_revised` with `from`, `to` and the changed fields with their
source and revision.

## 3.4 Steps

Every task lists eight steps: `completion`, `branch`, `pr_open`, `ci`,
`code_review`, `forge_review`, `merge`, `acceptance`; a ninth, `artifact_published`,
joins a `response` task only in the case below. A step is required or
`skipped`, and a skipped step names why: `deliverable_<d>_needs_no_<step>`,
`deliverable_<d>_has_no_review_gate`, or `<field>_off_by_<source>` for a policy that
turned it off. Independent code review, forge agentic review, CI and acceptance stay
separate steps.

| Deliverable | Required ladder steps |
| --- | --- |
| response, knowledge, artifact, subtasks | none |
| `branch` | branch |
| `pr_open` | branch, pr_open |
| `pr_green` | branch, pr_open, ci |
| `pr_merged` | branch, pr_open, ci, merge |

`code_review` and `forge_review` apply only to `pr_green` and `pr_merged`, each when its
policy is on. `completion` is always required; `acceptance` when `review.acceptance`
is on.

**`artifact_published`.** A `response` ladder is only `completion`, so a worker that
sends a diff as an artifact would end `succeeded` with nothing publishing it. When the
completing attempt uploaded a publishable artifact (the one predicate
`argus_core.delivery_process.is_publishable`: a name ending `.patch`; a future
`role=patch` joins it there), the projection gains a required `artifact_published`
step right after `completion`, and the completion holds the task in `in_review` with an
open review decision, whatever `review.acceptance` says, instead of `succeeded`.
Only a `response` deliverable and only an artifact of the current attempt turn it on;
every other deliverable, and a `response` without such an artifact, keeps today's
projection byte for byte (no ninth step, the `deliverable_response_needs_no_*` skips).

The step is `pending` with reason `artifact_not_published:<name>` until a PR is bound
to the task (`reconcile_task_pr` or a reported PR); it is `done` (`pr_bound`) once an
open or merged PR is bound and `pending` again (`bound_pr_closed:<name>`) if that PR
closed unmerged. Its evidence lists an `artifact` ref (artifact id; state
`sha256:<hex>`, the bytes that must be published) and, once bound, the `pr` ref. The next
action is `publish_artifact`, actor `owner`, with `artifact_id` in its args. The gate
only reads the attempt's artifacts and the projection: it never pushes, opens or
merges a PR and uses no credential.

Order: with `before_pr` and independent review required, the branch is reviewed before
Argus opens the PR (branch, completion, code_review, pr_open, ci, forge_review, merge,
acceptance). A self-merging task (merge authorized, no independent review) merges
before it completes. Otherwise: branch, pr_open, ci, completion, code_review,
forge_review, merge, acceptance.

A `pr_merged` completion under independent review never demands the merge first: an
open PR with green checks completes into `in_review` (task deliverable spec 3.4), the
reviewer approves the exact head, and the merge follows through the per-attempt grant
(pre-merge independent review spec 3.6). That holds with `review.acceptance` on too: a
parent with no manual review asked and a merge grant waits `awaiting_forge` after the
approval and is requeued for the merge, and acceptance, which needs the merged PR,
comes after it. Without a merge grant the regular acceptance decision opens instead.
A red, unmergeable, closed or moved head, or one without an approved exact head,
neither completes into a merge nor receives the grant.

Statuses: `done`, `waived` (an operator waiver), `pending`, `waiting`, `failed`,
`blocked`, `unknown`, `skipped`. Only `done` and `waived` satisfy a required step.
`skipped` never does: checks whose combined state is `skipped` block the CI step with
`ci_skipped_is_not_success`.

## 3.5 Evidence and failing closed

Each step carries `EvidenceRef`s (`kind`, `ref`, `head_sha`, `state`, `observed_at`,
`stale`). Unread evidence is `unknown`, never success: no forge read (`ci_unread`), a
task-reported PR the forge did not confirm (`pr_unread`), a branch never observed
(`branch_unread`), forge reviews not read (`forge_review_unread`), a review child that
ended without a verdict (`review_verdict_unknown`). A failed forge read is unread.

The current head is the forge PR head, else the task-reported head. An approval, a
change request, checks or forge reviews recorded for any other head are `stale`: the
approval becomes `pending` and the checks and forge review `unknown`, all with
`head_moved`, and the step is listed in `invalidated`. A merged PR satisfies CI.

## 3.6 Current step and next action

`current_step` is the first required step that is not satisfied. `next_action` has
`action`, `actor` (`worker`, `argus`, `reviewer`, `owner`, `none`), `step`, `reason`,
`progress_kind` and `args` (`task_id`, `pr`, `head_sha`, `child_id`).

| Current step and status | Action | Actor | Progress kind |
| --- | --- | --- | --- |
| terminal task, or nothing left | `none` | none | |
| task blocked | `resolve_block` | owner | |
| any `unknown` | `read_evidence` | argus | |
| branch pending | `push_branch` | worker | `commit_created` |
| pr_open pending | `open_pr` | worker | `pr_opened` |
| pr_open waiting (held for review) | `wait_pr` | argus | |
| ci waiting | `wait_ci` | worker | `ci_running` |
| ci failed or blocked | `fix_ci` | worker | `ci_failed` |
| completion pending | `send_complete` | worker | |
| code_review pending | `send_complete` while claimed, else `wait_review` | worker, argus | |
| code_review waiting | `wait_review` | reviewer | |
| code_review failed | `address_review` | worker | |
| forge_review waiting | `wait_forge_review` | reviewer | |
| merge pending (authorized) | `merge` | worker | |
| merge waiting (not authorized or denied) | `request_merge` | owner | |
| acceptance waiting | `wait_acceptance` | owner | |
| artifact_published pending | `publish_artifact` | owner | |

## 3.7 Reads

The projection is refreshed on every task state transition (reusing the stored forge
read, no forge call) and on the forge events Argus ingests: a PR bound to the task, a
review settling, reconciliation and the claim (forge read outside the write
transaction). `GET /api/tasks/{id}/process` and task reads return the stored
projection; only a task never refreshed is read from the forge and refreshed on first
read. A never-refreshed task has no stored forge facts, so it never reads as `merged`.
The merge gate (`decide_merge`, `pr_gate`), merge resume, the task view and the
completion gate read the stored forge facts, not a snapshot of their own. A completion
that needs the forge's word (`pr_binding.completion_refresh`) reads it outside the write
(a PR `find_pr` bound is stored from that read), refreshes both columns, and
`read_gate`, `check_complete` and `completion_forge_read` then read the stored document;
a read that shows no PR of the task clears the stored forge facts. Task reads include the stored `delivery_process`. MCP `get_task_process`
calls the route. The claim refreshes the projection (forge read outside the write
transaction) and returns it as `delivery_process`.

## 3.8 One worker-facing contract

The projection is rendered as the same lines everywhere (`processLines` in
`packages/worker-tools/argus-task.mjs`, `apps/worker/src/argus_worker/delivery.py` and
`apps/dashboard/src/deliveryProcess.ts`):
every step as `required, <status>`, `(current)` or `skipped: <reason>`, then
`Next action: <action> (<actor>) ...`.

- The task prompt prints them after the deliverable line, from the claim.
- `argus-task --help` prints them for the attempt, and `argus-task process` prints the
  projection and its next action as JSON, so a worker finds the next required action
  from the help alone. The projection is the stored one: the worker passes the claim's
  copy in `ARGUS_DELIVERY_PROCESS` and rewrites the current stored document (read from
  `GET /api/tasks/{id}/process`) to `argus-task-process.json` in the bridge directory on
  every heartbeat; the helper prefers that file to the claim copy and never re-derives
  the process from its own forge reads (`wait`, `merge` and `deliver` still call the
  forge to act).
- Task detail shows them in a Delivery process panel beside the next-action badge. A
  step or retry never adds a board card; iterations stay in the original task.
- `COMPLETE` is the worker's handoff, never the end of delivery: with independent review
  required it hands the exact head to review before the merge, and the task is accepted
  only once the forge shows the deliverable. The prompt says so instead of forbidding
  `COMPLETE` before the merge.
- The dashboard and the worker tests read
  `packages/worker-tools/fixtures/delivery-process/` so the renderings cannot drift.

## 3.9 A run that ends without COMPLETE

A clean model exit, final prose or a `pr_opened` milestone is not completion. When
the worker surface reports that a run ended without `COMPLETE`
(`POST /api/tasks/{id}/run-ended` with the attempt, lease holder only), the server
decides from structured facts, never from worker prose:

- The identity: the newest PR artifact names the PR, its head or else the newest
  `commit_created` head names the commit. Without both the run is `no_pr_identity`,
  whatever the forge shows.
- The forge is read outside the write: the task's own PR on the project repository
  (`delivery_of`); a failed or older-than-120 s read is unread, never a pass. The
  PR and head it shows must equal the identity.
- The projection must be at a step that only waits or reports (`send_complete`,
  `wait_ci`, `wait_review`, `read_evidence`) with a required code review still open.

When all hold, the task moves `claimed -> in_review` (`task.handoff`, actor
`system:delivery-handoff`). No worker result is written; this is a server transition,
not a `COMPLETE`. The ordinary independent reviewer is spawned on that exact head, and
after its approval the existing merge resume (pre-merge independent review spec 3.6)
requeues the worker that holds the scoped merge authorization, through CI, forge
review and owner-merge waits. Missing, revoked or denied (`deny_merge`) authorization
blocks once with `merge_not_authorized`; nothing merges.

Otherwise the run is refused with exactly one reason, recorded as
`task.handoff_refused` and returned: `review_off`, `forge_unread`, `no_pr_identity`,
`wrong_pr`, `head_moved`, `pr_not_open`, `review_not_pending`, `checks_failed` or
`not_handoff_step`. The task stays claimed and its run ends the way it does today.

The worker posts `run-ended` when it confirms that the attempt's session
container exited without a reply, before it reports `session_lost`. When the server
hands the task off, the worker ends the attempt without a fail; a refusal, an
older server or an error falls through to the fail report.
Leases, heartbeats and activity renewal are unchanged.

The merge gate (`pr_gate`) counts a required check that was skipped as
`ci_required_skipped`, never as success.

## 3.10 Durable dispatch

A worker `complete` and an independent-review approval enqueue a row in
`task_delivery_dispatches` (migration `0098`), keyed by the SHA-256 of task, attempt,
process revision, action, PR and full head. The primary key makes a duplicate, concurrent
or replayed enqueue a no-op. A background loop and
`POST /api/tasks/{id}/reconcile-delivery-handoff` read the forge outside the write
transaction, then execute pending rows: a review handoff spawns one reviewer, a merge
dispatch requeues the worker, or asks the [merge queue](merge-queue.spec.md) where it lands
(3.8 there), only when the approved head equals the live head and the forge gates pass. A head or PR that no longer matches closes the row `failed` and opens
one assistance decision (late and out-of-order events never act on a stale head).
An error counts a try; after `MAX_TRIES` (3) the row closes `failed` and one assistance
decision opens, with no model retry. This path never calls the forge to merge.

`delivery_dispatch.dispatch_merge` is the only place that decides the merge after an
approval (authorization, `pr_merged` gate, one attempt per approval, refusal reasons and
audit events); `settle_after_approval` is the entry that settles an approved parent
from a forge read. `review_settle` and the dispatch row both call them, and
`merge_resume` only records the resume and blocker events. A second caller for the same
approval finds the attempt already earned and does nothing, except that a merge queue that
lands may still be asked after it ([merge queue](merge-queue.spec.md) 3.8).

# 4. Open Questions

None.

# 5. Constraints

- One precedence function; no copy of the layer order elsewhere.
- No forge read inside a write transaction.

# 6. Implementation Consequences

- `packages/core/src/argus_core/delivery_process.py`, `delivery_handoff.py`, `tasks.py`
- `apps/api/src/argus_api/tasks/delivery_process.py`, `delivery_handoff.py`,
  `readiness.py`, `routes.py`, `reads.py`
- `apps/api/src/argus_api/settings/service.py`
- `apps/api/src/argus_api/mcp_server.py`
- `apps/api/src/argus_api/db/migrations/0097_task_delivery_process.sql`
- `apps/api/src/argus_api/db/migrations/0100_task_delivery_forge.sql`,
  `tasks/transitions.py`, `tasks/views.py`, `tasks/merge_resume.py`,
  `tasks/review_settle.py`, `tasks/pr_binding.py`, `tasks/independent_review/`
- `apps/api/src/argus_api/db/migrations/0098_task_delivery_dispatch.sql`, `tasks/delivery_dispatch.py`, `argus_core/delivery_dispatch.py`
- `apps/dashboard/src/views/TaskDetail.tsx`, `apps/dashboard/src/deliveryProcess.ts`
- `packages/worker-tools/argus-task.mjs`, `apps/worker/src/argus_worker/delivery.py`, `apps/worker/src/argus_worker/loop.py`
- Tests: `packages/core/tests/test_delivery_process.py`,
  `apps/api/tests/test_task_delivery_process.py`, `apps/api/tests/test_task_delivery.py`,
  `packages/core/tests/test_delivery_handoff.py`, `apps/api/tests/test_delivery_handoff.py`,
  `packages/core/tests/test_delivery_dispatch.py`, `apps/api/tests/test_delivery_dispatch.py`,
  `apps/api/tests/test_delivery_ladder.py`,
  `apps/api/tests/test_delivery_projection_refresh.py`

## Verification boundary

- Verified by tests: precedence, step and status rules, fail-closed reads and
  head-moved invalidation in core tables; layers, merge parity with
  `decide_merge`, persistence and the revision event against SQLite with a fake
  forge; the run-end handoff end to end (worker API, review, approval, merge resume,
  forge merge) and its refusals and merge blockers against a stateful fake forge;
  `test_delivery_ladder.py` keeps the whole contract honest offline: the persisted
  step at each stage for `pr_open`, `pr_green` and `pr_merged`, auto-merge on and off,
  review required and skipped, fail-closed negatives, late and cross-attempt
  completion, a crash between dispatch and ack, and bounded recovery.
- Not verified: a live forge read, and workers acting on `next_action`.
