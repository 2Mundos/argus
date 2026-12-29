---
status: partial
created: 2026-11-30
updated: 2026-12-29
---

# Session continuity: one attempt stays one session

# 1. Purpose and Scope

Today a task attempt ends on a provider quota notice, an `ASK` or `ASSIST`, or a
mid-attempt account switch. The next claim bumps `attempt`, starts a new
session (`argus:<task>:<attempt>`), and rebuilds context from the
[continuation](task-continuation.spec.md) contract, the
[checkpoint](task-checkpoint.spec.md), and, in two narrow cases, a Claude
session id ([quota resume](quota-resume.spec.md)). Live context is discarded
because pausing work and ending a process share the same counter.

This spec separates them. `attempt` fences one live worker process. An explicit
pause (`ask` or `quota`) keeps that attempt, that assignee, and that session in
place, and wakes it with a steer when the wait ends. A new attempt starts only
when the process ends, times out, stalls, or is replaced by an operator or an
execution-chain advance.

The hold already used by the disk guard ([operations](operations.spec.md),
`tasks.paused_disk_at`) is the pattern: the claim stays `claimed`, the server
keeps the lease alive as a safety net, and quiet and stall skip it. This spec
applies that hold to `ask` and `quota` pauses, removes mid-attempt runtime
recycles, and widens native-session recording so a process that *does* die or
get replaced can still resume on the same node.

In scope: when a claim pauses in place, how it wakes and accounts for wall-clock
timeouts, when an attempt ends, how `native_session` is recorded and offered
after an attempt ends, and how execution chains and paired executors interact
with a live attempt. Implementing this rewrites the matching sections of
[worker lifecycle](worker-lifecycle.spec.md),
[failure classes](failure-classes.spec.md),
[stall visibility](stall-visibility.spec.md),
[quota resume](quota-resume.spec.md),
[account selection](account-selection.spec.md),
[execution chains](execution-chains.spec.md),
[task steering](task-steering.spec.md), and
[task continuation](task-continuation.spec.md).

# 2. Non-Goals

- No new service, queue, or worker runtime. Three nullable columns on `tasks`
  (`pause_reason`, `paused_at`, `pause_account_id`).
- No change to the disk-guard pause. `paused_disk_at`, its lease renewal, its
  quiet and stall skip, and its wall-clock `timeout_s` stay as
  [operations](operations.spec.md) specifies.
- No pause-in-place on an expired lease (`holder_silent` is explicitly rejected):
  with `LOST_AFTER_S` (90 s) shorter than default `lease_ttl_s` (120 s), a
  silent host is already `lost` before its task lease lapses, and an `active`
  host that stopped renewing a task lease has dropped the task locally; holding
  such a claim without timers would wedge it and reviving an expired lease would
  break the write fence.
- No change to `ARGUS_STALL_FAIL_S` expiry on unpaused claims: a running
  container whose session hangs or ends a turn without a directive still expires
  as `stalled` rather than holding a worker for `timeout_s`.
- No cross-node or cross-engine resume of a native transcript. A dead or
  replaced process elsewhere gets the checkpoint and the continuation contract.
- No resume across an execution-chain advance onto a different engine or model.
  The workspace checkpoint still restores.
- No orchestrator continuity. Chat turns still start without the previous turn's
  tool transcript ([built-in orchestrator](builtin-orchestrator.spec.md)).
- No change to preflight blocks (`env_*`). They happen before a session exists
  and still block without spending an attempt.
- No mid-attempt credential swap inside a live session.
- No new interactive daemon protocol for paired executors (`argus-delegate` CLIs
  remain one-shot invocations per harness call, 3.6).

# 3. Decisions Made

## 3.1 The attempt is the process

`attempt` increments only when a new worker process is claimed. It stays the
write fence: a stale holder still gets `409 stale_attempt`. Pausing in place
does not increment `attempt`, does not close the session, and does not
change the thread id.

The session id for the claim remains `argus:<task>:<attempt>`. Because the
attempt does not change, the container and the conversation stay the ones that
paused.

## 3.2 Pause in place

A pause sets `tasks.pause_reason` (`ask` or `quota`) and `tasks.paused_at`
(`tx.now`) on the current `claimed` attempt, and leaves `state = claimed`, the
assignee, and `attempt` unchanged. A `quota` pause also sets
`tasks.pause_account_id` to the exhausted account id (harness or executor). An
`ask` pause also sets `tasks.pause_decision_id` to the open QUESTION; only
answering that decision clears the pause.

| Reason | Who sets it | What clears it |
| --- | --- | --- |
| `ask` | `POST /tasks/{id}/ask` (a decision or an assistance question; a native worker's comes from its [final reply](worker-questions.spec.md)) when the assignee declares `features: ["steer"]` | answering the pausing decision (`pause_decision_id`), or Argus auto-closing that `pr-merge` assistance question when the PR merges elsewhere, injecting the answer as an internal steer |
| `quota` | quota classification on a legacy claim, or on an execution chain with no admissible next account or alternative, when the assignee declares `features: ["steer"]` | `pause_account_id` becoming `available` again (`accounts.recover`, admin re-enable, or secrets reload), injecting a quota-cleared internal steer |

**Timers and leases while paused:**

- **Lease safety net.** The worker keeps the container and continues its 30 s
  heartbeats. As a safety net (matching `renew_paused_disk`), the reaper extends
  still-valid leases (`lease_expires_at > tx.now`) for claims with
  `pause_reason IS NOT NULL` **before** lease-expiry stages in the same pass.
  Already-expired leases are never revived, and `mark_lost` still ends a host
  that stops heartbeating for 90 s.
- **Quiet and stall skip.** `flag_quiet` and `expire_stalled` skip claims with
  `pause_reason IS NOT NULL`. Clearing `pause_reason` sets `activity_at =
  tx.now` and clears `quiet_at`, so paused time never counts toward quiet or
  stall.
- **Wall-clock `timeout_s` shifts on resume.** `expire_timeouts` skips claims
  with `pause_reason IS NOT NULL`. Clearing `pause_reason` advances `timeout_at`
  by `tx.now - paused_at` (when `timeout_at` is set) and clears `paused_at`, so
  resuming after a long hold never triggers an immediate timeout on the next
  reaper pass.
- **Independent of `paused_disk_at`.** `pause_reason` and `paused_disk_at` are
  orthogonal. Either skips `flag_quiet` and `expire_stalled`; clearing one
  leaves the other. Only `pause_reason` pauses and shifts `timeout_at`. Every
  transition that ends the attempt clears `pause_reason`, `paused_at`,
  `pause_account_id`, and `pause_decision_id`.

**Rules for `ask`:**

- A worker cannot set or clear `pause_reason` directly; `/ask` sets it, and a
  second `/ask` while already paused returns `409 already_paused`.
- Non-`steer` workers (lacking `"steer"` in `runtime.features`, [task
  steering](task-steering.spec.md) 3.5) keep today's `blocked` behavior on
  `/ask` so they cannot wedge waiting for a steer they never read.
- The `QUESTION` decision still opens and waits in `claimed` (while
  `pause_reason = 'ask'`). Answering still writes the effective decision to the
  [continuation contract](task-continuation.spec.md) and appends to `spec` under
  **Clarifications** so crash recovery and `already_answered` deduplication stay
  intact. The continuation contract is **not** re-sent as a new task prompt; the
  framed answer steer is the only text injected into the live session.
- **If the attempt ends while the question is still open** (`session_lost`,
  agent `lost`, `lease_expired`, operator release/terminate, or disk-guard
  shed), the task moves to `blocked` (`waiting for decision <id>`) instead of
  `ready`, clearing `pause_reason` and keeping the open decision alive so a new
  worker is never dispatched without the answer. Answering it later returns the
  task to `ready` as today.
- **A native worker gives the claim back after 30 minutes** without an answer
  (`/block` with `answer_pending`), with the same result and no failure counted
  ([worker questions](worker-questions.spec.md) 3.6).

**Rules for `quota`:**

- **Precedence with execution chains:** When a task on an explicit execution
  chain ([execution chains](execution-chains.spec.md) 3.5) hits quota and
  another eligible account (for an unpinned selector) or another configured
  alternative exists, the chain fails over / advances as specified there—ending
  the attempt cleanly (§3.3) with no credential swap inside the live session.
  Only when no replacement account and no next alternative remain does the claim
  pause in place with `pause_reason = 'quota'` and `pause_account_id` set,
  instead of tearing down the session to park `awaiting_quota` or
  `execution_chain_exhausted`.
- **Legacy path:** Outside an execution chain, a quota notice from a
  `steer`-capable worker pauses in place with `pause_reason = 'quota'` and
  `pause_account_id` set instead of recycling the runtime or blocking as
  `awaiting_quota`. Non-`steer` workers keep today's `awaiting_quota` block.
- **Account leases stay held:** While `pause_reason = 'quota'`, the worker
  retains its `account_leases` row(s) so gateway secrets stay applied and
  `max_leases` capacity is preserved until the account recovers or an operator
  releases the claim.
- **Wake steer:** When `pause_account_id` returns to `available`, Argus clears
  `pause_reason`, `paused_at`, and `pause_account_id` in the same transaction
  and enqueues an internal resume steer (*"Provider quota for account `<name>`
  has cleared. Continue from where you stopped."*) delivered on the next
  heartbeat.

**Internal resume steers:**

Answer and quota-clear steers use the existing heartbeat steer delivery and
length-framing of [task steering](task-steering.spec.md) 3.4–3.6, written by the
server inside the clearing transaction. They bypass `ManagerDep`, the 10-pending
manager cap, and the 1/s steer rate limit so a busy steer queue can never block
waking a paused attempt. Each carries `resumes`, the pause it ends (`ask` or `quota`),
in the heartbeat. A worker holding a `quota` pause continues only on one with
`resumes: "quota"`; any other steer waits for the next turn.

**Worker keep-open contract:**

`POST /tasks/{id}/ask`, `POST /accounts/{id}/exhausted`, and quota-classified
`POST /tasks/{id}/fail` return `paused: true` and `pause_reason` when the claim
stays held in place. On `paused: true`, the worker keeps the attempt open (does not close the session container, does not record a final harness outcome, and keeps heartbeating to receive the
resume steer). A repeated `ASK`/`ASSIST` while the claim is paused answers
`409 already_paused`; the worker treats it exactly like `paused: true`. The worker ends a paused attempt locally only when Argus ended the
claim (heartbeat lease rejection, release, expiry) or the session is confirmed gone;
any other `409` code that means the claim is lost (`stale_attempt`, `not_assignee`,
`not_claimed`) still ends it, and `already_answered` still gets its nudge.

## 3.3 What ends the attempt

The attempt ends, `attempt` advances on the next claim, and the session is
closed only when:

- the session container is confirmed gone (`session_lost`), the holder agent is
  `lost` (90 s heartbeat silence), or an active agent's unpaused task lease
  expires (`lease_expired`);
- an unpaused claim exceeds its wall-clock `timeout_s` or `ARGUS_STALL_FAIL_S`
  (`stalled`);
- the worker completes (including entering `in_review`), fails for a task-class
  reason (`worker_fail`, `context_overflow`, `verification_failed`), or hits an
  `env_*` block after the session exists;
- an operator releases, cancels, or terminates the claim, or the disk guard
  sheds it;
- an execution chain advances to another alternative or fails over to another
  account on an unpinned selector ([execution chains](execution-chains.spec.md));
- the held account is `auth_rejected` (`auth_expired`) or disabled, so the same
  process cannot continue.

A quiet flag (`ARGUS_QUIET_CLAIM_S`), a `quota` pause, an `ask` pause, and a
disk pause (`paused_disk_at`) do none of these.

`COMPLETE` still ends the implementer's attempt and moves the task to
`in_review` when review is configured. If review later returns
`request_changes` (or a review decision rejects), the next claim is a new
attempt and is eligible for native resume under 3.4.

## 3.4 Resume after a dead or replaced process

**The worker half of this section is not built** (Open items). To support resume even when
the server ends an attempt (agent `lost`, operator
release/terminate, `stalled`, `timeout`) without the worker calling `/fail`,
the worker reports the observed `native_session` (`{session_id,
engine}`) proactively on heartbeat per lease once the attempt's single non-empty
transcript file appears, in addition to `/fail`, `/complete`, `/block`, and
`/exhausted`. The server stores it on `task_attempts.native_session` (first
write wins; `node` is always the caller's agent id).

The next claim offers the immediately previous attempt's native session only
when all of these hold:

- the previous attempt ended with an eligible cause: `session_lost`,
  `agent_ended` (host `lost`), `released` (operator release/terminate/shed),
  `review_rejected` (`complete` followed by `request_changes` or review
  rejection), `quota`, or `auth_expired`;
- the previous attempt did **not** end in `worker_fail`, `context_overflow`,
  `env_oom`, `stalled`, or `timeout` (resuming an overflowed, OOM-killed, or
  wedged transcript risks immediately repeating the failure);
- the engine is Claude on `anthropic`, the node matches, the execution route
  did not switch to another engine or model, and the transcript passes the
  existing 12 MiB / 14-day readability caps ([quota resume](quota-resume.spec.md)
  3.4).

When offered and accepted, the worker seeds that session before container start
and sends one framed resume message whose lead sentence matches the widened
`cause` (`session_lost`, `agent_ended`, `released`, `review_rejected`, `quota`,
`auth_expired`). Anything else starts a fresh session on the restored checkpoint
and the continuation contract.

The offer stays opt-in (`ARGUS_QUOTA_RESUME=1`) until the worker half is built and
real-provider verification passes.

## 3.5 Fleet changes wait for a claim boundary

Account rebalance (`REBALANCE_MS`), harness-model selection, and project- or
pool-image updates apply only when the agent holds no claim (most already
evaluate at claim time; this spec makes it an invariant). A live claim is never
recycled, never re-sent the full task text, and never switched to another
account in place.

Because a paused claim is still a claimed task, scale-down, `drain`, and
`recycle` without `requeue: true` wait until the attempt finishes (or an
operator explicitly releases with `requeue: true` or terminates). An operator
terminate still stops the process immediately and ends the attempt.

## 3.6 One alternative for the attempt

The execution alternative admitted at claim time (harness adapter, provider,
model, effort, and—in paired mode—executor adapter, provider, model, effort) is
frozen for the entire attempt.

Because `argus-delegate` wraps one-shot executor CLIs that exit after each call,
a paired harness may invoke `argus-delegate` sequentially across turns in the
same attempt (for example, after an `ask` answer, `quota` resume, steer, or
test failure), always pinned to the attempt's frozen executor and model.
`argus-delegate` refuses a **concurrent** second executor process for the same
attempt and refuses any attempt to switch executor or model mid-attempt.
Switching alternative requires ending the attempt (3.3) and starting a new
claim, which restores the checkpoint and never resumes the previous engine's
native session.

## 3.7 Engines

| Engine / role | Pause in place | Native resume after a dead or replaced process |
| --- | --- | --- |
| Claude on `anthropic` (harness) | yes (with `steer`) | yes, under 3.4 and the quota-resume caps |
| Claude on `local` or `custom` (harness) | yes (with `steer`) | no; checkpoint and continuation only |
| Codex (`openai`), `agy` (`google`), Muse (`muse`) (harness) | yes (with `steer`) | no; checkpoint and continuation only |
| Delegated executors (`claude`, `codex`, `agent`/Cursor, `copilot`, `agy`, `opencode`, `dsh`, `muse`) | owned by the harness session; sequential calls stay pinned to the frozen executor (3.6) | no; checkpoint and continuation only |
| Plain or non-`steer` workers | no; keep `blocked` on `ask` and `awaiting_quota` on `quota` | no |

Pause in place does not depend on native resume because the harness container
remains running.

# 4. Open Questions

## Open items

- **Native resume (3.4).** `argus-worker` reports no `native_session` and starts no
  session from an offered one ([quota resume](quota-resume.spec.md) Open items), so an
  attempt after a dead or replaced process starts fresh on the restored checkpoint.
  Pause in place (3.1, 3.2) is built.

Which engines can seed a native transcript is a runtime constraint (3.7),
not an open product choice.

# 5. Constraints

- Single node, SQLite, one writer. Lease renewal, `pause_reason`/`paused_at`/
  `pause_account_id` updates, `timeout_at` shifts, and resume-steer inserts run
  through `Database.write()` and `tx.now`. No network call inside a transaction.
- The holder of a paused claim remains the sole writer for that attempt.
- A paused claim occupies its worker and (for `quota`) its account lease until
  the pause clears or an operator releases/terminates it. There is no second
  pause timer.
- Operator release and terminate remain the ways out of any hold, and end the
  attempt (moving an unanswered `ask` to `blocked` so the open decision is not
  lost).
- The continuation contract remains authoritative for crash recovery and fresh
  sessions; answers still write to it even though it is not re-sent to a live
  paused session.
- No required external service.

# 6. Implementation Consequences

- **Schema & models:** Next additive migration adds nullable `tasks.pause_reason`,
  `tasks.paused_at`, `tasks.pause_account_id`, and `tasks.pause_decision_id`.
  Core models, `TaskRead`, `InboxItem`, `/ask` / `/fail` / `/exhausted` pause
  responses, heartbeat `native_session`, and `QuotaResume.cause` grow
  accordingly. Regenerate the dashboard client with `make openapi`.
- **Events & inbox:** Emit `task.paused` (`{attempt, pause_reason, decision_id?,
  account_id?}`) and `task.resumed` (`{attempt, pause_reason, cleared_by}`) on
  the event bus and SSE; include `task.paused` in `wait_for_events(inbox=true)`.
  `GET /api/inbox` surfaces `pause_reason = 'quota'` claims with the existing
  actionable `fix_account` hint (account name and `refill_at`); `ask` pauses
  continue to surface via their open `QUESTION` decision row.
- **Decisions, accounts, reaper, steering:**
  - `decisions/service.py`: `/ask` sets `pause_reason = 'ask'` and `paused_at`
    for `steer`-capable assignees (falling back to `blocked` otherwise);
    `WAITS_IN` allows `QUESTION` decisions in `claimed` (`pause_reason = 'ask'`)
    and `blocked`; answering (and `ASSIST: pr-merge` auto-close) updates
    continuation + Clarifications, clears the pause, shifts `timeout_at`, and
    writes an internal answer steer; attempt-ending transitions with an open
    `QUESTION` move the task to `blocked` instead of `ready`.
  - `accounts/service/`: `accounts.recover` (plus admin re-enable and secrets
    reload) clears `pause_reason = 'quota'` for claims waiting on the recovered
    `pause_account_id`, shifts `timeout_at`, and writes an internal quota-clear
    steer.
  - `reaper.py` / `tasks/expiry.py` / `tasks/leases.py`: renew still-valid
    leases for `pause_reason IS NOT NULL`, and skip `pause_reason IS NOT NULL`
    in `flag_quiet`, `expire_stalled`, and `expire_timeouts`.
  - `tasks/steers.py`: add an internal server steer helper that bypasses
    `ManagerDep`, the 10-pending limit, and the 1/s rate limit.
- **MCP:** No new MCP tool. Update the `ask_question` tool description in
  `apps/api/src/argus_api/mcp_server.py` (which currently says the lease is
  released) and record the `make tool-tokens` delta in the implementation PR.
- **Dashboard:** Show `pause_reason` (with account/reset time for `quota`, or
  link to the open decision for `ask`) on the claimed task next to the
  blocked-reason line, and reflect paused claims on the worker rail. Clearing
  uses existing answer, release, and terminate actions.
- **Worker and `argus-delegate`:** keep the attempt open on `paused: true`; no
  concurrent second executor process and no mid-attempt executor/model switch in
  `argus-delegate`. Reporting `native_session` is not built (Open items).
- **Living specs:** On implementation, rewrite the matching sections of the
  specs listed in section 1 so they match this contract.

## Verification boundary

Built and covered in CI by `apps/api/tests/test_session_continuity.py` (ask/quota
pause, resume steers, reaper skips, release→blocked) and the chain cases in
`apps/api/tests/test_execution_routes_api.py`. The contract:

- `ask` and `quota` pauses on `steer`-capable workers keep `attempt`, assignee,
  and session thread, keep leases renewed while valid, skip `flag_quiet`,
  `expire_stalled`, and `expire_timeouts`, and shift `timeout_at` on resume so
  a long hold does not expire immediately after clearing.
- Non-`steer` workers keep `blocked` / `awaiting_quota` behavior on `ask` and
  `quota`.
- Answering a decision (or auto-closing `ASSIST: pr-merge`) updates continuation
  and Clarifications, clears `pause_reason = 'ask'`, leaves a concurrent
  `paused_disk_at` in place, and delivers an internal steer even when 10
  manager steers are pending.
- Ending an attempt (`session_lost`, agent `lost`, operator release) while
  `pause_reason = 'ask'` moves the task to `blocked` and keeps the open
  decision alive.
- On an execution chain, quota advances to the next eligible account or
  alternative when one exists (ending the attempt), and pauses in place with
  `pause_account_id` only when none remains; recovering that exact account
  clears the pause and enqueues the resume steer.
- `session_lost`, agent `lost`, `lease_expired`, `stalled`, `timeout`, operator
  release/terminate, chain advance, and `auth_rejected` end the attempt once and
  bump `attempt` on the next claim.
- Heartbeat-reported `native_session` is offered on the next same-node Claude
  (`anthropic`) claim after `session_lost`, `agent_ended`, `released`,
  `review_rejected`, `quota`, and `auth_expired`; it is never offered after
  `worker_fail`, `context_overflow`, `env_oom`, `stalled`, `timeout`, or a
  cross-engine/model chain advance, nor for `local`, `custom`, Codex, `agy`,
  Muse, or executor-only CLIs.
- No live claim is recycled on rebalance, model change, or image change; the
  legacy mid-attempt `recycleRuntime` + resend loop is gone.
- `argus-delegate` allows sequential calls for the attempt's frozen executor and
  model, and refuses a concurrent second executor process or a mid-attempt
  executor/model switch.

Real provider resume stays out of CI. It is an operator procedure on a disposable
node with real Claude accounts and `ARGUS_QUOTA_RESUME=1`, the same bar as
[quota resume](quota-resume.spec.md) Verification boundary level 3 (not done). It
is a verification limit, not open implementation work; the flag stays opt-in until
it passes.
