---
status: implemented
created: 2026-10-14
updated: 2026-12-25
---

# Worker Lifecycle and Task Coordination Spec

Finalized from the 2026-10-14 draft (removed; in git history).
Everything here operates within the [lightweight single-node](single-node.spec.md)
principle.

# 1. Purpose and Scope

Define how Argus coordinates a fleet of agents:

- **Tasks**: what a unit of work is, its states, and how a worker claims, runs,
  and finishes one with only its current lease holder authorized to update it.
- **Agents**: how a worker or orchestrator registers, proves it is alive, and is
  declared lost.
- **Instances**: how Argus starts and stops the containers agents run in, at the
  request of the orchestrator or a human.
- **Accounts**: how agents share a pool of provider accounts and fall back when
  one is exhausted.
- **Decisions, results, and outputs**: human-in-the-loop gates, task kinds, and
  where progress, logs, and artifacts live.

Actors:

| Actor | Does |
| --- | --- |
| Orchestrator agent | Breaks goals into tasks, sets fleet size, reviews results. |
| Worker agent | Claims tasks it can do, works on them, reports results. |
| Human (dashboard) | Watches everything; answers decisions; can create/cancel tasks, scale pools, kill instances. |
| Argus | Holds the state, enforces the rules below, runs the reconciler and reaper. |
| Native worker (execution/delivery plane) | Dispatches implementation agents, maintains the task's isolated checkout and branch, runs project gates, commits, creates/updates its PR, monitors CI on the exact head, fixes findings, and returns structured completion to Argus. |

Argus is the control plane: it owns task creation/coordination, assignment and
leases, task states/progress/results, retry/cancel/block/unblock, and worker
and pool lifecycle/health. It may display or retain worker-reported delivery
metadata, but is not the central repository or PR operator. These boundaries do
not alter the task/lease semantics below. A task-result `review` gate and the
PR's own CI/review are distinct; neither implies the other. PR status must be
tied to the exact reported head SHA. Merge remains with a human or existing
repository policy unless a task or pinned delivery policy explicitly authorizes
it; Argus grants no automatic merge authority. When authorized, the delivery
worker may merge under the preconditions injected into the task prompt
(required checks green on the exact head, P1–P3 findings resolved, no
force_merge or bypass); merge does not authorize manual Production operations.

# 2. Non-Goals

- Argus does not run agent logic, prompt models, or judge result quality. It
  stores state and enforces transitions; agents do the thinking.
- No general workflow engine (no loops, conditionals, timers in the task graph).
  Dependencies between tasks are the only control flow.
- No push-based dispatch. Workers pull; Argus never sends work into a container.
- No multi-tenancy in v1. One Argus deployment serves one fleet.
- No cross-host scheduling cleverness in v1 (bin-packing, affinity). One
  target per pool.
- No spend enforcement in v1. Usage is recorded (3.9), not capped.
- No log aggregation or search stack (see single-node 3.4).

# 3. Decisions Made

## 3.1 Data model

SQLite is the only store (single-node 3.2). JSON columns hold lists and
documents.

- **`pools`** — a named group of interchangeable workers: `name`, `target`,
  `runtime`, `image`, `capabilities` (json), `agents_per_instance`,
  `desired_replicas`, `max_replicas`, `config` (json: env, resources).
- **`instances`** — one container: `id`, `pool`, `provider_ref`, `state`,
  `created_at`, `terminated_at`, `exit_reason`.
- **`agents`** — one registered agent identity: `id`, `role`
  (`orchestrator` | `worker`), `instance_id` (nullable: an orchestrator may run
  outside Argus), `name`, `capabilities` (json), `state`, `last_heartbeat_at`,
  `ended_at`, `end_reason`.
- **`tasks`** — `id`, `parent_id`, `kind`, `title`, `spec` (Markdown),
  `acceptance` (json list), `input` (json), `required_capabilities` (json),
  `priority`, `state`, `requires_approval`, `review` (`none` | `human` |
  `orchestrator`), `prompt_trust` (`orchestrator` | `worker`, immutable at
  create; see [prompt-data isolation](prompt-data-isolation.spec.md)),
  `assignee_agent_id`, `lease_expires_at`, `lease_ttl_s`,
  `attempt`, `failures`, `max_attempts`, `result` (json), `error`,
  `block_reason`, `created_by` (an actor, or `routine:<id>` for a
  [routine](routines.spec.md) run), timestamps. A database `CHECK` enforces that an
  assignee and lease exist exactly while the task is `claimed`.
- **`task_deps`** — `(task_id, depends_on_id)`.
- **`task_kinds`** — 3.11.
- **`accounts`**, **`account_leases`** — 3.9.
- **`decisions`** — 3.10.
- **`tokens`** — hashed bearer tokens with scope, agent, and revocation time.
- **`events`** — `id` (integer primary key), `at`, `actor`, `subject_type`,
  `subject_id`, `kind`, `data` (json). Every state transition writes one row in
  the same transaction. The dashboard timeline, SSE resume, and audit trail are
  this table.

Large outputs are never stored in `result`; it holds artifact references (3.12).

## 3.2 Task state machine

```
                approve                 deps done           claim
 awaiting_approval ───▶ pending ─────────────▶ ready ─────────────▶ claimed
                          │                     ▲                   │
                          │                     │ lease expired /   │ complete
                          │                     │ fail, failures<max│
                          │                     │ release (operator)│
                          │                     ├───────────────────┤──▶ succeeded (review: none)
                          │                     │ review rejected   │──▶ in_review ──▶ succeeded
                          │                     └────── in_review ◀─┘
                          │                     ▲
                          │                     │ unblocked
                          │                  blocked ◀── needs input / awaiting quota
                          │
                          │   fail / expire (failures = max) ──▶ failed
                          └── cancel (any non-terminal state) ──▶ cancelled
```

- A task created with `requires_approval` starts in `awaiting_approval` and
  opens a decision (3.10); approval moves it on as if just created.
- A task with no unfinished dependencies enters `ready` directly.
- A [task draft](task-drafts.spec.md) is not a task and has no state here: it
  enters this machine only when published, with its complete definition and
  dependencies, in one transaction.
- When a task `succeeded`, dependents whose dependencies are all done move to
  `ready` in the same transaction.
- If a dependency ends `failed` or `cancelled`, dependents stay `pending` and an
  event is raised for the orchestrator to decide (cancel, replace, or retry).
  Argus does not cascade cancellation on its own. Such a task shows in the inbox,
  and an orchestrator may replace a waiting task's dependencies
  ([task dependencies](task-dependencies.spec.md)).
- `blocked` means the worker needs something it cannot get (an answer, an
  account, credentials). The lease is released; the task returns to `ready`
  when unblocked.
- **The reason is shown in the task detail.** A `blocked` task's `block_reason`
  is rendered in the task detail facts as the same sentence the inbox blocked
  card shows (the `BLOCK_COPY` mapping of the dashboard; an unknown reason shows
  as-is). A task with no `block_reason` shows no reason line. The sentence is
  display only: it changes no state, no attempt, and no field, and the reason is
  read through the same task read as every other fact.
- With `review` set, completion moves the task to `in_review` and opens a
  decision. Acceptance moves it to `succeeded`; rejection returns it to `ready`
  with the reviewer's notes appended to `spec`, without counting a failed
  attempt toward `max_attempts`.
- When [independent code review](settings.spec.md) 3.5 is on for the project and
  the task delivers code (a PR or commit), completion instead moves the task to
  `in_review` without opening a human/orchestrator decision yet and creates a
  child `code_review` task pinned to a non-author model. An `approve` verdict
  then opens the task's own `review` decision if it has one (or checklist items
  remain), else `succeeded`; `request_changes` returns the parent to `ready`
  with findings under **Review findings**, without counting a failure. After
  `max_rounds` of `request_changes`, a human `review` decision is opened. A
  missing eligible reviewer leaves the task `in_review` with
  `block_reason: no_independent_reviewer` (visible in the inbox) and an open
  `review` decision for a human; an `in_review` task always has that decision or an
  active reviewer child (settings 3.5). A reviewer child
  that ends `failed` or `cancelled` without a verdict is replaced by a new child on
  the next alternative, up to `max_reviewer_failures`; past that, or with no
  alternative left, the task stays `in_review` with `block_reason: review_failed`
  and one human `review` decision: retry the reviewer, approve without
  independent review (audited), or cancel.
- Two counters, deliberately separate: `attempt` is bumped on every claim and
  never decreases, because it fences stale writers (3.3); `failures` counts only
  `fail` and lease expiry, and is what `max_attempts` limits. A task whose
  `failures + 1` reaches `max_attempts` on a failure goes to `failed`. Review
  rejections, unblocks and operator releases (3.3) lead to new claims (new
  `attempt`) without touching `failures`.
- Terminal states: `succeeded`, `failed`, `cancelled`. Operators may archive them
  out of lists and totals ([task archive](task-archive.spec.md)).
- `POST /tasks/{id}/retry` (manager scope) is the one way out of `failed`, for
  when the environment changed and the work did not (provider quota, a
  credential, a missing binary). It is deliberately not a `transition` action:
  workers can never trigger it. Any other state answers 409 `task_not_failed`
  (`task is claimed, not failed`). It resets `attempt` and `failures` to 0 (the
  latter is what `max_attempts` limits), clears `error`, the assignee, lease,
  deadline and progress, keeps `max_attempts`, and returns the task to `ready`.
  Optional field overrides (route, difficulty, deliverable, priority, budget) are
  applied in the same transaction ([task edit](task-edit.spec.md) 3.11).
  Each retry is an explicit operator act and writes `task.retried` with the
  actor, the `previous_attempts` it discarded (which may exceed `max_attempts`)
  and the previous error, truncated to 500 characters.
- The transition table is one pure function, `argus_core.tasks.transition`,
  tested over every (state, action) pair.

## 3.3 Claiming: leases, not locks

- `POST /tasks/claim` with the worker's capabilities. In one write transaction,
  Argus selects the highest priority, oldest `ready` task whose
  `required_capabilities ⊆ agent.capabilities`, sets `claimed` and the assignee,
  increments `attempt` (initially zero), and sets the lease deadline to the
  current Argus time plus `lease_ttl`.
- **Readiness before the lease.** A `ready` task whose capabilities no live
  `active` worker declares (one worker must declare all of them; a pool that
  could launch such a worker, or a free scale slot, does not count) stays `ready`
  and is not claimable. Its progress note says why (`no compatible worker: no
  live worker declares docker`) and one `task.incompatible` event records each
  distinct reason; no attempt, failure or lease is spent, and the note clears
  when a compatible worker is live. A task whose project runtime is not ready on
  the claiming host is deferred the same way ([project runtime 3.5](project-runtime.spec.md)).
- The claimed task comes with `knowledge_refs`: pinned and best-matching
  knowledge pages ([knowledge](knowledge.spec.md) 3.4).
- Claim long-polls (up to 30 s) when nothing is ready, so idle workers do not
  hammer the API. Waiters are woken by the in-process event bus
  (single-node 3.3).
- Every worker mutation of a claimed task, including completion, failure,
  blocking, progress, subtask creation, and lease renewal, carries
  `(task_id, attempt)`. In the same transaction as the write, Argus checks that
  the authenticated agent is active (`busy` or `draining`), the task is
  `claimed`, its assignee matches that agent, its attempt matches, and
  `lease_expires_at` is strictly later than the current Argus time. A failed
  ownership check returns `409` without changing the task, even if the reaper
  has not processed expiry yet. Revoked credentials return `401`.
- Claims, worker writes, heartbeats, and reaping are serialized by the single
  writer: each runs in its own `BEGIN IMMEDIATE` transaction, rechecks state
  inside it, and reads the clock **after** the transaction has begun, so time
  spent waiting for the writer can never validate a lease that expired in the
  meantime. Renewal sets the deadline to that fresh time plus `lease_ttl` and
  cannot revive an expired lease. Leaving `claimed` clears the assignee and
  deadline in the same transaction as the transition and its event.
- These rules fence writes to Argus. Execution is at least once: an expired
  worker can continue external work while a retry runs. Workers must stop work
  when renewal is rejected or the last confirmed lease expires. External
  effects need destination-enforced idempotency using a stable operation key
  across attempts, or destination-enforced fencing; Argus cannot guarantee
  exactly-once effects in another system.
- **Attempt timeout.** A lease proves the holder is alive; it does not prove it is
  making progress, and a healthy holder renews it forever. So each attempt also
  has a wall-clock deadline (`timeout_at`) set at claim from the task's
  `timeout_s`, else its kind's `default_timeout_s`, else `ARGUS_TASK_TIMEOUT_S`
  (default 6 h; 0 disables). Neither renewals nor progress notes move it. The
  reaper expires an overdue attempt exactly like a lost lease: it counts as a
  failure (retried until `max_attempts`), the assignee is cleared, and the holder's
  next write gets `409`. The expiry event carries `reason: timeout` (other
  expiries: `lease_expired`, `agent_ended`).
- **Expiry is never silent.** Every expiry also stores a structured `error` on
  the task (`lease expired at <ts> (holder <agent>)`, `attempt timed out at <ts>
  (holder <agent>)`, or `holder <agent> ended (<reason>)`) and sets
  `progress_message` to `attempt <n> ended: <reason>; <requeued|failed>`, so a
  panel never shows a frozen "working" note for a task nobody holds. The expiry
  event repeats `error`; attempts and events are append-only history and are
  never deleted by expiry.
- **A worker's own `FAIL` is never lost to a lapsed lease.** `POST
  /tasks/{id}/fail` is the only worker write accepted after the lease deadline,
  and only while the task is still `claimed` by the same agent at the same
  attempt (nobody else has claimed it, so no two agents can run it). It then
  behaves exactly like the expiry it pre-empts, but keeps the worker's text as
  `error`. Once the reaper (or another claim) moved the task on, the fail gets
  the usual `409` (`not_claimed`, `not_assignee`, `stale_attempt`). The fail
  event carries `reason` (`worker_fail` by default; the channel also sends
  `channel_error` or `provider_failure` for failures it detects itself, and
  `quota` for a provider limit with no account left and `account_unavailable` for
  a lease or apply error that is not a limit; neither counts as a failure: see
  [account selection](account-selection.spec.md)). The reason's class picks what
  happens next ([failure classes](failure-classes.spec.md) 3.2): a `transient`
  fail requeues after a backoff (`retry_at`), a `session` fail requeues at once,
  and a `worker_fail` with attempts left blocks the task as `worker_gave_up` for
  a human. A worker that finds the environment broken does not fail the task: it
  blocks it with an `env_*` reason and an optional `error` (`POST
  /tasks/{id}/block` accepts only `ENV_BLOCK_REASONS` and
  `answer_pending`, 3.10), spending no attempt, and
  a manager unblocks it once the environment is fixed. A `provider_failure`
  whose error is a refused credential (401/403, `token_expired`,
  `credential_rejected`, `auth_rejected`, not logged in) is environmental too:
  Argus blocks the task as `env_provider_auth`, spends no attempt and leaves the
  agent `active` (failure classes 3.2).
- **Operator release never burns an attempt.** `POST /tasks/{id}/release
  {reason, attempt?}` (orchestrator and admin, like cancel; workers get `403`)
  takes a claimed task off its holder and puts it back in the queue, for an
  operator who needs the worker back (a drain, a pool rolled to a new image, a
  stuck host) while the work itself is fine. `reason` is required and non-empty
  (`422` otherwise, max 500 characters). Only a `claimed` task can be released
  (`409 task_not_claimed`); an `attempt` that is not the current one is `409
  stale_attempt`, a compare-and-set guard against releasing a later claim than
  the one the operator looked at. In one write transaction (the 3.3 rules: begin,
  then read the clock, then recheck):
  - the task goes `claimed → ready` with assignee, lease and attempt deadline
    cleared. A claimed task had its dependencies and approval behind it, and they
    cannot change while it is claimed, so it is ready at once;
  - `attempt` keeps its value (it only ever grows: it is the fencing token, and
    the next claim is `attempt + 1`); `failures` is untouched, so the released
    attempt never counts toward `max_attempts`. A task on its last attempt that is
    released and claimed again still has that last attempt;
  - `error` is cleared (nothing failed), `progress_message` becomes `attempt <n>
    released: <reason>; requeued`, and the attempt's row in `task_attempts` gets
    `outcome: released` and `outcome_reason` (migration 0031; the only outcome a
    row records, other endings are in the events);
  - event `task.released` with `from`, `to`, `attempt`, `reason` and
    `previous_holder`; the actor is the caller. It is not `task.fail` or
    `task.expire`, so fleet health does not count it as a failure. Claim waiters
    wake as for any task that becomes ready;
  - the previous holder's account leases end (`release_reason: task_released`)
    unless it still holds another claimed task. Every credential-bearing account
    call (lease, exhausted, credential rotation) needs the live claim
    ([account selection](account-selection.spec.md)), so the released
    `(task_id, attempt)` can no longer lease, rotate or report anything.
  The holder itself stays alive: its next write for that pair, `FAIL` included,
  gets `409` (`not_claimed`, or `not_assignee`/`stale_attempt` once claimed
  again) and its heartbeat lists the pair as rejected. A worker must stop that
  run without reporting it (3.8) and go back to claiming unless it is draining.
  As with expiry, execution is at least once: external effects of the released
  run may land after the task was claimed again.
- Defaults: `lease_ttl = 120 s`, heartbeat every 30 s, `max_attempts = 3`.
  Per-task and per-kind override allowed.

## 3.4 Agent liveness

- Stored agent states: `active → draining → gone`, plus `lost` from either live
  state. Whether an active agent is *busy* or *idle* is derived from the tasks it
  holds (`claimed_tasks`), never stored, so it cannot drift from the tasks table.
  The agent row is created at registration; there is no stored `registering`.
- Agent reads also derive, never store, the worker's current project and latest
  model for compact lists: `current_project` is the project of its most recently
  updated claimed task (null while it holds none), and `provider`/`model` come
  from its latest model run, delegate layer first, the observed model when
  reported else the configured or requested one (`model_observed` says which; a
  missing provider is derived from the run's executor or engine). Like
  `claimed_tasks`, these are computed at read so they cannot drift.
- An agent registers on boot (`POST /agents/register`) with a one-time
  bootstrap token injected into its container, and receives a long-lived agent
  token (3.6). Bootstrap tokens expire (default 1 h) and cannot authenticate
  any other request.
- Only `active` agents may claim. `active` and `draining` agents may write to
  tasks they hold; any other state fails the ownership check (3.3) with
  `agent_<state>`.
- One heartbeat call (`POST /agents/me/heartbeat`) refreshes the agent and
  renews the submitted list of `(task_id, attempt)` pairs using 3.3, plus its
  account leases (3.9). The response lists renewed leases with their deadlines
  and rejected pairs; a rejected pair does not renew that task or prevent other
  valid pairs from renewing. Agent liveness can refresh even when a task lease is
  rejected. Workers do not heartbeat per task. A heartbeat may carry an
  optional `runtime` (`worker_version`, `engine`, `executor`, `node_id`), shown by
  pool inspection as self-reported ([MCP operations](mcp-operations.spec.md) 3.3).
  `node_id` is where the worker runs (`ARGUS_NODE_ID`, else its hostname), which the
  task read shows as the workspace owner's node
  ([task workspace](task-workspace.spec.md) 3.5).
- The **reaper** loop (every 10 s) independently expires task leases whose
  deadline has passed, including leases belonging to agents still sending
  heartbeats. It also marks agents with
  `last_heartbeat_at < now - 3 × interval` as `lost`, expires their leases
  (tasks go back to `ready` or to `failed` per 3.2), releases their account
  leases, revokes their agent and unused bootstrap tokens, and requests
  termination of their instances. Agent loss, credential revocation, task
  transitions, and events commit together in one write transaction. Provider
  calls happen after commit.
- **Reaper isolation.** The stages (lease expiry, timeouts, lost agents, account
  recovery) share one transaction but are independent: each runs in a savepoint,
  and so does every task or agent inside a stage. A stage or row that raises is
  rolled back alone (its events are discarded), logged with the task or agent
  id, and counted in the pass result; it never blocks the other rows or stages,
  and the pass still commits. A row that keeps failing is retried (and logged)
  every pass.
- `lost` is irreversible for that identity. A late heartbeat cannot restore it,
  renew a lease, or authorize another claim; the old instance cannot register
  again. A replacement gets a new instance id and bootstrap token.
- `draining` (`POST /agents/{id}/drain`): the agent finishes its current task,
  claims nothing new, then exits with `POST /agents/me/leave`, which ends the
  identity as `gone` with the same revocation and lease release as loss. Used
  for scale-down and for rolling a pool to a new image.
- **Operator stops release, crashes expire.** A task still held when its agent
  ends is released (3.3, no failure) when an operator caused the end: a
  `draining` agent that leaves (reason `drain`), any agent of a draining
  (recycled or scaled-down) instance that is terminated or confirmed gone (reason
  `recycle`), and an admin terminate (reason `operator_terminate`, unless it asks
  for `requeue: false`, 3.5). Everything else expires and counts as a failure as
  before: heartbeat silence (`lost`), lease expiry, attempt timeout, an `active`
  agent that leaves holding a task, and an instance of a pool that is not
  draining ending for any other reason (crash, vanished container, a lost
  sibling, no registration).
- A native worker (`argus-worker`) is kept alive by default (`worker.keep_alive`,
  env `ARGUS_KEEP_ALIVE`): after an attempt it tears down that attempt's task
  container, resets its per-attempt state, keeps heartbeating while idle, and
  claims the next ready task on the same agent id. Every attempt still gets its
  own ephemeral container and workspace. A crashed session ends only that
  attempt; a dead supervisor still expires as `lost`. Operator drain still lets
  the held task finish and then exits via `POST /agents/me/leave`. With
  `keep_alive: false` (one task per run) the agent leaves after a clean attempt,
  so it is never reported `lost`.
- Defaults: heartbeat every 30 s, `lost` after 90 s of silence, reaper pass
  every 10 s.

## 3.5 Provisioning: desired state + reconciler

Nobody "spawns a container" directly. The orchestrator or a human sets
`pools.desired_replicas`; a **reconciler** loop compares desired vs. live
instances and converges:

- Capacity counts every instance not confirmed terminated, including starting,
  draining, terminating, and unreachable instances. Reserve a slot in the
  database before each start; both `desired_replicas` and `max_replicas`
  constrain starts. An ambiguous start result retains its reservation and is
  resolved through provider lookup by the stable instance id before another
  start is attempted.
- Too few occupied slots → start instances through the pool's target.
- Too many → mark the newest idle agents `draining`; never kill a busy agent
  for scale-down.
- Instance whose agent is `lost` → mark the instance `terminating` and request
  `stop` with a bounded grace period followed by forced termination. Agent loss
  alone never records a container exit or frees its capacity slot. Retrying
  `stop` for the same provider reference is safe, including after an Argus
  restart. If the instance hosts multiple agents, marking it `terminating` also
  marks its other agents `lost`, revokes all its credentials, and expires their
  leases in the same transaction before stopping the shared host.
- Set an instance's terminal state and `terminated_at` only after a successful,
  authoritative provider query confirms it stopped or no longer exists. A
  timeout, connection failure, or stop acknowledgement is not confirmation.
  Until confirmed, retain the slot, retry termination, and surface the unresolved
  instance to the operator. Replacement for that instance waits for confirmation
  and then starts only if occupied capacity is below desired and the cap.
  Confirmation covers all instance-owned workloads. Runtimes that spawn
  descendant containers must propagate the Argus instance id to descendants so
  the target can find and stop them even if their parent has already exited.
- Container confirmed exited → revoke its agent and bootstrap tokens and expire
  any remaining leases in the same transaction as recording termination, then
  replace it if still below desired. An idle or draining instance follows the
  same confirmation rule before its slot is freed.
- `max_replicas` caps what an orchestrator can request. Raising the cap is a
  human-only action (guards against a runaway orchestrator).
- Removing a pool definition is a separate admin action
  ([pool delete](pool-delete.spec.md)): scale to zero, wait until every
  instance is terminated, then `DELETE` with name confirmation. Delete never
  terminates containers itself.

The reconciler is an asyncio task in the Argus process (single-node 3.1); the
startup lock file guarantees there is only one. As built:

- **Instance states**: `reserved` (slot taken, container not confirmed) →
  `running` → `terminating` → `terminated`. Only a provider listing that no
  longer shows the container (or shows it exited) moves an instance to
  `terminated`.
- **Each pass, per pool** (every `ARGUS_RECONCILE_INTERVAL_S`, default 5 s):
  observe (list the pool's labeled containers), decide in one write
  transaction, then act (start/stop) after commit. If the target cannot be
  listed, the pool is marked `unreachable` and nothing about it changes that
  pass.
- **Starts**: containers are named `argus-<instance id>`, so a start is looked up
  before it is retried and can never produce a second container. Each attempt
  mints fresh bootstrap tokens (Argus stores only hashes) and revokes the
  previous unused ones. Failed starts retry with exponential backoff (5 s
  doubling, max 5 min) and mark the pool `failing` with the error. Nothing
  starts without `ARGUS_PUBLIC_URL` (how containers reach Argus).
- **Start rate.** The reconciler starts at most `max(1, floor(logical_cpus / 2))`
  instances in flight at once; "in flight" means instances in `reserved` whose start
  no provider listing has confirmed yet. `logical_cpus` is the logical CPU count of
  the host the starts run on (`os.cpu_count()` on the Argus host). Further starts
  wait for the next pass. This adds no cap against `desired_replicas` or
  `max_replicas` beyond what they already do. Running instances are not capped; the
  limit applies only to starts.
- **Start deadline.** A start gets a longer deadline than an ordinary provider
  operation: 120 s against the ordinary 30 s. Both values are proposed, not
  measured: the research took them from another project and has not verified them
  here ([bounded recovery](../research/2026-10-29.bounded-recovery.research.md)).
- **Terminations** are begun when an agent of the instance is lost, when all its
  agents have left, when no agent registers within 5 minutes of the container
  running, on scale-down of an instance that has no agent yet, or by an admin
  (`POST /api/instances/{id}/terminate`). Exited containers are removed after
  they are confirmed. Containers carrying the pool's label that Argus does not
  track as live are stopped as orphans. An admin terminate takes `{"requeue":
  true}` by default: the tasks its agents hold are released (reason
  `operator_terminate`, 3.3) before the agents end, so killing a busy worker does
  not cost those tasks an attempt. `{"requeue": false}` expires them as failures
  instead, for a worker that keeps breaking on the task it holds.
- **Scale-down** drops reserved instances first, then drains idle running
  instances (their agents go `draining`); instances with a claimed task are
  skipped. A draining instance (scaled down or recycled with
  `POST /api/instances/{id}/recycle`) is stopped once none of its agents holds a
  claimed task, or when they all leave, whichever comes first. Recycle takes
  `{"requeue": false}` by default (wait for the work to finish); `{"requeue":
  true}` releases the tasks its agents hold now (reason `recycle`, actor the
  caller, 3.3), so the instance is idle and stops on the next pass. A recycle
  with `requeue` of an instance that is already draining still releases them.
  Either way a task still held when the draining instance ends is released, not
  failed (3.4).
- **Stale agent image.** When an instance records an `agent_image` that no
  `worker` pool declares any more (a release repointed the pool), the instance
  is `stale` (shown by `inspect_pool` and Fleet): its agents are offered no
  claim, and the reconciler recycles it as above once none of its agents holds
  a claimed task. Claimed or paused work is never killed or requeued. A claim
  that still reaches runtime preparation on a disallowed base
  (`runtime_base_not_allowed`) is released without a failure and its checkpoint
  step is recorded `nothing_to_save`, so the next attempt is not fenced.
- **Scaling API**: `POST /api/pools/{name}/scale`. Up to `max_replicas`,
  orchestrators and admins scale directly; above it an admin raises the cap
  along with it, while an orchestrator's request opens a `policy` decision for a
  human (approve raises the cap and scales). Pool definitions, including the cap,
  are admin-only (`PUT /api/pools/{name}`).
- **Crash loops**: three instances that exit within a minute of starting, inside
  10 minutes, hold new starts for 10 s, 20 s, 40 s, … (up to 5 min), and the
  pool is `failing` with the last exit reason. A single crash is replaced at once.
  Only non-zero exits count: a container that stops cleanly (exit 0, for example
  an operator restart that SIGTERMs it) is recorded as `stopped cleanly (0)`, and
  a draining instance (`draining = 1`) never counts, so neither puts the pool on
  start backoff.
- **Kubernetes target** (`target: kubernetes`, `plain` runtime only): one Pod per
  instance in one namespace, named `argus-<instance id>` and carrying the same
  `argus.*` labels, so every rule above (idempotent start by name, confirmation
  only by listing, orphan sweep, crash-loop backoff) applies unchanged.
  - **Explicit context.** `kubernetes.context` is required: a kubeconfig context
    name, or `in-cluster`. Argus never falls back to the kubeconfig's current
    context, so a pool cannot land on whichever cluster was last selected. The
    client never mutates global kubeconfig state.
  - **Pod shape.** `restartPolicy: Never` (replacing an instance is Argus's
    decision, not the kubelet's), `automountServiceAccountToken: false` (workers
    talk to Argus, not to the cluster), `allowPrivilegeEscalation: false`, CPU and
    memory limits equal to requests when set, plus optional `service_account`,
    `image_pull_secrets`, and `node_selector`.
  - **Status mapping.** Pending → created, Running → running (a pod being
    deleted still lists as running until it is actually gone), Succeeded/Failed →
    exited with the container's exit code. A pod that cannot start (for example
    `ErrImagePull`) is reported by the logs endpoint as its waiting reason.
  - **Needs**: Pods in the pool's namespace can reach `ARGUS_PUBLIC_URL`, and the
    credentials Argus uses can create/get/list/delete Pods and read their logs
    there (`deploy/kubernetes/rbac.yaml`, a namespace-scoped Role). The one-time
    bootstrap token is in the Pod's env, readable by anyone who can read Pods in
    that namespace; it is single-use and expires.
  - Native `worker` pools run on a host-local Docker daemon via the launcher
    and are not available on the Kubernetes target.
- **Logs**: `GET /api/instances/{id}/logs?tail=N` reads the container's recent
  output live from the target; nothing is stored. Following logs in real time is
  a later addition.

**The `plain` runtime contract.** Argus starts the pool's image with:
`ARGUS_URL`, `ARGUS_BOOTSTRAP_TOKENS` (comma-separated, one per agent),
`ARGUS_INSTANCE_ID`, `ARGUS_POOL`, `ARGUS_CAPABILITIES`, plus the pool's `env`,
and labels `argus.managed`, `argus.pool`, `argus.instance_id`. The image
registers, heartbeats, claims, and leaves when drained or sent SIGTERM.
`examples/echo-worker` is the reference implementation (standard library only)
and the image the Docker integration test scales (`make test-docker`).

Provisioning has two independent axes, so N targets × M runtimes do not need
N×M implementations:

- **Target**: *where* an instance runs. Three implementations cover the
  supported forms:
  - `docker`: the Docker Engine API. Local socket and remote host are the same
    code; only `DOCKER_HOST` differs (`unix://…`, `ssh://user@host`, or
    `tcp://…` with TLS).
  - `kubernetes`: one Pod per instance, created by Argus in a configured
    namespace (no CRD or operator in v1).
  - `inprocess`: asyncio tasks inside the Argus process, exclusively for the
    built-in orchestrator (`builtin` runtime;
    [built-in orchestrator](builtin-orchestrator.spec.md) 3.2).
- **Runtime**: *what* runs and how it is wired to Argus (image, env, mounts,
  how the agent learns its bootstrap token). Active `RuntimeKind` values:
  - `plain`: any container image that speaks the Argus API itself (used for CI
    integration tests and custom workers);
  - `worker`: the host-native Python worker (`apps/worker/`, 3.8 and
    [native worker](native-worker.spec.md)), launched by the host launcher;
  - `builtin`: the in-process orchestrator loop (`target: inprocess` only).

  `nanoclaw` is retired and removed from `RuntimeKind` (along with
  `NanoclawOptions`, `ARGUS_NANOCLAW_*`, and the `nanoclaw-socket` /
  `nanoclaw-sandbox` runtime specs). **Loader tolerance:** historical or
  pre-migration SQLite rows whose `pools.runtime` is `'nanoclaw'` remain
  readable and deletable on load (`fleet/service.py::_to_pool`): a system
  orchestrator row loads as `builtin`/`inprocess`, and any other retired row
  loads as `plain` with `desired_replicas = 0`, `max_replicas = 0`, stripped
  `nanoclaw` config, and `nanoclaw:*` capabilities normalized to `worker:*`.
  Writing a `nanoclaw` runtime is rejected.

```python
class Target(Protocol):
    async def start(self, spec: ContainerSpec) -> str: ...  # returns provider_ref
    async def stop(self, provider_ref: str, *, grace: timedelta) -> None: ...
    async def list(self, labels: Mapping[str, str]) -> list[ProviderInstance]: ...
    def logs(self, provider_ref: str) -> AsyncIterator[str]: ...


class Runtime(Protocol):
    def container_spec(
        self, pool: Pool, instance: Instance, bootstrap: str
    ) -> ContainerSpec: ...
```

A pool names one target and one runtime. `list()` filters on Argus labels
(`argus.instance_id`, `argus.pool`) so the reconciler finds containers that
died silently, and orphans Argus did not start. `start()` is idempotent by the
instance id in `ContainerSpec`; retries and ambiguous starts must resolve to one
instance on the target. `logs()` streams live container logs for the dashboard
(3.12).

## 3.6 Auth and scopes

Bearer tokens (`argus_boot_…`, `argus_agent_…`), 256-bit random, stored as
SHA-256 hashes in SQLite. An invalid token is always `401`, never a downgrade to
anonymous access. Four scopes:

| Scope | Can |
| --- | --- |
| `worker` | Claim, heartbeat, update/complete/fail/block its own tasks, report progress, ask questions, lease accounts, create subtasks under a task it holds. |
| `orchestrator` | Everything `worker` can, plus create/cancel/release any task, edit deps of waiting tasks ([task dependencies](task-dependencies.spec.md)) and edit tasks ([task edit](task-edit.spec.md)), draft and publish tasks ([task drafts](task-drafts.spec.md)), answer `orchestrator` decisions, set `desired_replicas` up to `max_replicas`, drain agents. |
| `supervisor` | One pool's host supervisor: that pool's sync and nothing else ([host worker supervisor](host-worker-supervisor.spec.md) 3.6). |
| `admin` (human) | Everything, including pool and account definitions, `max_replicas`, killing instances, revoking tokens. |

Every route requires a token except `GET /healthz` and `POST /agents/register`
(which carries a bootstrap token in its body). Any valid token but a supervisor's
may read tasks and agents. Worker operations (claim, heartbeat, complete/fail/block, leave)
need an *agent* token, which orchestrators also hold; admin tokens are not
agents. Workers may create a task only as a subtask of one they currently hold.
Worker-created subtasks always receive `prompt_trust: worker`, force
`requires_approval` (start in `awaiting_approval`), and never elevate to
orchestrator trust — even under an orchestrator parent — so injected child
prompts cannot silently become ready work for another agent
([prompt-data isolation](prompt-data-isolation.spec.md)). A task with
`review: human` can only be reviewed with an admin token.

Agent tokens are scoped to one agent and revoked when the agent becomes `lost`
or `gone`, or its instance terminates. Unused bootstrap tokens for that instance
are also revoked; revocation does not wait for an unreachable container to stop.

**Admin tokens.** No users or passwords in v1 (single-node 3.5):

- On first start with no live admin token, Argus generates one, writes it to
  `/data/admin-token` (mode 0600), and logs only that path, never the token.
- `ARGUS_ADMIN_TOKEN` (at least 32 characters) presets one instead. It is
  registered the first time Argus sees it; once revoked it stays revoked even if
  the variable is still set.
- Admins mint and revoke further admin tokens (`/admin/tokens`). Revoking the
  last live admin token is refused, so an operator cannot lock themselves out.
- Dashboard login or an authenticating proxy in front of Argus can come later.

**The orchestrator** starts outside Argus: an admin mints a bootstrap token with
`role: orchestrator` and the orchestrator registers like any agent. Running it
as a managed pool of size 1 uses the same model: see
[internal orchestrator](internal-orchestrator.spec.md).

## 3.7 Interfaces

- **REST** (FastAPI) under `/api` is the source of truth; its OpenAPI schema
  generates the dashboard client (`@argus/api-client`). `/healthz` stays at the
  root for probes; the dashboard is served at `/` by the same process.
- **MCP endpoint** for agents at `/mcp` (streamable HTTP, stateless, JSON
  responses), served by the same process. Agents connect with
  `Authorization: Bearer <token>`. Each tool is a thin in-process call to the
  REST API with the caller's own token, so scopes, validation, leases, and
  error codes are identical to HTTP; REST errors come back as tool errors
  (`409 stale_attempt: …`). The MCP layer holds no state or logic of its own.
  Tools: `claim_task`, `heartbeat`, `get_task`, `get_tasks`, `get_task_log`, `report_progress`,
  `complete_task`, `fail_task`, `ask_question`, `create_task`,
  `upload_text_artifact`, `list_artifacts`, `read_artifact`, `verify_artifact`,
  `leave`; `search_knowledge`, `get_knowledge_page`, `write_knowledge`;
  `lease_account`, `report_account_exhausted`; `list_engines`, `run_local`; and
  for orchestrators `attach_artifact`, `read_chat_attachment`, `get_inbox`, `list_tasks`, `edit_task`, `set_task_dependencies`,
  `create_task_draft`, `list_task_drafts`, `get_task_draft`, `edit_task_draft`,
  `discard_task_draft`, `publish_task_drafts` ([task drafts](task-drafts.spec.md)),
  `unblock_task`, `retry_task`, `release_task`,
  `cancel_task`, `list_agents`, `list_pools`, `scale_pool`,
  `inspect_pool`, `get_instance`, `get_instance_logs`, `drain_agent`,
  `recycle_instance`, `wait_for_events`, `get_fleet_capabilities`, `launch_worker`,
  `list_worker_templates`,
  `create_worker` (see [worker launch](worker-launch.spec.md)), `route_task`,
  `list_decisions`, `get_decision`, `answer_decision`, `answer_decisions`; and
  for admins `update_pool`. Lists return the page envelope
  ([MCP operations](mcp-operations.spec.md) 3.1).
  `tools/list` shows each token only the tools its scope can use
  ([MCP operations](mcp-operations.spec.md) 3.4). The server's instructions
  tell agents the working loop (claim, heartbeat, progress, complete; a 409
  means stop). The SDK's DNS-rebinding check is disabled because agents reach
  Argus by non-localhost names and every call needs a bearer token, which is what
  that check protects against.
- **SSE** stream (`GET /api/events/stream`) for the dashboard, fed by the
  in-process event bus and resumable with `Last-Event-ID` from the `events`
  table (replayed in batches until caught up). A subscriber that falls 1000
  events behind is disconnected rather than buffered without bound, and
  resumes on reconnect. `GET /api/events` pages history backwards.
- **Dashboard** (React, built static, served by Argus): task board, task detail
  with history and artifacts, agents, decision inbox, live event timeline. It
  authenticates with an admin token and follows the stream with `fetch` (not
  `EventSource`, which cannot send an `Authorization` header, so the token
  never goes into a URL).
- Agents retry often. Task creation (`POST /api/tasks`, MCP `create_task`'s
  `idempotency_key`) accepts an `Idempotency-Key` header, scoped to the caller:
  a repeat with the same key and body returns the task the first call created,
  and the same key with another body is 409 `idempotency_key_reused`. Draft
  publication takes its key in the body ([task drafts](task-drafts.spec.md)).
  Other mutating calls take no key; the ones made under a lease are fenced by
  (task, attempt) instead.
- **Merge and review decisions on the task read.** `GET /api/tasks/{id}` carries
  three facts that decide whether the task can finish, so they are visible before
  something fails. They are DECISIONS (what the channel and the gate will do), not
  hints:
  - `merge`: `authorized` and `may_merge` (authorized and `repository:write`, as
    `taskMayMerge`), with the inputs that decided it: `deliverable`, the effective
    `auto_merge` and its `auto_merge_source` (`project` override, `global`, or
    `default`), `allow_merge` from `input.delivery` (false for a worker-created task,
    whose input never grants authority) and `granted_by`.
  - `forge_review`: `required` or `off`, the effective `review.forge_agentic`
    ([settings](settings.spec.md) 3.12).
  - `pr_gate`, null when no PR is bound: the PR state, the head SHA and the reasons
    the readiness gate would give (`ci_running`, `ci_failed`, `ci_unknown`,
    `ci_missing`, `review_required`, `not_mergeable`) with the approvals on that head.
    It is built from the delivery snapshot (the same forge read as
    `GET /api/tasks/{id}/delivery`, cached), not from a fresh `argus-task pr-ready`:
    the CI codes are the helper's, but the review reason counts forge reviews on the
    head, not the agentic review comment.
  The merge and review values are computed by the code the claim and the merge helper
  use: the same settings functions as the claim's `auto_merge` and
  `forge_agentic_review_required`, and `tasks/readiness.py` (tested against
  `packages/worker-tools/fixtures/merge-decision/cases.json` alongside the
  in-container worker tools so a divergence fails both).
  The dashboard shows them with the delivery state and offers no merge or approve action.

## 3.8 Native worker runtime

*Built*: pool `runtime: worker` with `WorkerOptions` (`agent_image`,
`workspaces_root`, `checkpoint_dir`, `workspace_recovery_dir`, `keep_alive`,
`repositories`), implemented by the host-native Python supervisor in
`apps/worker/` (`argus-worker`) and the standalone container image in
`deploy/worker-agent/` ([native worker](native-worker.spec.md)).

The retired `nanoclaw` runtime (`RuntimeKind.NANOCLAW`, `NanoclawOptions`,
`ARGUS_NANOCLAW_*`, `nanoclaw-socket`, `nanoclaw-sandbox`, `deploy/nanoclaw-host/`,
`integrations/nanoclaw/`) has been removed. Historical `tasks`, `instances`,
`events`, and `model_executions` rows are preserved, and loader tolerance keeps
pre-migration `nanoclaw` pool rows readable and deletable (3.5).

Key runtime invariants for `worker` pools:

- **Host-launcher-only provisioning.** The host launcher (`argus worker setup`)
  registers the pool at `desired_replicas: 0` and supervises `argus-worker` on
  the host; the API, MCP, and reconciler never start containers for a `worker`
  pool (`409 worker_launch_host_only`; [worker launch](worker-launch.spec.md)).
- **One ephemeral container per attempt.** `argus-worker` registers with a
  bootstrap token, heartbeats with `AgentRuntime` (`worker_version`, `node_id`,
  `features`), claims one task at a time, and spawns a fresh unprivileged task
  container (`argus-worker-agent` or the resolved project runtime image) per
  attempt with read-only root, tmpfs, CPU/memory/PID limits, and seccomp/AppArmor
  profiles. No container mounts `/var/run/docker.sock`. On SIGTERM the supervisor
  stops the container, flushes relays, and calls `leave` last; SIGUSR1 drains;
  startup reaps orphan containers labelled for the instance.
- **Attempt fencing and reporting.** `complete`, `fail`, `block`, and `ask` are
  fenced by the claim's `(task_id, attempt)`. `stale_attempt`, `not_assignee`,
  or `not_claimed` ends the attempt without another report; `409 already_paused`
  on a repeated ask keeps the attempt paused with heartbeats renewing the lease
  until the resume steer arrives.
- **Results of any length and attachments.** `result.summary` holds at most
  10 000 characters; longer completions upload the full text as the attempt
  artifact `result-attempt-<n>.md` and complete with a bounded summary linking
  the artifact id. Worker-attached files (`argus-task attach`) and knowledge
  writes (`argus-task knowledge write`) pass through the host-side spool relay
  so the task container never holds an Argus token
  ([task helpers](task-helpers.spec.md) 3.10, 3.12).
- **Credentials stay out of task containers.** `argus-worker` always claims
  with `credential_delivery: "proxy"` ([credential proxy](credential-proxy.spec.md)):
  raw provider API keys, OAuth tokens, and forge PATs remain in the API process
  and are injected on the wire by the Credential Proxy. The task container
  receives only an opaque lease token, the proxy CA, and non-secret sentinels.
- **Repository credentials and forge delivery.** For tasks whose project
  resolves a repository, the worker acquires a proxy-scoped repository lease
  (`POST /tasks/{id}/repository/credential`), verifies access before starting
  the model, and performs the initial checkout on the host through the proxy.
  Repository identity normalizes one terminal `.git` (`/{owner}/{repo}.git/*`
  for Git smart-HTTP and `/api/v1/repos/{owner}/{repo}/*` or GitHub paths for
  REST). Forge helpers (`gitea-api.mjs`, `github-api.mjs`, `argus-task.mjs`)
  enforce exact repository allowlists (`ARGUS_REPOSITORIES_JSON`), route through
  the proxy (or the guarded host git bridge for Codex `bwrap` sandboxes), and
  carry no raw credentials.
- **PR attribution (host-derived).** Before refusing a PR deliverable for a
  missing PR, Argus binds the PR itself when exactly one PR of the project's
  repository is on the task's branch (`argus/task-<first 8 characters of the task
  id>`) or at a head the attempt pushed, recording it as `argus_event`
  ([task deliverable](task-deliverable.spec.md) 3.4).
- **Commit attribution and git identity.** The standalone image installs
  `/usr/local/lib/argus/bin/git` ahead of `/usr/bin/git` on `PATH` (including
  login shells via `/etc/profile.d/argus-worker-path.sh`), sets
  `core.hooksPath` to `/usr/local/lib/argus/git-hooks` on task workspaces, and
  checks one-liners in `command_guard.py`. It rejects prohibited co-author or
  attribution trailers on commit and outgoing push, pins author/committer
  identity to `ARGUS_GIT_AUTHOR_NAME`/`ARGUS_GIT_AUTHOR_EMAIL`, and rejects
  `--no-verify`, `-n`, and `-c core.hooksPath=…` overrides (host-side workspace
  git runs with `-c core.hooksPath=/dev/null`).
- **Hardened `plain` containers.** Every container the reconciler starts on the
  Docker target (`plain` runtime) gets `--cap-drop=ALL`, `no-new-privileges`, a
  read-only root filesystem with bounded tmpfs mounts, and a PID limit (2048).

## 3.9 Account pool and fallback

*Credential delivery*: native workers (`apps/worker/`) always request leases
with `credential_delivery: "proxy"` ([credential proxy](credential-proxy.spec.md)
3.1): the lease carries an empty `credential`, and `proxy` provides an opaque
token and base/CONNECT URLs on the API's Credential Proxy (`409
credential_proxy_disabled` when the proxy is off). The lease row has a `proxy`
flag (migration 0103); such a lease is one per claim, is never reused, and ends
with the lease paths below plus the end of the task's claim, each recording
`account.lease_released`.

Provider `custom` (an OpenAI-compatible endpoint) is specified in
[custom accounts](custom-accounts.spec.md); `accounts.config` (migration 0027) holds
its non-secret settings and a lease returns them as `settings`.

Agents run on subscription or API accounts (Claude, Codex, Cursor, …) that hit
usage limits. Argus owns the **account registry and leasing** (in SQLite) and
the **credentials** (in a SOPS file, 3.9.1). The two are kept apart: the
database never holds a secret.

- **`accounts`**: `id`, `name`, `provider` (`anthropic` | `openai` | `cursor` |
  …), `kind` (`api_key` | `subscription`), `secret_ref` (`sops:<name>`, a key
  into the secrets file; never the secret itself), `priority`, `max_leases`
  (concurrent leases allowed; empty = unlimited), `state` (`available` |
  `exhausted` | `disabled`), `exhausted_until`, `disabled_reason`, `labels`.
  Admins register accounts (`POST /api/accounts`) either with the credential,
  which Argus writes to the SOPS file as `account-<id>`, or with a `secret_ref`
  to an entry already there.
- **Edit, replace credential, delete** (admin). `PATCH /api/accounts/{id}` changes
  `name` (unique; `409 name_taken`), `priority`, `max_leases`, `labels` and
  `enabled`; it never touches the credential and never returns it. The credential
  is replaced only by `PUT /api/accounts/{id}/credential` (or the Claude renewal
  login). The dashboard's **Replace credential** (every provider except
  `anthropic`, which has Renew credential) sends a blank-by-default JSON document,
  pasted or read from a file the operator picks; stored values are never loaded
  into the form. The server validates it with the provider's own check where one
  exists (`gitea`; `openai`, `anthropic` as for registration) and otherwise
  requires a non-empty JSON object. Replacing changes nothing but the secret: a
  disabled account stays disabled. A document is only stored, never treated as
  proof of authentication.
  Disabling is reversible and is not deletion.
  `DELETE /api/accounts/{id}?confirm_name=<name>` removes the registry row and
  its ended leases; usage rows are detached from the account (`account_id` and
  `role` cleared) and kept as unattributed so finished attempts keep their
  outcome ([account usage](account-usage.spec.md) 3.10). The `account-*` secret
  Argus generated is removed unless another account still references it
  (operator-managed refs are never removed). `confirm_name` must equal the current name (`409 name_mismatch`:
  a renamed or wrong target is refused) and an account with an active lease is
  refused (`409 account_in_use`); disabled accounts can be deleted.
  **The SOPS file and SQLite do not share a transaction.** The secret is removed
  inside the SQL transaction, so a store failure rolls the rows back; if the SQL
  commit then fails after the secret was removed, the route writes the exact prior
  value back (best effort compensation, not atomicity). If that restore also
  fails the error (`secret_restore_failed`) names the entry, never a value, and the
  operator recovers it from the secrets file backup. An `account.deleted` event
  records name and provider, never a credential. The dashboard asks the operator to
  type the account's name.
- **Leasing** (`POST /api/accounts/lease {role?, runtime_providers?}`; see
  [global account selection](account-selection.spec.md)): Argus picks the
  highest-priority usable account across all providers (ties: least-leased, then
  provider, name, id; `runtime_providers` only states what the runtime can apply,
  the retired `providers` list is ignored) and returns it **with its credential**
  (or, when `credential_delivery: "proxy"` is requested by native workers, with
  an opaque Credential Proxy token instead of the raw secret). An
  agent holds at most one lease per role (`engine`, the default: the account its
  harness runs on; `executor`: the account a CLI it delegates to uses, see
  [codex accounts](codex-accounts.spec.md)); leasing again replaces the lease of
  that role, and leases end when the agent is lost or leaves (or on
  `POST /api/accounts/release`, optionally for one `role`).
- **Fallback**: on a quota or rate-limit error the leasing agent reports
  `POST /api/accounts/{id}/exhausted {until?, reason, task_id?, attempt?}`.
  Argus marks it exhausted until the reported reset time (or
  `ARGUS_ACCOUNT_COOLDOWN_MINUTES`, default 60) and immediately leases the next
  account: the best remaining usable account of any provider, by priority. Accounts
  return to `available` on their own when the reset time passes (reaper).
- **No accounts left**: the response carries no lease and the earliest reset
  time. A `steer`-capable assignee
  [pauses in place](session-continuity.spec.md) (`pause_reason = 'quota'`, claim
  and account lease held); others block with reason `awaiting_quota`
  (`refill_at` on the task is that earliest reset; the legacy value `no_account`
  is read the same way). A `provider_failure` `FAIL` whose error is a quota
  notice follows the same split without consuming an attempt or a failure (see
  [account selection](account-selection.spec.md) 3.6). Blocked tasks return to
  `ready` when any account becomes usable again; paused claims wake with an
  internal resume steer on that exact account's recovery.
- **Codex usage limit, reset provenance, next account**: a Codex "You've hit
  your usage limit … try again at <date>" is a quota like any other. The
  provider's reset text is kept as words (`reset_text`, `reset_status`) and a
  zoneless date is never given a zone. When a next account exists the attempt
  ends cleanly (no mid-attempt credential swap); pause-in-place applies only
  when none remains. A claim from an agent whose engine account is exhausted is
  refused (`lease_account_unusable`). See
  [account selection](account-selection.spec.md) 3.6 and
  [session continuity](session-continuity.spec.md).
- **Usage is recorded, not enforced**: `result.usage.account_id` on completion,
  plus interim `POST /api/accounts/{id}/usage`. Accounts list usage for the last
  24 h and in total.

Check each provider's terms before pooling subscription accounts for automated
use; some consumer plans restrict it.

### 3.9.1 Credential store: SOPS + age

- Credentials live in one SOPS-encrypted YAML file (`ARGUS_SECRETS_FILE`,
  default `/data/secrets.sops.yaml`), encrypted to one or more **age**
  recipients. Each top-level key is a secret name holding that account's
  material (an API key, or a subscription's OAuth tokens).
- Argus decrypts the file into memory at startup with the age identity sops
  finds (`SOPS_AGE_KEY_FILE` or `SOPS_AGE_KEY`). Plaintext is never written to
  disk, logged, or returned by the API except in a lease response to the agent
  holding the lease.
- **Argus is the only writer.** Each change runs `sops set --value-stdin` (or
  `unset`) on a temporary copy in the same directory, which is fsynced and
  renamed over the original; values reach sops over stdin, never on the command
  line. The first write creates the file, which needs `SOPS_AGE_RECIPIENTS`
  (the public key(s)); without it, writes fail with
  `secret_store_not_configured`.
- **Credential updates** (`PUT /api/accounts/{id}/credential`, e.g. refreshed
  OAuth tokens) are allowed for the agent holding a lease on that account, or an
  admin. If the write fails, the account is **disabled** with the reason, rather
  than keeping a token that would be lost on restart.
- Editing the file by hand (`sops /data/secrets.sops.yaml`) is supported;
  `POST /api/admin/secrets/reload` re-reads it.
- At startup and on reload, accounts whose secret is missing are disabled
  automatically, and re-enabled automatically once it is back. Accounts an admin
  disabled stay disabled. A store that cannot be decrypted is logged, never
  fatal.
- Because the file is encrypted, it can be backed up anywhere or committed to a
  private config repository. Losing the age identity means losing the
  credentials; the operator keeps a second recipient key offline.

## 3.10 Decision requests (human in the loop)

One primitive covers every "someone must decide before this continues" case,
instead of a special state per case. A **decision** has `subject` (task, pool,
agent), `question`, `options` (or free text), `requested_by`, `audience`
(`human` | `orchestrator` | `any`), `state` (`open` | `answered` |
`cancelled`), `answer`, `decided_by`.

Who may answer: `human` → admin tokens; `orchestrator` and `any` →
orchestrator or admin tokens. Workers never answer decisions.

Uses:

- **Questions from a worker** (`POST /tasks/{id}/ask`, lease required): a worker that takes
  steers keeps its claim, paused until the answer arrives as a steer ([session
  continuity](session-continuity.spec.md) 3.2). A native worker gives it back after 30 minutes
  without an answer, and the task goes `blocked`. For any other worker the
  task goes `blocked` (lease released) until answered. The answer is appended to
  the task spec under a **Clarifications** heading (audit history; the effective
  decision lives in the [continuation contract](task-continuation.spec.md)). A blocked task then returns to
  `ready`; the next claim sees it. Workers stay pull-only.
- **Start gate**: a `requires_approval` task opens an `approval` decision
  (audience `human`, options `approve`/`reject`); reject cancels the task.
- **Review gate**: completion of a `review` task opens a `review` decision
  (audience follows `review`, options `accept`/`reject`, `text` as notes).
- **Policy gates**: an agent that has created `ARGUS_MAX_TASKS_PER_AGENT_HOUR`
  (default 100; 0 disables) tasks in the last hour gets further tasks created
  in `awaiting_approval` with a `policy` decision for a human, instead of a
  refusal. The scaling-threshold gate arrives with pools (3.5).
- **Moot decisions**: answering closes the decision before its transition
  runs; any other move out of the state a decision waits on (or into a terminal
  state) cancels it, e.g. a task cancelled while its question is open.

`GET /decisions/{id}/preview` shows, read-only, what an answer would do ([MCP
operations](mcp-operations.spec.md) 3.2c).

`GET /decisions` is the inbox (open, oldest first); `POST
/decisions/{id}/answer` takes `{choice, text}`. The dashboard renders the
inbox. Chat notifications are a later, optional integration (single-node 3.5).

## 3.11 Task kinds and result envelope

- Every task has `spec` (Markdown the agent reads) and `acceptance` (a list of
  checkable criteria, which makes review gates concrete).
- Every task has a `kind`. The **`task_kinds`** registry can attach a JSON
  Schema for `input` and for `result.data`, default `required_capabilities`,
  default lease, and default review policy. A kind without schemas is
  free-form, so ad-hoc work never waits on a schema being written. Unknown kinds
  are rejected; `generic` exists by default.
- Kind defaults fill only fields the creator left unset; explicit values win.
  Kinds are managed with `PUT /task-kinds/{name}` by orchestrators and admins;
  schemas are checked as JSON Schema (draft 2020-12) when saved.
- Every result uses one envelope, validated server-side:
  `{summary: str, data: object | null, artifacts: [artifact id], usage: Usage}`.
  `data` is validated against the kind's schema when one exists, and every
  listed artifact must have been uploaded for this task. A failing input or
  result is rejected with `422 validation_failed` and a `details` list naming
  each violation, so the agent can fix it and retry.

## 3.12 Progress, logs, and artifacts

| Output | Example | Home |
| --- | --- | --- |
| Progress notes | "tests written, fixing 2 failures" | `POST /tasks/{id}/progress` with a message and optional percent. Latest note on the task row, history in `events` (`task.progress`), shown live on the dashboard. A progress post is a worker write (3.3) and also renews the lease. Rate-limited per task (one per 10 s, `429` otherwise). |
| Container log tail | last bytes of agent stdout/stderr | Bounded attempt-level artifact `stderr-tail` (3.12.1). Live streaming via `Target.logs` is unchanged and applies only while the container exists; the stored tail does not replace it. |
| Artifacts | files, diffs, reports, transcripts | `POST /tasks/{id}/artifacts?attempt=&name=` with the raw body, by the lease holder, before completing; a completion that lists no id in `result.artifacts` gets the attempt's uploads ([task deliverable 3.4](task-deliverable.spec.md)). A worker without Argus credentials stores a report or delegate output with `argus-task attach`, which the channel uploads and verifies on its behalf and returns as a receipt ([task helpers 3.10](task-helpers.spec.md)). Stored under `/data/artifacts/tasks/<task_id>/<attempt>/<name>`, immutable, with size (`ARGUS_ARTIFACT_MAX_BYTES`, default 100 MB) and SHA-256 recorded. Bytes are staged to a temporary file outside the write transaction; a short transaction then checks the lease, records the row, and renames the file into place (single-node 3.4). |
| Attachments | orchestrator input or evidence | `POST /tasks/{id}/attachments` by an orchestrator or admin, no lease, task-level (attempt 0) ([MCP operations 3.2](mcp-operations.spec.md)). Readable by managers only unless attached with `worker_readable=true`; then any worker holding a lease grant on the task can list, read and verify it, list it in `GET /tasks/{id}/inputs` and post receipts (`POST /tasks/{id}/inputs/{artifact_id}/receipt`, attempt-fenced like progress). Never accepted in `result.artifacts`. A worker that materializes inputs advertises the `task-inputs` capability and feature ([task inputs](task-inputs.spec.md)). |

### 3.12.1 Stderr tail

([research](../research/2026-10-29.harness-stderr-tail.research.md))

- **Artifact.** Name `stderr-tail`, attempt-level, written by the native worker
  `stderr_tail` relay (`apps/worker/src/argus_worker/relays/stderr_tail.py`)
  when a task container exits or a failure/completion path has a tail. Only the
  last bytes are kept.
  Stored under the usual artifact path
  (`/data/artifacts/tasks/<task_id>/<attempt>/stderr-tail`) with `truncated`,
  `complete`, `bytes`, and `redaction_version` recorded as parameters of the
  artifact's media type (the artifact has no other metadata field):
  `text/plain; charset=utf-8; truncated=…; complete=…; bytes=…; redaction_version=1`.
  `complete` is true only when `docker logs` was read without error, returned
  fewer lines than its `--tail` limit, and the byte cap cut nothing. The upload is
  best-effort and happens before the fail; a failed upload never blocks the fail.
  Reads follow [worker read scope](worker-read-scope.spec.md) 3.
- **Role.** `other` (existing `ArtifactRole`); name-only, no schema change and
  no migration. A new role was considered and deferred: adding one requires a
  schema check of the artifact role constraint and a migration first.
- **Caps.** In-memory tail: 16 KiB = 16384 UTF-8 bytes, the last bytes of the
  redacted merged stdout+stderr text (formerly 2048 JavaScript code units).
  A fail error that carries an excerpt (`session_lost`, or a generic failure
  with a log tail) is at most 2 KiB = 2048 UTF-8 bytes in total and ends with
  `(full tail: artifact stderr-tail)` when the artifact was stored; the full
  tail is the artifact.
- **Bytes, not code units.** All new caps count UTF-8 bytes. Truncation cuts at
  a UTF-8 code-point boundary, so the result is valid UTF-8 and never exceeds
  the cap. Existing code-unit slices elsewhere (for example the 2000-character
  `error.slice(0, 2000)` on fail) are unchanged and out of scope.
- **Redaction** runs before the cap, as today.
- **Provider API error.** A generic failure notice ("The agent run failed") that
  no quota pattern explains names the newest `api_error` that the group's Claude
  transcripts (`data/v2-sessions/<group>/.claude-shared/projects/*/*.jsonl`, last
  64 KiB of each) recorded since the claim: `(api: Claude API error <status>
  (<type>))`, in place of the `(log: …)` cause. Only the HTTP status and the
  provider's error type token are read, never message text. Without such a
  record the log cause applies as before. The internal orchestrator's chat
  reply names it the same way, bounded by the turn's start
  ([internal orchestrator](internal-orchestrator.spec.md) 3.1).
- **Verification boundary.** Implemented in `apps/worker/src/argus_worker/relays/stderr_tail.py`
  and covered offline: unit tests for the caps, the code-point cut, and
  redaction before the cap; API tests for the read rule (holder and
  managers read, a non-leased worker gets `403 not_leased`) and for the tail
  never reaching `/events` (`test_stderr_tail_read_scope.py`). Not yet verified
  live: capture from a real Docker daemon and live container session.

# 4. Open Questions

1. **Exhaustion signals per provider**: which errors and headers reliably mean
   "quota exhausted until T" for Claude subscriptions, Codex, and Cursor?

# 5. Constraints

- Everything in [single-node](single-node.spec.md) applies: one process, SQLite
  with one writer, no required external services.
- No network calls inside a write transaction. Provider, target, and gateway
  calls happen after commit and are retried idempotently.
- Workers can crash, hang, or lose the network at any point. Every rule above
  must hold under those conditions; correctness comes from leases and fencing,
  never from trusting an agent to report its own death.
- Agents are LLMs: their calls may repeat, arrive out of order, or carry wrong
  ids. The API validates every transition server-side and returns clear,
  actionable errors.
- A runaway orchestrator must not be able to exhaust the host (`max_replicas`,
  human-only cap changes, policy gates).

# 6. Implementation Consequences

Build order, each step shippable and testable on its own:

1. **Data layer.** SQLite repository with one writer and a reader pool, SQL
   migrations via `user_version`, startup lock file, optional Litestream restore.
2. **Task API.** Create/list/get, the 3.2 state machine as one pure function
   with exhaustive tests, claim, atomic ownership and deadline checks from 3.3,
   events, in-process bus with long-poll. Cover writes and renewal after expiry
   but before reaping, stale attempts after reassignment, and expiry while
   waiting for the writer.
3. **Agents + reaper.** Register, batched heartbeat renewal, independent task
   lease expiry, irreversible `lost` handling and immediate token revocation.
4. **Auth scopes** (3.6).
5. **Task kinds, result envelope, progress, artifacts** (3.11, 3.12).
6. **Decisions** (3.10), including start and review gates.
7. **Dashboard v1**, served by the API: task board, agent list, decision inbox,
   event timeline over SSE.
8. **Account pool** (3.9) and the SOPS credential store (3.9.1).
9. **Pools + reconciler + `docker` target + `plain` runtime**, with an
   integration test that scales a pool of a trivial worker image up and down.
   Cover agent loss while its container stays running, unreachable providers,
   and Argus restart during termination or an ambiguous start; unresolved
   instances retain capacity and replacements wait for confirmed termination.
10. **MCP endpoint** over the same operations.
11. **Native `worker` runtime** (`apps/worker/`, 3.8 and [native worker](native-worker.spec.md)).
12. **`kubernetes` target.**

`argus_core` holds the state enums, transition table, and Pydantic models shared
by the API, the MCP layer, and `apps/worker`.

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider packages/core/tests/test_transitions.py apps/api/tests/test_task_release.py apps/api/tests/test_reaper_resilience.py apps/api/tests/test_stderr_tail_read_scope.py`; `make test` runs the rest, including `apps/worker/tests/`.
- Verified: unit and fake-API level for the state machine, release, reaper, native worker relays, and stderr-tail read rule.
- Not verified: the full lifecycle against a real Docker daemon (`make test-docker`), real harness CLIs, and production. Stderr-tail capture from a real container is not yet verified live.
